"""User-ordered AI fallback: Codex, Claude Code CLI, then pure strategy."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ai_providers as ai


def fake_capture(responses, seen):
    async def capture(command, *, cwd, env, stdin=None, timeout=30, stop_event=None):
        seen.append(dict(command=command, env=env, stdin=stdin))
        code, out = responses.pop(0)
        return code, out.encode('utf-8'), b''
    return capture


AUTH_OK = (0, json.dumps(dict(loggedIn=True, authMethod='claude.ai')))
SCHEMA = dict(type='object', properties=dict(ok=dict(type='boolean')), required=['ok'], additionalProperties=False)


def claude_result(answer, **extra):
    return (0, json.dumps(dict(type='result', subtype='success', is_error=False, structured_output=answer,
        usage=dict(input_tokens=3, cache_creation_input_tokens=10, cache_read_input_tokens=5, output_tokens=7), **extra)))


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        ai.reset_cooldowns(); self.addCleanup(ai.reset_cooldowns)

    def test_default_order_is_codex_claude_then_strategy(self):
        self.assertEqual(ai.load_settings(self.root)['order'], ['codex', 'claude', 'strategy'])

    def test_save_round_trip_and_validation(self):
        ai.save_settings(dict(version=1, order=['claude', 'codex'], claude_model='opus'), self.root)
        self.assertEqual(ai.load_settings(self.root), dict(version=1, order=['claude', 'codex'], claude_model='opus'))
        for bad, reason in ((['strategy', 'codex'], 'STRATEGY_FALLBACK_MUST_BE_LAST'), ([], 'AI_PROVIDER_ORDER_INVALID'),
                            (['codex', 'codex'], 'AI_PROVIDER_ORDER_INVALID'), (['duet'], 'AI_PROVIDER_ORDER_INVALID')):
            with self.assertRaisesRegex(ValueError, reason):
                ai.save_settings(dict(version=1, order=bad), self.root)

    def test_corrupt_settings_never_enable_strategy_only(self):
        path = ai.settings_path(self.root); path.parent.mkdir(parents=True)
        path.write_text('{broken', encoding='utf-8')
        settings = ai.load_settings(self.root)
        self.assertNotIn('strategy', settings['order'])
        self.assertEqual(settings['settings_error'], 'AI_PROVIDER_SETTINGS_UNREADABLE')

    def test_chain_follows_order_and_records_skipped_failures(self):
        calls = []
        def fail(settings): calls.append('codex'); raise RuntimeError('CODEX_EXEC_FAILED: exit=1')
        def ok(settings): calls.append('claude'); return 'answer'
        name, value, skipped = ai.run_chain(dict(codex=fail, claude=ok), root=self.root)
        self.assertEqual((name, value, calls), ('claude', 'answer', ['codex', 'claude']))
        self.assertTrue(skipped[0].startswith('codex:RuntimeError:CODEX_EXEC_FAILED'))
        ai.save_settings(dict(version=1, order=['claude', 'codex']), self.root)
        calls.clear()
        self.assertEqual(ai.run_chain(dict(codex=fail, claude=ok), root=self.root)[0], 'claude')
        self.assertEqual(calls, ['claude'])

    def test_quota_exhaustion_cools_provider_down_for_later_calls(self):
        calls = []
        def quota(settings): calls.append('codex'); raise RuntimeError('CODEX_QUOTA_EXHAUSTED_NO_API_FALLBACK')
        def ok(settings): calls.append('claude'); return 1
        ai.run_chain(dict(codex=quota, claude=ok), root=self.root)
        name, _, skipped = ai.run_chain(dict(codex=quota, claude=ok), root=self.root)
        self.assertEqual(calls, ['codex', 'claude', 'claude'])
        self.assertTrue(skipped[0].startswith('codex:QUOTA_COOLDOWN'))

    def test_all_failures_raise_and_stage_without_strategy_skips_it(self):
        def fail(settings): raise RuntimeError('boom')
        with self.assertRaisesRegex(RuntimeError, 'ALL_AI_PROVIDERS_FAILED.*strategy:NOT_APPLICABLE'):
            ai.run_chain(dict(codex=fail, claude=fail), root=self.root)

    def test_user_stop_is_not_swallowed_by_fallback(self):
        stopped = []
        def stop(settings): stopped.append(1); raise RuntimeError('CODEX_REVIEW_STOPPED')
        def must_not_run(settings): raise AssertionError('fallback after user stop')
        with self.assertRaisesRegex(RuntimeError, 'CODEX_REVIEW_STOPPED'):
            ai.run_chain(dict(codex=stop, claude=must_not_run), root=self.root, stopped=lambda: bool(stopped))


class ClaudeCliTests(unittest.TestCase):
    def setUp(self):
        ai._claude_login_checked = False
        self.addCleanup(setattr, ai, '_claude_login_checked', False)
        patcher = patch.object(ai, 'claude_executable', return_value='claude.exe'); patcher.start(); self.addCleanup(patcher.stop)

    def run_claude(self, responses, env=None):
        seen = []
        with patch('bounded_cli_capture.capture', fake_capture(responses, seen)), \
             patch.dict('os.environ', env or {}, clear=False):
            result = asyncio.run(ai.claude_structured('prompt', SCHEMA, 'sonnet', 30))
        return result, seen

    def test_structured_output_usage_and_locked_down_command(self):
        (answer, usage), seen = self.run_claude([AUTH_OK, claude_result(dict(ok=True))],
                                                env=dict(ANTHROPIC_API_KEY='secret', CAPITAL_PASSWORD='x'))
        self.assertEqual(answer, dict(ok=True))
        self.assertEqual((usage['input_tokens'], usage['output_tokens'], usage['cached_input_tokens']), (18, 7, 5))
        command = seen[1]['command']
        for flag in ('-p', '--no-session-persistence', '--strict-mcp-config', '--json-schema'):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index('--tools') + 1], '')
        self.assertEqual(seen[1]['stdin'], b'prompt')
        self.assertNotIn('ANTHROPIC_API_KEY', seen[1]['env']); self.assertNotIn('CAPITAL_PASSWORD', seen[1]['env'])

    def test_api_key_login_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, 'CLAUDE_PLAN_LOGIN_REQUIRED'):
            self.run_claude([(0, json.dumps(dict(loggedIn=True, authMethod='api_key')))])

    def test_quota_and_schema_failures(self):
        with self.assertRaisesRegex(RuntimeError, 'CLAUDE_QUOTA_EXHAUSTED'):
            self.run_claude([AUTH_OK, (1, json.dumps(dict(is_error=True, result='Claude usage limit reached')))])
        self.assertTrue(ai.is_quota_error(RuntimeError('CLAUDE_QUOTA_EXHAUSTED')))
        from jsonschema import ValidationError
        with self.assertRaises(ValidationError):
            self.run_claude([claude_result(dict(ok='yes'))])


class StrategyFallbackTests(unittest.TestCase):
    def packet(self, action='BUY', routes=('R1',)):
        return dict(symbol='1111', packet_id='P1', selected_routes=list(routes),
                    evidence=[dict(evidence_id='E_FEATURES'), dict(evidence_id='E_LEVELS')],
                    execution_context=dict(modular_strategy=dict(action=action)) if action else None)

    def test_research_requires_modular_buy_and_route(self):
        from opportunity_flow.review import validate
        cases = ((self.packet(), 'RESEARCH'), (self.packet(action='HOLD'), 'WATCH'),
                 (self.packet(routes=()), 'WATCH'), (self.packet(action=None), 'WATCH'))
        for packet, verdict in cases:
            answer = ai.strategy_review([packet], 'researcher')
            row = validate(answer, [packet], 'researcher')['P1']
            self.assertEqual(row['verdict'], verdict)
            self.assertEqual(row['selected_route_id'], 'R1' if verdict == 'RESEARCH' else None)

    def test_pretrade_approves_only_clean_positive_economics(self):
        request = dict(input=json.dumps(dict(
            proposed_trades=[dict(symbol='1111', decision='BUY'), dict(symbol='2222', decision='BUY'),
                             dict(symbol='3333', decision='BUY'), dict(symbol='4444', decision='SELL')],
            computed_checks=[dict(symbol='1111', side='BUY', estimated_net_return=.02),
                             dict(symbol='2222', side='BUY', estimated_net_return=-.01),
                             dict(symbol='3333', side='BUY', error='ECONOMICS_UNAVAILABLE'),
                             dict(symbol='4444', side='SELL', estimated_net_proceeds_twd=100)])))
        rows = {r['symbol']: r['approved'] for r in json.loads(ai.strategy_pretrade(request))['reviews']}
        self.assertEqual(rows, {'1111': True, '2222': False, '3333': False, '4444': True})


class ReviewRunnerTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        ai.reset_cooldowns(); self.addCleanup(ai.reset_cooldowns)

    def test_codex_failure_falls_to_claude_then_strategy(self):
        from opportunity_flow.review import ReviewRunner
        packet = StrategyFallbackTests.packet(self)
        runner = ReviewRunner('gpt', 30, root=self.root)
        answer = ai.strategy_review([packet], 'researcher')
        with patch('opportunity_flow.review.verify_packet'), \
             patch('opportunity_flow.review.CodexRunner', side_effect=RuntimeError('CODEX_CLI_NOT_FOUND')), \
             patch('ai_providers.claude_structured_sync', return_value=(answer, dict(input_tokens=1, output_tokens=1))) as claude:
            result = runner([packet], 'researcher')
        self.assertEqual((result['provider'], result['model'], result['billing_source']), ('claude', 'claude:sonnet', 'claude-plan'))
        self.assertTrue(result['fallback_errors'][0].startswith('codex:'))
        self.assertEqual(claude.call_args.args[2], 'sonnet')
        with patch('opportunity_flow.review.verify_packet'), \
             patch('opportunity_flow.review.CodexRunner', side_effect=RuntimeError('CODEX_CLI_NOT_FOUND')), \
             patch('ai_providers.claude_structured_sync', side_effect=RuntimeError('CLAUDE_EXEC_FAILED: exit=1')):
            result = runner([packet], 'challenger')
        self.assertEqual((result['provider'], result['decision_source']), ('strategy', ai.STRATEGY_SOURCE))
        self.assertEqual(result['answer']['opinions'][0]['verdict'], 'RESEARCH')


if __name__ == '__main__':
    unittest.main()
