import { useWechatStore } from '../apps/Wechat/state';
import type { ContactItem } from '../apps/Wechat/types';
import { useEmailStore } from '../apps/Email/state';
import defaultAvatar from '../apps/Wechat/assets/avatars/avatar_default.jpg';
import NotificationService from '../os/NotificationService';
import { AgentApprovalService } from '../os/AgentApprovalService';
import { cancelPendingReplyProposals, requestReplyProposal, scanNotifications, submitReplyProposal } from './notificationAgent';
import { flushKey } from '../os/debouncedPersist';
import { commands, type ApiResult } from './catalog';
import { ScenarioRunner } from './scenarioRunner';
import { validateScenario } from './scenarioFormat';
import { AgentResults } from './results';

type Params = Record<string, unknown>;
class ApiError extends Error {
  constructor(public code: string, message: string) { super(message); }
}
function required(p: Params, key: string, max = 10000): string {
  const v = p[key];
  if (typeof v !== 'string' || !v.trim() || v.length > max) throw new ApiError('INVALID_PARAMS', `${key} must be a non-empty string (max ${max} characters)`);
  return v.trim();
}
function optional(p: Params, key: string, max = 10000): string | undefined {
  if (p[key] === undefined || p[key] === '') return undefined;
  return required(p, key, max);
}
function notificationOptions(p: Params) {
  if (p.notify !== undefined && typeof p.notify !== 'boolean') throw new ApiError('INVALID_PARAMS', 'notify must be boolean');
  return { notify: p.notify !== false };
}
function limit(p: Params): number {
  if (p.limit === undefined) return 100;
  if (!Number.isInteger(p.limit) || Number(p.limit) < 1 || Number(p.limit) > 500) throw new ApiError('INVALID_PARAMS', 'limit must be an integer from 1 to 500');
  return Number(p.limit);
}
function contact(p: Params, create = false): ContactItem {
  const state = useWechatStore.getState();
  const wxid = optional(p, 'wxid', 200);
  const name = optional(p, 'name', 100);
  if (!wxid && !name) throw new ApiError('INVALID_PARAMS', 'Provide wxid or name');
  const matches = state.contacts.filter(c => wxid ? c.wxid === wxid : c.name === name || c.alias === name);
  if (matches.length > 1) throw new ApiError('AMBIGUOUS_CONTACT', 'Multiple contacts match; use wxid');
  if (matches[0]) return matches[0];
  if (!create) throw new ApiError('NOT_FOUND', 'Contact not found');
  if (!name) throw new ApiError('INVALID_PARAMS', 'name is required to create a contact');
  if (wxid === state.user.wxid) throw new ApiError('INVALID_PARAMS', 'Cannot inject a message from yourself');
  const created = { wxid: wxid ?? `wxid_scenario_${crypto.randomUUID()}`, name, avatar: defaultAvatar };
  state.addContact(created);
  return created;
}
function publicContact(c: ReturnType<typeof contact>) {
  return { wxid: c.wxid, name: c.name, alias: c.alias, avatar: c.avatar, isBlacklisted: !!c.isBlacklisted };
}
function visibleMoments() {
  const s = useWechatStore.getState();
  return s.moments.filter(m => m.wxid === s.user.wxid || !s.contacts.some(c => c.wxid === m.wxid && (c.hideTheirMoments || c.permissionMode === 'chatOnly')));
}
function moment(p: Params) {
  const id = required(p, 'momentId', 200);
  const found = visibleMoments().find(m => m.id === id);
  if (!found) throw new ApiError('NOT_FOUND', 'Visible moment not found');
  return found;
}
function email(p: Params) {
  const id = required(p, 'id', 200);
  const found = useEmailStore.getState().messages.find(m => m.id === id);
  if (!found) throw new ApiError('NOT_FOUND', 'Email not found');
  return found;
}
function notification(p: Params) {
  const id = required(p, 'id', 200);
  const found = NotificationService.getState().items.find(n => n.id === id);
  if (!found) throw new ApiError('NOT_FOUND', 'Notification not found');
  return found;
}
function chatSummaries() {
  return useWechatStore.getState().chats.map(c => ({ id: c.id, user: c.user, isMuted: c.isMuted, messageCount: c.messages.filter(m => m.type !== 'time').length, lastMessage: c.messages.at(-1) }));
}
function os() {
  if (typeof window === 'undefined' || !window.__OS__) throw new ApiError('PHONE_NOT_READY', 'Wait for the phone to finish booting');
  return window.__OS__;
}

