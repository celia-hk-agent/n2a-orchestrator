"""Native plugin completion is runtime-driven and tied to the claimed input."""
import json
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from integrations.n2a_hermes import control, plugin
from integrations.n2a_hermes.tools import native_catalog


class NativeTransportTests(unittest.TestCase):
    def test_finish_between_status_and_claim_returns_terminal_phase(self):
        api=SimpleNamespace(call=Mock(side_effect=[{'phase':'playground'},
            RuntimeError('Run is closed; create a new run to replay'),{'phase':'completed'}]))
        with patch.object(control,'client',return_value=api):
            self.assertEqual(control.next_turn(),{'phase':'completed'})
        self.assertEqual([c.args[0] for c in api.call.call_args_list],['run.info','agent.turn.next','run.info'])

    def test_claim_failure_while_still_running_is_not_hidden_or_retried(self):
        api=SimpleNamespace(call=Mock(side_effect=[{'phase':'running'},RuntimeError('genuine failure'),{'phase':'running'}]))
        with patch.object(control,'client',return_value=api):
            with self.assertRaisesRegex(RuntimeError,'genuine failure'):control.next_turn()
        self.assertEqual(api.call.call_count,3)

    def test_warm_retries_handshake_without_submitting_agent_input(self):
        attempts = []
        events = SimpleNamespace(get=AsyncMock(return_value={'params': {'type': 'gateway.ready'}}))
        owner = SimpleNamespace(events=events, rpc=AsyncMock())

        @asynccontextmanager
        async def connect():
            attempts.append(True)
            if len(attempts) == 1:
                raise TimeoutError('lazy handler startup')
            yield owner

        module = SimpleNamespace(connect_gateway=connect, GatewayClientError=ValueError)
        with patch.dict('sys.modules', {'hermes_cli.gateway_client': module}), patch.object(asyncio, 'sleep', new=AsyncMock()):
            self.assertEqual(control.warm(), {'transportReady': True, 'attempts': 2})
        owner.rpc.assert_not_called()


class Context:
    def __init__(self):
        self.hooks, self.tools, self.sections = {}, {}, {}

    def register_tool(self, **kwargs):
        self.tools[kwargs['name']] = kwargs

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_system_prompt_section(self, name, content, **kwargs):
        self.sections[name] = content


class NativePluginTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.turn = {'runId': 'r1', 'eventId': 'e2', 'turnId': 't2', 'input': {'id': 'i2'}, 'observation': '用户原文'}
        (self.root/'runtime.json').write_text(json.dumps({'runId': 'r1', 'replyMode': 'approval', 'prompt': '规则'*3000}))
        (self.root/'turn.json').write_text(json.dumps(self.turn))
        for name, value in [('RUNTIME', self.root/'runtime.json'), ('TURN', self.root/'turn.json'), ('LOGS', self.root)]:
            patcher = patch.object(plugin, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.dict('os.environ', {'N2A_URL': 'http://invalid', 'N2A_AGENT_TOKEN': 'test'})
        patcher.start()
        self.addCleanup(patcher.stop)
        # This suite stubs Hermes; native HTTP dispatch is covered separately.
        patcher = patch('integrations.n2a_hermes.responses_compat.install')
        self.compat = patcher.start(); self.addCleanup(patcher.stop)
        self.ctx = Context()
        plugin.register(self.ctx)

    def test_native_tool_allowlist_and_complete_context(self):
        self.compat.assert_called_once_with()
        self.assertEqual(set(self.ctx.tools), {tool['name'] for tool in native_catalog()})
        self.assertIn('n2a_app_notes', self.ctx.tools)
        self.assertIn('n2a_app_spotify', self.ctx.tools)
        self.assertIn('n2a_calendar_events_list', self.ctx.tools)
        self.assertIn('n2a_calendar_events_get', self.ctx.tools)
        self.assertNotIn('n2a_calendar_events_create', self.ctx.tools)
        self.assertNotIn('n2a_calendar_events_update', self.ctx.tools)
        self.assertNotIn('n2a_agent_turn_finish', self.ctx.tools)
        self.assertEqual(''.join(self.ctx.sections.values()), '规则'*3000)

    def test_runtime_failure_is_not_overridden_by_final_text(self):
        self.ctx.hooks['pre_llm_call'](user_message='用户原文', session_id='native1')
        self.ctx.hooks['post_llm_call'](assistant_response='已完成', conversation_history=[{'role': 'user', 'content': '用户原文'}])
        self.ctx.hooks['on_session_end'](completed=False, failed=True, turn_exit_reason='budget_exhausted')
        result = json.loads((self.root/'e2-result.json').read_text())
        self.assertEqual(result['completion']['outcome'], 'failed')
        self.assertEqual(result['turnId'], 't2')
        self.ctx.hooks['on_session_end'](completed=True)
        self.assertEqual(json.loads((self.root/'e2-result.json').read_text()), result)

    def test_history_boundary_uses_latest_matching_user_and_preserves_tool_result(self):
        messages = [{'role': 'user', 'content': '用户原文'}, {'role': 'assistant', 'content': 'old'},
                    {'role': 'user', 'content': '用户原文'}, {'role': 'assistant', 'content': 'new'}]
        self.ctx.hooks['pre_llm_call'](user_message='用户原文')
        self.ctx.hooks['post_llm_call'](assistant_response='new', conversation_history=messages)
        self.ctx.hooks['on_session_end'](completed=True, turn_exit_reason='text_response')
        result = json.loads((self.root/'e2-trajectory.json').read_text())
        self.assertEqual(result['n2aTurn']['userMessageIndex'], 2)
        self.assertEqual(result['messages'], messages)

    def test_unmatched_input_fails_without_completion_evidence(self):
        with self.assertRaises(RuntimeError):
            self.ctx.hooks['pre_llm_call'](user_message='other')
        self.ctx.hooks['on_session_end'](completed=True)
        self.assertFalse((self.root/'e2-result.json').exists())

    def test_plugin_reused_by_native_session_owner_handles_next_turn(self):
        for index in (2, 3):
            turn = {**self.turn, 'turnId': f't{index}', 'eventId': f'e{index}'}
            (self.root/'turn.json').write_text(json.dumps(turn))
            self.ctx.hooks['pre_llm_call'](user_message='用户原文', session_id='same-session')
            self.ctx.hooks['post_llm_call'](assistant_response='reply', conversation_history=[{'role': 'user', 'content': '用户原文'}])
            self.ctx.hooks['on_session_end'](completed=True, turn_exit_reason='text_response')
            result = json.loads((self.root/f'e{index}-result.json').read_text())
            self.assertEqual(result['turnId'], f't{index}')
