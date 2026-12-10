"""ACP completion, MCP allowlist and multiengine export boundaries."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from integrations.n2a_acp.control import result_from_acp
from integrations.n2a_acp.mcp import dispatch


class ACPTests(unittest.TestCase):
    def turn(self):
        return {'runId': 'run', 'turnId': 'turn', 'eventId': 'event', 'observation': 'user text'}

    def native(self, reason='end_turn'):
        return {'id': 'request', 'sessionId': 'session', 'text': 'user text', 'ok': reason == 'end_turn', 'stopReason': reason,
                'updates': [{'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'Ordinary reply'}}]}

    def test_only_normal_runtime_completion_succeeds(self):
        for reason in ['end_turn', 'max_tokens', 'max_turn_requests', 'cancelled', 'refusal']:
            with self.subTest(reason=reason):
                result = result_from_acp(self.turn(), self.native(reason))
                self.assertEqual(result['completion']['outcome'], 'completed' if reason == 'end_turn' else 'failed')
                self.assertEqual(result['completion']['finalResponse'], 'Ordinary reply')
        for field in ['text', 'id', 'sessionId']:
            native = self.native();native[field] = ''
            with self.assertRaises(ValueError):
                result_from_acp(self.turn(), native)

    def test_mcp_exposes_phone_tools_but_not_scheduler_or_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)/'runtime.json';runtime.write_text('{"replyMode":"approval"}')
            with patch('integrations.n2a_acp.mcp.RUNTIME', runtime):
                names = {t['name'] for t in dispatch({'method': 'tools/list'})['tools']}
        self.assertIn('n2a_agent_proposals_submit', names)
        self.assertNotIn('n2a_agent_turn_finish', names)
        self.assertNotIn('n2a_agent_proposals_decide', names)
        self.assertNotIn('n2a_wechat_messages_send', names)
        with patch('integrations.n2a_acp.mcp.call_tool', side_effect=ValueError('inactive')):
            self.assertTrue(dispatch({'method': 'tools/call', 'params': {'name': 'n2a_system_info'}})['isError'])

    def test_shared_mcp_hides_legacy_feedback_in_both_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / 'runtime.json'
            for mode in ['approval', 'direct']:
                with self.subTest(mode=mode), patch('integrations.n2a_acp.mcp.RUNTIME', runtime):
                    runtime.write_text(json.dumps({'replyMode': mode}))
                    names = {t['name'] for t in dispatch({'method': 'tools/list'})['tools']}
                    self.assertNotIn('n2a_agent_interaction_respond', names)
                    self.assertIn('n2a_system_info', names)


    def test_finish_does_not_invent_unavailable_api_counts(self):
        from integrations.n2a_hermes import control
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp)
            turn = logs/'turn.json'
            turn.write_text(json.dumps(self.turn()))
            result = result_from_acp(self.turn(), self.native())
            (logs/'event-result.json').write_text(json.dumps(result))
            with patch.object(control, 'LOGS', logs), patch.object(control, 'TURN', turn), patch.object(control, 'client'), patch.object(control, 'append_trace') as trace:
                control.finish()
            self.assertNotIn('apiCalls', trace.call_args.args[1])
