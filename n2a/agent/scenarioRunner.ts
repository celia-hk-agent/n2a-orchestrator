import { createOsStore } from '../os/createOsStore';
import { flushKey } from '../os/debouncedPersist';
import * as TimeService from '../os/TimeService';
import NotificationService from '../os/NotificationService';
import { scenarioDelayAfterMs, scenarioTimestamp, validateScenario, type ScenarioScript, type ScenarioStep } from './scenarioFormat';

export interface ScenarioReceipt {
  stepId: string; at: string; timestamp: number; type: ScenarioStep['type'];
  messageId?: string; momentId?: string; notificationId: string | null; wxid?: string;
}
export type AgentCompletionOutcome = 'completed' | 'sent' | 'rejected';
export interface AgentCompletion { stepId: string; timestamp: number; summary: string; outcome?: AgentCompletionOutcome }
export interface ScenarioRunState {
  script: ScenarioScript | null;
  runId: string | null;
  nextIndex: number;
  phase: 'ready' | 'paused' | 'running' | 'waiting' | 'completed' | 'failed';
  receipts: ScenarioReceipt[];
  agentCompletions: Record<string, AgentCompletion>;
  autoContinue: boolean;
  paceMs: number | null;
  lastStepFinishedAt: number | null;
  clockAt: string | null;
  executingStepId: string | null;
  error: string | null;
}
const store = createOsStore<ScenarioRunState>('scenario_run', {
  script: null, runId: null, nextIndex: 0, phase: 'ready', receipts: [], clockAt: null, executingStepId: null, error: null,
  agentCompletions: {}, autoContinue: false, paceMs: null, lastStepFinishedAt: null,
});
let deliver: ((step: ScenarioStep) => Promise<unknown>) | undefined;
let timer: ReturnType<typeof setTimeout> | undefined;
let pending: Promise<ScenarioReceipt> | undefined;
let generation = 0;
function write(patch: Partial<ScenarioRunState>) { store.setState(patch); flushKey('scenario_run'); }
function stopTimer() { generation++; if (timer !== undefined) clearTimeout(timer); timer = undefined; }
function checkRun(runId: string) {
  const state = store.getState();
  if (!state.script || runId !== state.runId) throw new Error('Run changed. Load the script or refresh its status.');
  return state;
}
function waitingFor(state: ScenarioRunState, index = state.nextIndex) {
  return (state.script?.steps[index]?.dependsOn ?? []).filter(id => !Object.prototype.hasOwnProperty.call(state.agentCompletions ?? {}, id));
}
function nextPhase(state: ScenarioRunState): ScenarioRunState['phase'] {
  if (state.nextIndex >= (state.script?.steps.length ?? 0)) return 'completed';
  if (waitingFor(state).length) return 'waiting';
  return state.autoContinue ? 'running' : 'paused';
}
function validatePace(paceMs: number | null | undefined) {
  if (paceMs != null && (!Number.isInteger(paceMs) || paceMs < 0 || paceMs > 10000)) throw new Error('paceMs must be null or 0–10000 milliseconds.');
}
function delayRemaining(state: ScenarioRunState, realNow = TimeService.realNow()) {
  if (!state.script || !state.nextIndex || state.nextIndex >= state.script.steps.length || state.lastStepFinishedAt == null) return 0;
  const delayMs = state.paceMs ?? scenarioDelayAfterMs(state.script, state.script.steps[state.nextIndex - 1]);
  return Math.max(0, state.lastStepFinishedAt + delayMs - realNow);
}
function schedule(runId: string) {
  const epoch = generation;
  timer = setTimeout(async () => {
    timer = undefined;
    const state = store.getState();
    if (epoch !== generation || state.runId !== runId || state.phase !== 'running' || !state.script) return;
    if (delayRemaining(state) > 0) { schedule(runId); return; }
    try { await ScenarioRunner.step(runId, state.script.steps[state.nextIndex].id, true); }
    catch { return; }
    const current = store.getState();
    if (epoch === generation && current.phase === 'running') schedule(runId);
  }, delayRemaining(store.getState()));
}
export const ScenarioRunner = {
  registerDelivery(callback: NonNullable<typeof deliver>) { deliver = callback; },
  subscribe(listener: () => void) { return store.subscribe(listener); },
  status() { const state = store.getState(); const realNow = TimeService.realNow(); return { ...state, waitingFor: waitingFor(state), delayRemainingMs: delayRemaining(state, realNow), realNow, now: TimeService.now(), timeConfig: TimeService.getTimeConfig() }; },
  load(value: unknown) {
    const script = validateScenario(value); // Validate the whole script before changing anything.
    if (pending || store.getState().autoContinue || store.getState().phase === 'running') throw new Error('Pause the current run before loading another script.');
    stopTimer();
    write({ script, runId: crypto.randomUUID(), nextIndex: 0, phase: 'ready', receipts: [], agentCompletions: {}, autoContinue: false, paceMs: null, lastStepFinishedAt: null, executingStepId: null, error: null });
    return this.status();
  },
  async step(runId: string, stepId: string, automatic = false, paceMs?: number | null): Promise<ScenarioReceipt> {
    validatePace(paceMs);
    const state = checkRun(runId);
    const receipt = state.receipts.find(item => item.stepId === stepId);
    if (receipt) return receipt; // A retry of the same completed step never injects twice.
    if (pending) {
      if (state.executingStepId === stepId) return pending;
      throw new Error('Another step is executing.');
    }
    if (state.phase === 'failed') throw new Error(state.error ?? 'Run failed; inspect the application before starting another run.');
    if (state.phase === 'running' && !automatic) throw new Error('Pause automatic playback before stepping manually.');
    const step = state.script!.steps[state.nextIndex];
    if (!step || step.id !== stepId) throw new Error('Steps must execute in order; read scenario.status for the next step.');
    const dependencies = waitingFor(state);
    if (dependencies.length) throw new Error(`Waiting for Agent completion: ${dependencies.join(', ')}`);
    const timing = paceMs === undefined ? state : { ...state, paceMs };
    const remaining = delayRemaining(timing);
    if (remaining > 0) throw new Error(`Waiting for step interval: ${remaining} ms`);
    if (!deliver) throw new Error('Scenario executor is not ready.');
    const epoch = generation;
    write({ executingStepId: stepId, error: null, clockAt: step.at, paceMs: timing.paceMs });
    TimeService.useSimulatedTime(scenarioTimestamp(step.at), false);
    pending = (async () => {
      try {
        const result = await deliver!(step) as { id?: string; contact?: { wxid: string }; message?: { id: string }; moment?: { id: string }; notification?: { id: string } | null };
        checkRun(runId);
        const isMoment = step.type === 'wechat.moments.post';
        const entityId = isMoment ? result.moment?.id : step.type === 'wechat.receive' ? result.message?.id : result.id;
        if (!entityId) throw new Error('Event did not create app content.');
        const notificationId = step.type === 'email.receive' ? NotificationService.getState().items.find(n => n.appId === 'email' && n.route === `/message/${entityId}`)?.id : result.notification?.id;
        const completed: ScenarioReceipt = { stepId, at: step.at, timestamp: scenarioTimestamp(step.at), type: step.type,
          ...(isMoment ? { momentId: entityId } : { messageId: entityId }), notificationId: notificationId ?? null, ...(result.contact ? { wxid: result.contact.wxid } : {}) };
        // App data reaches persistence before marking this step complete.
        flushKey('wechat'); flushKey('email');
        const nextIndex = state.nextIndex + 1;
        const updated = { ...store.getState(), nextIndex, autoContinue: automatic && epoch === generation && store.getState().autoContinue };
        const phase = nextPhase(updated);
        write({ nextIndex, receipts: [...state.receipts, completed], executingStepId: null, lastStepFinishedAt: TimeService.realNow(),
          phase, autoContinue: phase !== 'completed' && updated.autoContinue });
        return completed;
      } catch (error) {
        if (store.getState().runId === runId) {
          stopTimer();
          write({ phase: 'failed', autoContinue: false, executingStepId: null, error: error instanceof Error ? error.message : String(error) });
        }
        throw error;
      } finally { pending = undefined; }
    })();
    return pending;
  },
  play(runId: string, paceMs: number | null = null) {
    const state = checkRun(runId);
    validatePace(paceMs);
    if (state.phase === 'completed' || state.phase === 'running') return this.status();
    if (state.phase === 'failed' || pending) throw new Error('The current run is not ready for playback.');
    stopTimer();
    const phase = waitingFor(state).length ? 'waiting' : 'running';
    write({ phase, autoContinue: true, paceMs });
    if (phase === 'running') schedule(runId);
    return this.status();
  },
  pause() {
    stopTimer();
    write({ autoContinue: false, ...(store.getState().phase === 'running' ? { phase: 'paused' as const } : {}) });
    return this.status();
  },
  agentComplete(runId: string, stepId: string, summary = '', outcome: AgentCompletionOutcome = 'completed') {
    if (!['completed', 'sent', 'rejected'].includes(outcome)) throw new Error('outcome must be completed, sent or rejected');
    const state = checkRun(runId);
    if (!state.receipts.some(receipt => receipt.stepId === stepId)) throw new Error('Cannot complete an Agent task before its event is delivered.');
    if (Object.prototype.hasOwnProperty.call(state.agentCompletions ?? {}, stepId)) return this.status(); // Retried callbacks never advance twice.
    write({ agentCompletions: { ...state.agentCompletions, [stepId]: { stepId, timestamp: TimeService.now(), summary, outcome } } });
    if (state.phase === 'waiting' && !pending) {
      const phase = nextPhase(store.getState());
      write({ phase });
      if (phase === 'running') schedule(runId);
    }
    return this.status();
  },
  realTime() {
    this.pause(); write({ clockAt: null });
    TimeService.setSpeed(1); TimeService.useRealTime();
    return this.status();
  },
  restore() {
    stopTimer();
    const state = store.getState();
    write({ autoContinue: false });
    if (state.executingStepId) write({ phase: 'failed', error: `Interrupted at ${state.executingStepId}; inspect app data before starting a new run.`, executingStepId: null });
    else if (state.phase === 'running' || state.phase === 'waiting') write({ phase: nextPhase(store.getState()) });
    if (state.clockAt) TimeService.useSimulatedTime(scenarioTimestamp(state.clockAt), false);
  },
};
