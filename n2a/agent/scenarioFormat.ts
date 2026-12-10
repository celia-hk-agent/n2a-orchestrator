import * as TimeService from '../os/TimeService';

export const DEFAULT_STEP_DELAY_MS = 1500;
export type ScenarioStep = { id: string; at: string; notify?: boolean; dependsOn?: string[]; delayAfterMs?: number } & (
  { type: 'wechat.receive'; data: { name: string; wxid?: string; content: string } } |
  { type: 'wechat.moments.post'; data: { name: string; wxid?: string; content: string } } |
  { type: 'email.receive'; data: { fromName: string; from: string; subject: string; body: string } }
);
export interface ScenarioScript {
  $schema?: string;
  version: 1;
  id: string;
  title: string;
  description?: string;
  defaults?: { delayAfterMs?: number };
  steps: ScenarioStep[];
}
const fail = (path: string, message: string): never => { throw new Error(`${path}: ${message}`); };
export function scenarioDelayAfterMs(script: ScenarioScript, step: ScenarioStep) {
  return step.delayAfterMs ?? script.defaults?.delayAfterMs ?? DEFAULT_STEP_DELAY_MS;
}
function delay(value: unknown, path: string): number {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0 || value > 60000) return fail(path, 'must be an integer from 0 to 60000 milliseconds');
  return value;
}
function object(value: unknown, path: string, allowed: string[]): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return fail(path, 'must be an object');
  const data = value as Record<string, unknown>;
  for (const key of Object.keys(data)) if (!allowed.includes(key)) fail(`${path}.${key}`, 'unknown field');
  return data;
}
function text(data: Record<string, unknown>, key: string, path: string, max: number) {
  const value = data[key];
  if (typeof value !== 'string' || !value.trim() || value.length > max) return fail(`${path}.${key}`, `must contain 1–${max} characters`);
  return value.trim();
}
function id(data: Record<string, unknown>, path: string) {
  const value = text(data, 'id', path, 100);
  if (!/^[a-zA-Z0-9_-]+$/.test(value)) fail(`${path}.id`, 'use letters, numbers, underscore or hyphen');
  return value;
}
/** ISO 8601 with an explicit offset, rejecting normalized dates such as Feb 30. */
export function scenarioTimestamp(at: string, path = 'at'): number {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(Z|[+-]\d{2}:\d{2})$/.exec(at);
  if (!match) return fail(path, 'use YYYY-MM-DDTHH:mm:ss+08:00 (or Z), including timezone');
  const [, y, m, d, h, minute, second, zone] = match;
  const year = +y, month = +m;
  const days = [31, year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0) ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  if (year < 2000 || year > 2099 || month < 1 || month > 12 || +d < 1 || +d > days[month - 1] || +h > 23 || +minute > 59 || +second > 59) fail(path, 'invalid calendar date/time; supported years: 2000–2099');
  if (zone !== 'Z' && (+zone.slice(1, 3) > 14 || +zone.slice(4) > 59 || (+zone.slice(1, 3) === 14 && +zone.slice(4) !== 0))) fail(path, 'invalid timezone offset');
  return TimeService.parseToTimestamp(at);
}
export function validateScenario(value: unknown): ScenarioScript {
  if (new TextEncoder().encode(JSON.stringify(value)).length > 65536) fail('script', 'must not exceed 64 KiB');
  const root = object(value, 'script', ['$schema', 'version', 'id', 'title', 'description', 'defaults', 'steps']);
  if (root.version !== 1) fail('version', 'only version 1 is supported');
  if (!Array.isArray(root.steps) || !root.steps.length || root.steps.length > 100) fail('steps', 'must contain 1–100 steps');
  let defaults: ScenarioScript['defaults'];
  if (root.defaults !== undefined) {
    const data = object(root.defaults, 'defaults', ['delayAfterMs']);
    defaults = data.delayAfterMs === undefined ? {} : { delayAfterMs: delay(data.delayAfterMs, 'defaults.delayAfterMs') };
  }
  const ids = new Set<string>();
  let previous = -Infinity;
  const steps = (root.steps as unknown[]).map((value, index): ScenarioStep => {
    const path = `steps[${index}]`;
    const step = object(value, path, ['id', 'at', 'type', 'notify', 'dependsOn', 'delayAfterMs', 'data']);
    const stepId = id(step, path), at = text(step, 'at', path, 25), timestamp = scenarioTimestamp(at, `${path}.at`);
    if (ids.has(stepId)) fail(`${path}.id`, 'duplicate step id');
    if (timestamp < previous) fail(`${path}.at`, 'must not be earlier than the previous step');
    if (step.dependsOn !== undefined) {
      if (!Array.isArray(step.dependsOn) || step.dependsOn.length > 100) fail(`${path}.dependsOn`, 'must be an array of earlier step IDs');
      const dependencies = step.dependsOn as unknown[];
      if (dependencies.some(dependency => typeof dependency !== 'string' || !ids.has(dependency))) fail(`${path}.dependsOn`, 'each dependency must reference an earlier step');
      if (new Set(dependencies).size !== dependencies.length) fail(`${path}.dependsOn`, 'duplicate dependency');
    }
    ids.add(stepId); previous = timestamp;
    if (step.notify !== undefined && typeof step.notify !== 'boolean') fail(`${path}.notify`, 'must be boolean (true or false)');
    const base = { id: stepId, at, ...(typeof step.notify === 'boolean' ? { notify: step.notify } : {}), ...(step.dependsOn !== undefined ? { dependsOn: [...step.dependsOn as string[]] } : {}), ...(step.delayAfterMs !== undefined ? { delayAfterMs: delay(step.delayAfterMs, `${path}.delayAfterMs`) } : {}) };
    if (step.type === 'wechat.receive' || step.type === 'wechat.moments.post') {
      const data = object(step.data, `${path}.data`, ['name', 'wxid', 'content']);
      return { ...base, type: step.type, data: { name: text(data, 'name', `${path}.data`, 100), content: text(data, 'content', `${path}.data`, 10000), ...(data.wxid !== undefined ? { wxid: text(data, 'wxid', `${path}.data`, 200) } : {}) } };
    }
    if (step.type === 'email.receive') {
      const data = object(step.data, `${path}.data`, ['fromName', 'from', 'subject', 'body']);
      const from = text(data, 'from', `${path}.data`, 254);
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(from)) fail(`${path}.data.from`, 'must be an email address');
      return { ...base, type: step.type, data: { from, fromName: text(data, 'fromName', `${path}.data`, 100), subject: text(data, 'subject', `${path}.data`, 300), body: text(data, 'body', `${path}.data`, 50000) } };
    }
    return fail(`${path}.type`, 'supported: wechat.receive, wechat.moments.post, email.receive');
  });
  return { version: 1, id: id(root, 'script'), title: text(root, 'title', 'script', 200), steps,
    ...(defaults !== undefined ? { defaults } : {}),
    ...(root.description !== undefined ? { description: text(root, 'description', 'script', 2000) } : {}),
    ...(root.$schema !== undefined ? { $schema: text(root, '$schema', 'script', 500) } : {}),
  };
}
