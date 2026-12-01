"""Serial turn admission and completion via control/session interfaces.

No Harbor imports, Docker commands or provider SDKs belong in this module.
The host supplies control(action, error), connector, and execute_turn.
"""
import asyncio
import time
from .ports import AgentSession, Control, ExecuteTurn


class AgentTurnLoop:
    connector: AgentSession
    control: Control

    async def run(self, execute_turn: ExecuteTurn):
        active = False
        completed = 0
        aborted = True
        try:
            await self.connector.initialize(self.control)
            while True:
                result = await self.control('next')
                if 'rollback' in result:
                    try:
                        await self.connector.restore(result['rollback'], self.control)
                    except Exception as error:
                        await self.control('restore_failed', str(error))
                    continue
                if 'phase' in result:
                    if result['phase'] != 'completed':
                        raise RuntimeError('N2A run ended with phase ' + result['phase'])
                    aborted = False
                    return
                if 'turn' not in result:
                    continue
                active = True
                turn = result['turn']
                # Server decision (`execution.continueAfterFailedTurn`): a failed turn is recorded
                # and the run goes on instead of ending. Graded tasks keep the strict default.
                tolerate = turn.get('continueAfterFailedTurn') is True
                if completed:
                    self.connector.validate_resume()
                budget = max(.01, (turn['deadlineAt'] - time.time() * 1000) / 1000)
                try:
                    await execute_turn(turn['observation'], budget)
                except Exception as exc:
                    # Only a committed native failure (e.g. the provider still failed after its
                    # retries) is safe to pass over. Timeouts, lost connections and unknown
                    # outcomes keep the stop/finish/raise path below.
                    if not (tolerate and getattr(exc, 'native_settled', False)
                            and hasattr(self.connector, 'accept_failed_turn')):
                        raise
                    await self.control('finish', f'{type(exc).__name__}: {exc}')
                    active = False
                    await self.connector.accept_failed_turn()
                    completed += 1
                    continue
                finished = await self.control('finish')
                active = False
                if finished['completion']['outcome'] != 'completed':
                    if not tolerate:
                        raise RuntimeError('Agent turn did not complete normally')
                    # No native checkpoint: a failed boundary is not offered as a restore point.
                    completed += 1
                    continue
                if hasattr(self.connector, 'checkpoint'):
                    await self.connector.checkpoint(self.control)
                completed += 1
        except BaseException as exc:
            # Cancellation of an await does not kill Docker exec's children.
            # Fence the process group before releasing the event gate.
            await asyncio.shield(self.control('stop'))
            if active:
                try:
                    await asyncio.shield(self.control('finish', f'{type(exc).__name__}: {exc}'))
                except Exception:
                    pass  # N2A may already have closed an expired turn.
            raise
        finally:
            try:
                await asyncio.shield(self.connector.close(aborted))
            finally:
                await asyncio.shield(self.control('stop'))
