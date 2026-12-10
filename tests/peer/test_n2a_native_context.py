"""Native system evidence must belong to the trial and preserve its initial snapshot."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from integrations.n2a_acp.control import capture_native_context
from integrations.n2a_acp.native_context import read_native_context


class NativeContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.trial = Path(self.temp.name)
        self.agent = self.trial / 'agent'
        self.logs = self.agent / 'n2a'
        self.logs.mkdir(parents=True)
        (self.agent / 'acp-session.json').write_text('{"sessionId":"session-one"}')

    def log(self, engine, records, tail=''):
        suffix = '2026/10/22/rollout-date-session-one.jsonl' if engine == 'codex' else 'projects/-app/session-one.jsonl'
        path = self.agent / 'sessions' / suffix
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(r) + '\n' for r in records) + tail)
        return path

    def codex(self, session='session-one'):
        return [
            {'type': 'session_meta', 'timestamp': '2026-10-22T00:00:00Z', 'payload': {
                'id': session, 'cli_version': 'test', 'base_instructions': {'text': 'native base'}, 'api_key': 'private-key'}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'developer', 'content': [
                {'type': 'input_text', 'text': 'initial developer'}, {'type': 'thinking', 'text': 'private-thought'}]}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': 'first input'}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'developer', 'content': 'later instruction'}},
        ]

    def shape(self, shape_hash, prompt, session='session-one'):
        return {'type': 'api-request-shape', 'sessionId': session, 'shapeHash': shape_hash,
                'shape': {'system': [{'type': 'text', 'text': prompt}], 'tools': ['private-tool-field']}}

    def request(self, shape_hash, session='session-one'):
        return {'type': 'api-request', 'sessionId': session, 'shapeHash': shape_hash, 'id': 'request-one',
                'timestamp': '2026-10-22T00:00:00Z', 'params': {'api_key': 'private-key'}}

    def test_codex_freezes_only_initial_instructions_and_not_other_log_fields(self):
        path = self.log('codex', self.codex(), '{"incomplete":')
        before = path.read_bytes()
        evidence = read_native_context(self.agent, 'codex')
        self.assertEqual([s['text'] for s in evidence['sections']], ['native base', 'initial developer'])
        self.assertEqual(evidence['sessionId'], 'session-one')
        self.assertEqual(evidence['source'], 'codex.session_meta')
        self.assertEqual(path.read_bytes(), before)
        for forbidden in ['private-key', 'private-thought', 'first input', 'later instruction']:
            self.assertNotIn(forbidden, json.dumps(evidence))

    def test_codex_waits_for_initial_user_boundary_and_rejects_mismatched_session(self):
        self.log('codex', self.codex()[:2], '{"type":')
        self.assertIsNone(read_native_context(self.agent, 'codex'))
        self.log('codex', self.codex('different-session'))
        self.assertIsNone(read_native_context(self.agent, 'codex'))
        (self.agent / 'acp-session.json').write_text('{')
        self.assertIsNone(read_native_context(self.agent, 'codex'))

    def test_claude_uses_first_actual_request_shape_for_the_matching_session(self):
        self.log('claude-code', [self.shape('unused', 'unused prompt'), self.shape('first', 'first prompt'),
                 self.shape('other', 'other session prompt', 'other'), self.request('other', 'other'),
                 self.request('first'), self.shape('later', 'later prompt'), self.request('later')])
        evidence = read_native_context(self.agent, 'claude-code')
        self.assertEqual(evidence['sections'], [{'kind': 'system', 'text': 'first prompt'}])
        self.assertEqual(evidence['requestId'], 'request-one')
        for forbidden in ['private-key', 'private-tool-field', 'other session prompt', 'unused prompt', 'later prompt']:
            self.assertNotIn(forbidden, json.dumps(evidence))

    def test_claude_does_not_substitute_a_later_shape_for_missing_first_request_evidence(self):
        self.log('claude-code', [self.request('missing'), self.shape('later', 'later prompt'), self.request('later')])
        self.assertIsNone(read_native_context(self.agent, 'claude-code'))
        self.log('claude-code', [self.request('first'), self.shape('first', 'first prompt')])
        self.assertIsNotNone(read_native_context(self.agent, 'claude-code'))
        self.log('claude-code', [self.shape('first', 'first prompt')], '{"type":"api-request"')
        self.assertIsNone(read_native_context(self.agent, 'claude-code'))

    def test_capture_is_separate_and_survives_native_log_cleanup(self):
        initial = self.logs / 'initial-context.json'
        initial.write_text('{"systemPrompt":"frozen task"}')
        before = initial.read_bytes()
        path = self.log('claude-code', [self.shape('first', 'native prompt'), self.request('first')])
        with patch('integrations.n2a_acp.control.LOGS', self.logs), patch.dict('os.environ', {'N2A_ENGINE': 'claude-code'}):
            capture_native_context()
            saved = (self.logs / 'native-context.json').read_bytes()
            capture_native_context()
            self.assertEqual((self.logs / 'native-context.json').read_bytes(), saved)
        path.unlink()
        self.assertEqual(read_native_context(self.agent, 'claude-code')['sections'][0]['text'], 'native prompt')
        self.assertEqual(initial.read_bytes(), before)
        (self.agent / 'acp-session.json').write_text('{"sessionId":"other"}')
        self.assertIsNone(read_native_context(self.agent, 'claude-code'))

    def test_optional_capture_failure_does_not_break_turn_completion(self):
        with patch('integrations.n2a_acp.control.read_native_context', side_effect=OSError('unreadable')):
            capture_native_context()

    def test_openclaw_reads_only_first_correlated_native_prompt(self):
        path = self.agent / 'openclaw-hooks.jsonl'
        path.write_text('\n'.join(json.dumps(record) for record in [
            {'type': 'input', 'sessionId': 'other', 'systemPrompt': 'other prompt'},
            {'type': 'input', 'sessionId': 'session-one', 'systemPrompt': 'native and task', 'id': 'first'},
            {'type': 'input', 'sessionId': 'session-one', 'systemPrompt': 'later prompt', 'id': 'second'},
        ]))
        evidence = read_native_context(self.agent, 'openclaw')
        self.assertEqual(evidence['requestId'], 'first')
        self.assertEqual(evidence['sections'], [{'kind': 'system', 'text': 'native and task'}])
        self.assertEqual(evidence['source'], 'openclaw.llm_input')

    def test_malformed_saved_projection_falls_back_to_original_evidence(self):
        (self.logs / 'native-context.json').write_text('{"version":1,"agent":"codex","sessionId":"session-one","sections":"invalid"}')
        self.log('codex', self.codex())
        self.assertEqual(read_native_context(self.agent, 'codex')['sections'][0]['text'], 'native base')