async function execute(method: string, p: Params): Promise<unknown> {
  const wechat = useWechatStore.getState();
  switch (method) {
    case 'system.methods': return commands;
    case 'system.info': {
      const state = ScenarioRunner.status();
      return { user: { wxid: wechat.user.wxid, name: wechat.user.name }, now: state.now, timeConfig: state.timeConfig };
    }
    case 'agent.results.list': return AgentResults.list();
    case 'agent.results.submit': {
      const outcome = p.outcome ?? 'completed';
      if (outcome !== 'completed' && outcome !== 'sent') throw new ApiError('INVALID_PARAMS', 'outcome must be completed or sent');
      return AgentResults.submit(required(p, 'notificationId', 200), required(p, 'summary', 2000), outcome);
    }
    case 'system.snapshot': return {
      user: { wxid: wechat.user.wxid, name: wechat.user.name },
      contacts: wechat.contacts.map(publicContact), chats: chatSummaries(),
      moments: visibleMoments(), emails: useEmailStore.getState().messages,
      notifications: NotificationService.getState(),
      agent: AgentApprovalService.getState(),
      scenario: ScenarioRunner.status(),
    };
    case 'scenario.validate': return validateScenario(p.script);
    case 'scenario.load': return ScenarioRunner.load(p.script);
    case 'scenario.status': return ScenarioRunner.status();
    case 'scenario.agent.complete': {
      const outcome = p.outcome ?? 'completed';
      if (outcome !== 'completed' && outcome !== 'sent' && outcome !== 'rejected') throw new ApiError('INVALID_PARAMS', 'outcome must be completed, sent or rejected');
      return ScenarioRunner.agentComplete(required(p, 'runId', 100), required(p, 'stepId', 100), optional(p, 'summary', 2000), outcome);
    }
    case 'scenario.step': return ScenarioRunner.step(required(p, 'runId', 100), required(p, 'stepId', 100), false, p.paceMs as number | null | undefined);
    case 'scenario.play': return ScenarioRunner.play(required(p, 'runId', 100), (p.paceMs ?? null) as number | null);
    case 'scenario.pause': return ScenarioRunner.pause();
    case 'scenario.time.real': return ScenarioRunner.realTime();
    case 'agent.status': return { ...AgentApprovalService.getState(), mode: 'mock', requiresApproval: true };
    case 'agent.configure': {
      if (p.enabled === undefined && p.responseDelayMs === undefined) throw new ApiError('INVALID_PARAMS', 'Provide enabled or responseDelayMs');
      if (p.enabled !== undefined && typeof p.enabled !== 'boolean') throw new ApiError('INVALID_PARAMS', 'enabled must be boolean');
      if (p.responseDelayMs !== undefined && (!Number.isInteger(p.responseDelayMs) || Number(p.responseDelayMs) < 0 || Number(p.responseDelayMs) > 10000)) throw new ApiError('INVALID_PARAMS', 'responseDelayMs must be 0–10000 milliseconds');
      if (p.responseDelayMs !== undefined) AgentApprovalService.setResponseDelay(Number(p.responseDelayMs));
      if (typeof p.enabled === 'boolean') AgentApprovalService.setEnabled(p.enabled);
      if (p.enabled === false) cancelPendingReplyProposals();
      return scanNotifications();
    }
    case 'agent.scan': return scanNotifications(true);
    case 'agent.proposals.generate': {
      const id = required(p, 'notificationId', 200);
      try { return requestReplyProposal(id); }
      catch (error) { throw new ApiError('PROPOSAL_REJECTED', error instanceof Error ? error.message : String(error)); }
    }
    case 'agent.proposals.list': return AgentApprovalService.getState().proposals;
    case 'agent.proposals.get': {
      const id = required(p, 'id', 200);
      const proposal = AgentApprovalService.getState().proposals.find(item => item.id === id);
      if (!proposal) throw new ApiError('NOT_FOUND', 'Proposal not found');
      return proposal;
    }
    case 'agent.proposals.submit': {
      const id = required(p, 'notificationId', 200), content = required(p, 'content');
      const reason = optional(p, 'reason', 2000) ?? '';
      try { return submitReplyProposal(id, content, reason); }
      catch (error) { throw new ApiError('PROPOSAL_REJECTED', error instanceof Error ? error.message : String(error)); }
    }
    case 'agent.proposals.show': AgentApprovalService.restorePending(); os().lockScreen.unlock(); os().shade.open('notifications'); return { screen: 'notifications' };
    case 'scenario.wechat.receive': {
      const content = required(p, 'content'); // Validate before creating any contact.
      const options = notificationOptions(p);
      const sender = contact(p, true);
      if (sender.isBlacklisted || sender.wxid === wechat.user.wxid) throw new ApiError('DELIVERY_BLOCKED', 'Sender is blocked or is the current user');
      const before = new Set(NotificationService.getState().items.map(n => n.id));
      useWechatStore.getState().receiveMessage(sender.wxid, content, options);
      return {
        contact: publicContact(sender), message: useWechatStore.getState().chats.find(c => c.id === sender.wxid)?.messages.at(-1),
        notification: NotificationService.getState().items.find(n => n.appId === 'wechat' && !before.has(n.id)) ?? null,
      };
    }
    case 'scenario.wechat.moments.post': {
      const content = required(p, 'content');
      const options = notificationOptions(p);
      const author = contact(p, true);
      if (author.isBlacklisted || author.wxid === wechat.user.wxid) throw new ApiError('DELIVERY_BLOCKED', 'Author is blocked or is the current user');
      const before = new Set(NotificationService.getState().items.map(n => n.id));
      const posted = useWechatStore.getState().receiveMoment(author.wxid, content, options);
      return {
        contact: publicContact(author), moment: posted,
        notification: NotificationService.getState().items.find(n => n.appId === 'wechat' && !before.has(n.id)) ?? null,
      };
    }
    case 'wechat.contacts.list': {
      const query = optional(p, 'query', 100)?.toLowerCase() ?? '';
      return wechat.contacts.filter(c => `${c.name} ${c.alias ?? ''} ${c.wxid}`.toLowerCase().includes(query)).map(publicContact);
    }
    case 'wechat.chats.list': return chatSummaries();
    case 'wechat.messages.list': {
      const count = limit(p);
      const peer = contact(p);
      return (wechat.chats.find(c => c.id === peer.wxid)?.messages ?? []).filter(m => m.type !== 'time').slice(-count);
    }
    case 'wechat.messages.send': {
      const content = required(p, 'content');
      const peer = contact(p);
      if (peer.isBlacklisted) throw new ApiError('DELIVERY_BLOCKED', 'Contact is blocked');
      wechat.sendMessage(peer.wxid, content);
      return useWechatStore.getState().chats.find(c => c.id === peer.wxid)?.messages.at(-1);
    }
    case 'wechat.moments.list': return visibleMoments().slice(0, limit(p));
    case 'wechat.moments.post': {
      const content = required(p, 'content');
      const location = optional(p, 'location', 200);
      const images = p.images ?? [];
      if (!Array.isArray(images) || images.length > 9 || images.some(v => typeof v !== 'string' || !/^(https?:\/\/|\/sdcard\/)/.test(v))) throw new ApiError('INVALID_PARAMS', 'images must contain at most 9 HTTP(S) or /sdcard/ paths');
      wechat.postMoment(content, images, location);
      return useWechatStore.getState().moments[0];
    }
    case 'wechat.moments.like': {
      const found = moment(p);
      if (typeof p.liked !== 'boolean') throw new ApiError('INVALID_PARAMS', 'liked must be boolean');
      wechat.setMomentLiked(found.id, p.liked);
      return useWechatStore.getState().moments.find(m => m.id === found.id);
    }
    case 'wechat.moments.comment': {
      const content = required(p, 'content', 2000);
      const found = moment(p);
      wechat.commentMoment(found.id, content);
      return useWechatStore.getState().moments.find(m => m.id === found.id);
    }
    case 'scenario.email.receive': {
      const options = notificationOptions(p);
      const fromName = required(p, 'fromName', 100), from = required(p, 'from', 254);
      const subject = required(p, 'subject', 300), body = required(p, 'body', 50000);
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(from)) throw new ApiError('INVALID_PARAMS', 'from must be an email address');
      return useEmailStore.getState().receive({ fromName, from, subject, body }, options);
    }
    case 'email.messages.list': {
      if (p.folder !== undefined && p.folder !== 'inbox' && p.folder !== 'sent') throw new ApiError('INVALID_PARAMS', 'folder must be inbox or sent');
      return useEmailStore.getState().messages.filter(m => !p.folder || m.folder === p.folder).slice(0, limit(p));
    }
    case 'email.messages.get': {
      const found = email(p);
      useEmailStore.getState().markRead(found.id);
      return { ...found, read: true };
    }
    case 'email.messages.reply': {
      const body = required(p, 'body', 50000);
      const found = email(p);
      if (found.folder !== 'inbox') throw new ApiError('INVALID_PARAMS', 'Only inbox messages can be replied to');
      return useEmailStore.getState().reply(found.id, body);
    }
    case 'notifications.list': return NotificationService.getState();
    case 'notifications.markRead': { const found = notification(p); NotificationService.markRead(found.id); return { ...found, read: true }; }
    case 'notifications.dismiss': { const found = notification(p); NotificationService.dismiss(found.id); return { id: found.id, dismissed: true }; }
    case 'phone.open': {
      const appId = required(p, 'appId', 100), route = optional(p, 'route', 300) ?? '/';
      if (!['wechat', 'email'].includes(appId)) throw new ApiError('INVALID_PARAMS', 'Supported appId: wechat, email');
      if (!route.startsWith('/') || route.startsWith('//')) throw new ApiError('INVALID_PARAMS', 'route must be an app-relative path');
      os().lockScreen.unlock(); os().shade.close();
      await os().openApp(appId, route);
      return { appId, route };
    }
    case 'phone.home': os().shade.close(); os().goHome(); return { screen: 'home' };
    case 'phone.notifications': os().lockScreen.unlock(); os().shade.open('notifications'); return { screen: 'notifications' };
    case 'phone.lock': os().lockScreen.lock(); return { locked: true };
    case 'phone.unlock': os().lockScreen.unlock(); return { locked: false };
    default: throw new ApiError('METHOD_NOT_FOUND', `Unknown method: ${method}`);
  }
}

ScenarioRunner.registerDelivery(step => execute(`scenario.${step.type}`, { ...step.data, notify: step.notify ?? true }));

export const agentApi = {
  version: 1,
  commands,
  async call(method: string, params: unknown = {}): Promise<ApiResult> {
    try {
      if (!params || typeof params !== 'object' || Array.isArray(params)) throw new ApiError('INVALID_PARAMS', 'params must be an object');
      const data = await execute(method, params as Params);
      flushKey('wechat'); flushKey('email');
      return { ok: true, data: JSON.parse(JSON.stringify(data ?? null)) };
    } catch (error) {
      return { ok: false, error: { code: error instanceof ApiError ? error.code : 'INTERNAL_ERROR', message: error instanceof Error ? error.message : String(error) } };
    }
  },
};

declare global { interface Window { __AGENT__: typeof agentApi } }
