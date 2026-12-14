"""Responses-compatible transport over local Claude Code CLI, claude.ai plan login only.

Mirrors codex_cli: the host process owns function dispatch and validation;
Claude only proposes the next function call or the final JSON.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
import uuid

from ai_providers import claude_structured
from codex_cli import _envelope, _output, transport_prompt

RUNTIME = 'claude-code-cli'
BILLING = 'claude-plan'


def metadata(model):
    return dict(runtime=RUNTIME, billing_source=BILLING, api_fallback='false', model=model)


async def create_response(request, model, timeout=180, stop_event=None):
    from openai.types.responses import Response
    request = {k: v for k, v in request.items() if k != '_pin_model'}
    if request.get('stream') is True:
        raise ValueError('CLAUDE_STREAMING_NOT_SUPPORTED')
    schema, functions = _envelope(request)
    search = any(t.get('type') in ('web_search', 'web_search_preview') for t in request.get('tools', []))
    answer, usage = await claude_structured(transport_prompt(request, functions), schema, model, timeout,
                                            stop_event=stop_event, web_search=search)
    output = _output(answer, functions)
    return Response.model_validate(dict(id='claude_' + uuid.uuid4().hex, object='response',
        created_at=time.time(), status='completed', error=None, incomplete_details=None,
        instructions=None, model='claude:' + model, output=output, parallel_tool_calls=False,
        tools=[], tool_choice='auto', temperature=1, top_p=1, metadata=metadata(model),
        usage=dict(input_tokens=usage['input_tokens'], output_tokens=usage['output_tokens'],
                   total_tokens=usage['input_tokens'] + usage['output_tokens'],
                   input_tokens_details=dict(cached_tokens=usage['cached_input_tokens'], cache_write_tokens=0),
                   output_tokens_details=dict(reasoning_tokens=0))))


class ClaudeClient:
    def __init__(self, *, model='sonnet', timeout=180, stop_event=None, **unused):
        self.model, self.timeout, self.stop_event = model, timeout, stop_event
        self.responses = SimpleNamespace(create=self._create)

    def _create(self, **request):
        return asyncio.run(create_response(request, self.model, self.timeout, self.stop_event))
