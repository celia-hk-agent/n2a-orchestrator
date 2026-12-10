"""An idle-run close racing with turn claim must not look like an Agent failure."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import unittest
from unittest.mock import Mock, patch

from integrations.n2a_hermes import runner
from n2a_service.client import N2ATransportError

CLOSED = 'Run is closed; create a new run to replay'


class ClaimRaceTests(unittest.TestCase):
    def client(self, claim_error, confirmed='completed'):
        client = Mock()
        def call(method):
            if method == 'agent.turn.next': raise claim_error
            if isinstance(confirmed, Exception): raise confirmed
            return {'phase': confirmed}
        client.call.side_effect = call
        return client

    def test_confirmed_terminal_states_do_not_claim_again(self):
        for phase in ('completed', 'failed', 'timeout'):
            with self.subTest(phase=phase):
                client = self.client(RuntimeError(CLOSED), phase)
                self.assertEqual(runner.claim_turn_or_terminal(client), (None, phase))
                self.assertEqual([c.args[0] for c in client.call.call_args_list], ['agent.turn.next', 'run.info'])

    def test_closed_text_without_terminal_state_remains_an_error(self):
        for phase in ('ready', 'running', 'playground'):
            error = RuntimeError(CLOSED)
            with self.subTest(phase=phase), self.assertRaises(RuntimeError) as caught:
                runner.claim_turn_or_terminal(self.client(error, phase))
            self.assertIs(caught.exception, error)

    def test_transport_and_other_claim_errors_are_never_reclassified(self):
        for error in (N2ATransportError(CLOSED), RuntimeError('Connection failed'), RuntimeError('Turn unavailable')):
            client = self.client(error)
            with self.subTest(error=type(error).__name__), self.assertRaises(RuntimeError) as caught:
                runner.claim_turn_or_terminal(client)
            self.assertIs(caught.exception, error)
            client.call.assert_called_once_with('agent.turn.next')

    def test_failed_confirmation_remains_an_error(self):
        error = N2ATransportError('status response interrupted')
        with self.assertRaises(N2ATransportError) as caught:
            runner.claim_turn_or_terminal(self.client(RuntimeError(CLOSED), error))
        self.assertIs(caught.exception, error)

    def test_successful_and_empty_claims_preserve_original_results(self):
        for turn in (None, {'turnId': 'turn-1'}):
            client = Mock(); client.call.return_value = turn
            self.assertEqual(runner.claim_turn_or_terminal(client), (turn, None))
            client.call.assert_called_once_with('agent.turn.next')

    def test_runner_exits_cleanly_only_for_completed_race_and_stops_worker(self):
        for terminal, expected_exit in [('completed', 0), ('failed', 1), ('timeout', 1)]:
            with self.subTest(terminal=terminal), TemporaryDirectory() as temp:
                client = Mock(run_id='run-race')
                phases = iter(['running', terminal])
                def call(method):
                    if method == 'agent.context':
                        return {'context': {'user': 'Owner context', 'memory': ''}, 'replyMode': 'approval', 'waitForAgent': False}
                    if method == 'run.info': return {'phase': next(phases)}
                    if method == 'agent.turn.next': raise RuntimeError(CLOSED)
                    self.fail('Unexpected method: ' + method)
                client.call.side_effect = call
                worker = Mock(); worker.receive.return_value = {'kind': 'ready'}
                args = SimpleNamespace(model='test-model', base_url='https://example.invalid/v1', url='http://127.0.0.1:1',
                                       run='run-race', context=Path(temp) / 'context', logs=Path(temp) / 'logs',
                                       max_iterations=1, max_tokens=100, api_mode='responses')
                output = StringIO()
                with patch.dict(os.environ, {'OPENAI_API_KEY': 'test-only', 'N2A_AGENT_TOKEN': 'test-only'}), \
                     patch.object(runner, 'N2AClient', return_value=client), \
                     patch.object(runner, 'HermesProcess', return_value=worker), redirect_stdout(output):
                    self.assertEqual(runner.run(args), expected_exit)
                worker.stop.assert_called_once_with()
                worker.pipe.send.assert_not_called()
                self.assertIn('"kind": "run_finished"', output.getvalue())
                self.assertIn('"phase": "' + terminal + '"', output.getvalue())
                self.assertEqual(sum(c.args[0] == 'agent.turn.next' for c in client.call.call_args_list), 1)
