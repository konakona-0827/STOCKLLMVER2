"""User-ordered AI fallback for research and pretrade reviews.

The order is a dashboard setting stored in the state root and re-read on every
call, so switching providers never requires restarting the live process.

Providers:
  codex    - local Codex CLI over the ChatGPT plan login (existing behaviour).
  claude   - local Claude Code CLI over the claude.ai plan login.
  strategy - no AI: deterministic answers from the numeric strategy gates.
             Only allowed as the final step and only where a deterministic
             answer exists (entry research, pretrade review).

API-key billing is refused for both CLIs: their keys are stripped from the
child environment and the login method is checked.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time

PROVIDERS = {
    'codex': 'Codex CLI（ChatGPT 方案）',
    'claude': 'Claude Code CLI（Claude 方案）',
    'strategy': '純策略（不經 AI 複核）',
}
CLAUDE_MODELS = ('sonnet', 'opus', 'haiku')
DEFAULT_SETTINGS = dict(version=1, order=['codex', 'claude', 'strategy'], claude_model='sonnet')
# A corrupt settings file must never silently enable trading without AI review.
SAFE_SETTINGS = dict(version=1, order=['codex', 'claude'], claude_model='sonnet')
QUOTA_COOLDOWN_SECONDS = 1800
STRATEGY_SOURCE = 'STRATEGY_ONLY_NO_AI_REVIEW'
QUOTA_MARKERS = ('quota_exhausted', 'usage_limit_reached', 'usage limit', 'quota exceeded',
                 'insufficient_quota', 'rate_limit', 'limit reached', 'out of extra usage')


# ---------------------------------------------------------------- settings

def settings_path(root=None):
    if root is None:
        # LegacyRuntime exports the selected account root; config.ROOT is the
        # import-time default for tools that never select another account.
        root = os.environ.get('TRADING_STATE_ROOT')
    if not root:
        from config import ROOT as root
    return Path(root) / 'config' / 'ai_provider_order.json'


def normalize(raw):
    if not isinstance(raw, dict) or raw.get('version') != 1:
        raise ValueError('AI_PROVIDER_SETTINGS_VERSION')
    order = raw.get('order')
    if (not isinstance(order, list) or not order or len(set(order)) != len(order)
            or any(name not in PROVIDERS for name in order)):
        raise ValueError('AI_PROVIDER_ORDER_INVALID')
    if 'strategy' in order and order[-1] != 'strategy':
        raise ValueError('STRATEGY_FALLBACK_MUST_BE_LAST')
    model = raw.get('claude_model', DEFAULT_SETTINGS['claude_model'])
    if model not in CLAUDE_MODELS:
        raise ValueError('CLAUDE_MODEL_INVALID')
    return dict(version=1, order=list(order), claude_model=model)


def load_settings(root=None):
    path = settings_path(root)
    if not path.exists():
        return deepcopy(DEFAULT_SETTINGS)
    try:
        return normalize(json.loads(path.read_text(encoding='utf-8-sig')))
    except (OSError, ValueError):
        return dict(deepcopy(SAFE_SETTINGS), settings_error='AI_PROVIDER_SETTINGS_UNREADABLE')


def save_settings(settings, root=None):
    clean = normalize(settings)
    path = settings_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, path)
    return clean


def describe(settings):
    return ' → '.join(PROVIDERS[name].split('（')[0] for name in settings['order'])


# ---------------------------------------------------------------- chain

_cooldown = {}
_lock = threading.Lock()


def is_quota_error(exc):
    text = str(exc).lower()
    return any(marker in text for marker in QUOTA_MARKERS)


def mark_exhausted(name, reason, seconds=QUOTA_COOLDOWN_SECONDS):
    with _lock:
        _cooldown[name] = (time.monotonic() + seconds, reason[:160])


def cooling(name):
    with _lock:
        until, reason = _cooldown.get(name, (0, ''))
        if until > time.monotonic():
            return reason
        _cooldown.pop(name, None)
        return None


def reset_cooldowns():
    with _lock:
        _cooldown.clear()


def run_chain(attempts, *, root=None, stopped=None, settings=None):
    """Try providers in the user's order; return (name, value, skipped_errors).

    attempts maps provider name to a callable(settings). Providers missing from
    attempts are not applicable to this stage and are skipped.
    """
    settings = settings or load_settings(root)
    errors = []
    for name in settings['order']:
        if stopped is not None and stopped():
            raise RuntimeError('USER_STOPPED')
        if name not in attempts:
            errors.append(f'{name}:NOT_APPLICABLE')
            continue
        reason = cooling(name)
        if reason:
            errors.append(f'{name}:QUOTA_COOLDOWN:{reason}')
            continue
        try:
            return name, attempts[name](settings), errors
        except Exception as exc:  # each provider failure falls through to the next one
            if stopped is not None and stopped():
                raise
            text = f'{type(exc).__name__}:{str(exc).splitlines()[0][:160] if str(exc) else ""}'
            if is_quota_error(exc):
                mark_exhausted(name, text)
            errors.append(f'{name}:{text}')
    raise RuntimeError('ALL_AI_PROVIDERS_FAILED: ' + ' | '.join(errors))


# ---------------------------------------------------------------- Claude Code CLI

def claude_executable():
    selected = os.environ.get('CLAUDE_CLI_PATH') or shutil.which('claude')
    if selected and Path(selected).is_file() and (os.name != 'nt' or Path(selected).suffix.lower() == '.exe'):
        return str(Path(selected).resolve())
    if os.environ.get('CLAUDE_CLI_PATH'):
        raise RuntimeError('CLAUDE_CLI_NOT_FOUND: CLAUDE_CLI_PATH is not a native executable')
    candidates = [Path.home() / '.local/bin' / ('claude.exe' if os.name == 'nt' else 'claude')]
    base = Path(os.environ.get('LOCALAPPDATA', '')) / 'Claude-Data'
    candidates += sorted(base.glob('*/claude-code/*/*/claude.exe'), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates:
        if path.is_file():
            return str(path.resolve())
    raise RuntimeError('CLAUDE_CLI_NOT_FOUND: install Claude Code or set CLAUDE_CLI_PATH')


def claude_environment():
    # Never let an API key, cloud provider switch or broker secret reach the CLI.
    blocked = ('ANTHROPIC_', 'CLAUDE_CODE_USE_', 'OPENAI_', 'AZURE_OPENAI_', 'CAPITAL_',
               'CODEX_', 'FINMIND_', 'FINLAB_', 'AWS_', 'GOOGLE_APPLICATION_CREDENTIALS')
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(blocked)}
    for key in ('CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_SSE_PORT'):
        env.pop(key, None)
    return env


_claude_login_checked = False


async def _capture(command, *, cwd, env, stdin=None, timeout=30, stop_event=None):
    from bounded_cli_capture import capture
    code, out, err = await capture(command, cwd=cwd, env=env, stdin=stdin, timeout=timeout, stop_event=stop_event)
    return code, out.decode('utf-8', errors='replace'), err.decode('utf-8', errors='replace')


async def claude_structured(prompt, schema, model, timeout=180, *, stop_event=None, web_search=False):
    """Run one Claude Code turn with a JSON schema; return (answer, usage)."""
    global _claude_login_checked
    exe, env = claude_executable(), claude_environment()
    with tempfile.TemporaryDirectory(prefix='tw-claude-review-', ignore_cleanup_errors=True) as tmp:
        if not _claude_login_checked:
            code, out, err = await _capture([exe, 'auth', 'status'], cwd=tmp, env=env, timeout=30, stop_event=stop_event)
            try:
                status = json.loads(out)
            except ValueError:
                status = {}
            if code or status.get('loggedIn') is not True or status.get('authMethod') != 'claude.ai':
                raise RuntimeError('CLAUDE_PLAN_LOGIN_REQUIRED: run claude login with a claude.ai account; API keys are refused')
            _claude_login_checked = True
        # An empty folder, no settings, no MCP and no built-in tools: the CLI
        # only reasons over the supplied JSON and returns schema output.
        command = [exe, '-p', '--output-format', 'json', '--no-session-persistence',
                   '--strict-mcp-config', '--setting-sources', '', '--disable-slash-commands',
                   '--tools', 'WebSearch' if web_search else '', '--model', model,
                   '--json-schema', json.dumps(schema, ensure_ascii=False, separators=(',', ':'))]
        code, out, err = await _capture(command, cwd=tmp, env=env, stdin=prompt.encode('utf-8'),
                                        timeout=timeout, stop_event=stop_event)
    try:
        result = json.loads(out)
    except ValueError:
        result = None
    diagnostic = (out + err).lower()
    if code or not isinstance(result, dict) or result.get('is_error') or result.get('subtype') != 'success':
        # Do not echo provider diagnostics: they may contain prompt or account data.
        if any(marker in diagnostic for marker in QUOTA_MARKERS):
            raise RuntimeError('CLAUDE_QUOTA_EXHAUSTED')
        raise RuntimeError(f'CLAUDE_EXEC_FAILED: exit={code}')
    answer = result.get('structured_output')
    if not isinstance(answer, dict):
        raise RuntimeError('CLAUDE_STRUCTURED_OUTPUT_MISSING')
    from jsonschema import validate
    validate(answer, schema)
    raw = result.get('usage') or {}
    input_tokens = sum(int(raw.get(k) or 0) for k in ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'))
    usage = dict(input_tokens=input_tokens, output_tokens=int(raw.get('output_tokens') or 0),
                 cached_input_tokens=int(raw.get('cache_read_input_tokens') or 0),
                 web_search_requests=int((raw.get('server_tool_use') or {}).get('web_search_requests') or 0))
    return answer, usage


def claude_structured_sync(prompt, schema, model, timeout=180, **options):
    return asyncio.run(claude_structured(prompt, schema, model, timeout, **options))


# ---------------------------------------------------------------- pure strategy

def strategy_review(packets, role):
    """Deterministic research opinion used only when every AI provider failed.

    RESEARCH requires an already triggered modular BUY signal and at least one
    route that passed the Python economics gates; anything else is WATCH.
    """
    opinions = []
    for packet in packets:
        context = packet.get('execution_context') or {}
        modular = context.get('modular_strategy') or {}
        routes = list(packet.get('selected_routes') or [])
        evidence = [e['evidence_id'] for e in packet.get('evidence', []) if e.get('evidence_id')][:1]
        approve = modular.get('action') == 'BUY' and bool(routes)
        opinions.append(dict(
            symbol=packet['symbol'], packet_id=packet['packet_id'],
            verdict='RESEARCH' if approve else 'WATCH',
            selected_route_id=routes[0] if approve else None,
            evidence_ids=evidence,
            thesis=('純策略備援：所有 AI 審查不可用，依已觸發的模組策略訊號與通過費後／風險計算的第一條路徑繼續。'
                    if approve else '純策略備援：沒有已觸發的模組策略買進訊號或合格路徑，不繼續。'),
            counterevidence='未經 AI 獨立反證檢查；僅依程式數值閘門。',
            wait_conditions=[] if approve else ['AI 審查恢復，或模組策略訊號與合格數值路徑同時成立'],
            execution_missing=['AI_REVIEW_UNAVAILABLE']))
    return dict(role=role, opinions=opinions)


def strategy_pretrade(request):
    """Approve only trades whose Python economics check succeeded and is positive."""
    data = json.loads(request['input'])
    checks = {(c.get('symbol'), c.get('side')): c for c in data.get('computed_checks', [])}
    reviews = []
    for trade in data.get('proposed_trades', []):
        check = checks.get((trade['symbol'], trade['decision'])) or {}
        net = check.get('estimated_net_return')
        if check.get('error') or not check:
            approved, reason = False, '純策略備援：程式費稅與風險試算不可用，否決。'
        elif trade['decision'] == 'BUY' and not (isinstance(net, (int, float)) and net > 0):
            approved, reason = False, '純策略備援：費後淨報酬不為正，否決。'
        else:
            approved = True
            reason = ('純策略備援：AI 複核不可用；程式試算費後淨報酬 {:.2%}，依策略閘門通過。'.format(net)
                      if trade['decision'] == 'BUY' else '純策略備援：AI 複核不可用；程式賣出試算有效，依策略閘門通過。')
        reviews.append(dict(symbol=trade['symbol'], approved=approved, reason=reason))
    return json.dumps(dict(reviews=reviews), ensure_ascii=False)
