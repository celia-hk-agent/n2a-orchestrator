import { createOsStore } from '../os/createOsStore';
import { flushKey } from '../os/debouncedPersist';
import * as TimeService from '../os/TimeService';
import NotificationService from '../os/NotificationService';
import { AgentApprovalService } from '../os/AgentApprovalService';
import { resolveAppStrings } from '../os/useAppStrings';
import { getLocale } from '../os/locale';
import { strings } from '../os/res/agentApproval/strings';
import { stringsEn } from '../os/res/agentApproval/strings.en';
import { ScenarioRunner } from './scenarioRunner';

export interface AgentResult {
  notificationId: string;
  summary: string;
  outcome: 'completed' | 'sent';
  timestamp: number;
  scenario?: { runId: string; stepId: string };
}
const store = createOsStore<{ items: AgentResult[] }>('agent_results', { items: [] });

/** A result is a completion report, not an evaluator verdict or an approval bypass. */
export const AgentResults = {
  list: () => store.getState().items,
  submit(notificationId: string, summary: string, outcome: AgentResult['outcome']): AgentResult {
    const previous = store.getState().items.find(item => item.notificationId === notificationId);
    if (previous) return previous;
    const proposals = AgentApprovalService.getState().proposals.filter(p => p.sourceNotificationId === notificationId);
    if (proposals.some(p => p.status !== 'sent' && p.status !== 'rejected')) {
      throw new Error('Resolve the reply proposal before reporting completion; pending, expired or failed proposals are not complete.');
    }
    if (proposals.some(p => p.status === 'rejected')) throw new Error('The user rejected this proposal; do not overwrite that decision.');
    const source = NotificationService.getState().items.find(n => n.id === notificationId && !n.approvalId && (n.appId === 'wechat' || n.appId === 'email'));
    const run = ScenarioRunner.status();
    const receipt = run.receipts.find(r => r.notificationId === notificationId);
    if (!source && !receipt) throw new Error('Incoming notification not found in this phone or current scenario run.');
    const scenario = receipt && run.runId ? { runId: run.runId, stepId: receipt.stepId } : undefined;
    const result: AgentResult = { notificationId, summary, outcome, timestamp: TimeService.now(), ...(scenario ? { scenario } : {}) };
    store.setState({ items: [...store.getState().items, result] });
    flushKey('agent_results');
    if (scenario) ScenarioRunner.agentComplete(scenario.runId, scenario.stepId, summary, outcome);
    const labels = resolveAppStrings(strings, stringsEn, getLocale());
    NotificationService.push({ id: `agent-result-${notificationId}`, title: labels.externalResult, body: summary, autoCancel: false });
    return result;
  },
};
