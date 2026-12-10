"""Serial turn-loop regressions extracted from the original host driver tests."""
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from n2a_orchestrator.agent_loop import AgentTurnLoop as N2ADriver


class DriverTests(unittest.IsolatedAsyncioTestCase):
    def make_driver(self):
        driver = object.__new__(N2ADriver)
        driver.connector = SimpleNamespace(initialize=AsyncMock(), validate_resume=Mock(), close=AsyncMock())
        return driver



    def turn(self, content):
        return {'turn': {'observation': content, 'deadlineAt': time.time()*1000 + 60000}}

    async def test_inputs_are_serial_and_preserve_user_text(self):
        driver = self.make_driver()
        pending = [self.turn('通知'), self.turn('用户原文\n第二行'), {'phase': 'completed'}]
        events = []

        async def control(action, error=None):
            events.append(action)
            if action == 'next':
                return pending.pop(0)
            if action == 'finish':
                return {'completion': {'outcome': 'completed'}}

        async def execute(text, budget):
            events.append(text)
            self.assertGreater(budget, 0)

        driver.control = control
        await driver.run(execute)
        self.assertEqual(events, ['next', '通知', 'finish', 'next', '用户原文\n第二行', 'finish', 'next', 'stop'])
        driver.connector.validate_resume.assert_called_once()
        driver.connector.close.assert_awaited_once_with(False)

    async def test_stop_precedes_failure_report_and_no_next_input_runs(self):
        driver = self.make_driver()
        events = []

        async def control(action, error=None):
            events.append(action)
            if action == 'next':
                return self.turn('input')

        driver.control = control
        with self.assertRaises(TimeoutError):
            await driver.run(AsyncMock(side_effect=TimeoutError('budget')))
        self.assertEqual(events, ['next', 'stop', 'finish', 'stop'])
        driver.connector.close.assert_awaited_once_with(True)

    def failing_run(self, allow, native_settled=True):
        driver = self.make_driver()
        driver.connector.accept_failed_turn = AsyncMock()
        pending = [{'turn': {**self.turn('first')['turn'], 'continueAfterFailedTurn': allow}},
                   {'turn': {**self.turn('second')['turn'], 'continueAfterFailedTurn': allow}},
                   {'phase': 'completed'}]
        events = []

        async def control(action, error=None):
            events.append((action, error))
            if action == 'next':
                return pending.pop(0)
            if action == 'finish':
                return {'completion': {'outcome': 'failed' if error else 'completed'}}

        async def execute(text, budget):
            events.append(('execute', text))
            if text == 'first':
                error = RuntimeError('Hermes turn did not complete: failed')
                error.native_settled = native_settled
                raise error

        driver.control = control
        return driver, execute, events

    async def test_failed_turn_is_recorded_and_the_run_continues_when_allowed(self):
        driver, execute, events = self.failing_run(True)
        await driver.run(execute)
        self.assertEqual([e[0] for e in events],
                         ['next', 'execute', 'finish', 'next', 'execute', 'finish', 'next', 'stop'])
        self.assertIn('did not complete', events[2][1])
        driver.connector.accept_failed_turn.assert_awaited_once()
        driver.connector.validate_resume.assert_called_once()
        driver.connector.close.assert_awaited_once_with(False)

    async def test_failed_turn_ends_graded_runs(self):
        driver, execute, events = self.failing_run(False)
        with self.assertRaisesRegex(RuntimeError, 'did not complete'):
            await driver.run(execute)
        self.assertEqual([e[0] for e in events], ['next', 'execute', 'stop', 'finish', 'stop'])
        driver.connector.accept_failed_turn.assert_not_awaited()
        driver.connector.close.assert_awaited_once_with(True)

    async def test_unknown_native_outcome_ends_the_run_even_when_allowed(self):
        driver, execute, events = self.failing_run(True, native_settled=False)
        with self.assertRaisesRegex(RuntimeError, 'did not complete'):
            await driver.run(execute)
        self.assertEqual([e[0] for e in events], ['next', 'execute', 'stop', 'finish', 'stop'])
        driver.connector.accept_failed_turn.assert_not_awaited()

    async def test_failed_completion_skips_the_native_checkpoint_when_allowed(self):
        for allow in (True, False):
            driver = self.make_driver()
            driver.connector.checkpoint = AsyncMock()
            pending = [{'turn': {**self.turn('first')['turn'], 'continueAfterFailedTurn': allow}}, {'phase': 'completed'}]

            async def control(action, error=None):
                if action == 'next':
                    return pending.pop(0)
                return {'completion': {'outcome': 'failed'}}

            driver.control = control
            if allow:
                await driver.run(AsyncMock())
            else:
                with self.assertRaisesRegex(RuntimeError, 'did not complete normally'):
                    await driver.run(AsyncMock())
            driver.connector.checkpoint.assert_not_awaited()


    async def test_missing_native_history_never_starts_a_fresh_second_turn(self):
        driver = self.make_driver()
        driver.connector.validate_resume.side_effect = RuntimeError('missing native session')
        next_inputs = [self.turn('first'), self.turn('second')]

        async def control(action, error=None):
            if action == 'next':
                return next_inputs.pop(0)
            return {'completion': {'outcome': 'completed'}}

        driver.control = control
        execute = AsyncMock()
        with self.assertRaisesRegex(RuntimeError, 'missing native session'):
            await driver.run(execute)
        self.assertEqual(execute.await_count, 1)
