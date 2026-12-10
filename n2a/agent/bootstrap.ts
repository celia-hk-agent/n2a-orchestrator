import { agentApi } from './runtime';
import { startNotificationAgent } from './notificationAgent';
import { AgentApprovalService } from '../os/AgentApprovalService';
import { ScenarioRunner } from './scenarioRunner';

/** Loaded only for an explicitly enabled debug phone. */
export function connectAgentBridge(session: string) {
  window.__AGENT__ = agentApi;
  // Each debug session starts in manual mode, including phones with an older
  // persisted auto-drafting setting. Preserve all proposals and decisions.
  AgentApprovalService.setEnabled(false);
  ScenarioRunner.restore();
  const stopAgent = startNotificationAgent();
  const events = new EventSource(`/api/agent/events?session=${encodeURIComponent(session)}`);
  let token = '';
  let queue = Promise.resolve();
  events.addEventListener('ready', event => { token = JSON.parse(event.data).token; });
  events.addEventListener('command', event => {
    const command = JSON.parse(event.data);
    // Serialize commands so concurrent Python/UI calls observe committed state.
    queue = queue.then(async () => {
      const result = await agentApi.call(command.method, command.params);
      const response = await fetch('/api/agent/result', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session, token, id: command.id, result }),
      });
      if (!response.ok) throw new Error(`Agent result delivery failed: ${response.status}`);
    }).catch(error => console.error('[Agent bridge]', error));
  });
  const dispose = () => { events.close(); stopAgent(); ScenarioRunner.pause(); };
  window.addEventListener('pagehide', dispose, { once: true });
  if (import.meta.hot) import.meta.hot.dispose(dispose);
}
