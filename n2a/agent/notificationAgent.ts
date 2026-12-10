import { useWechatStore } from '../apps/Wechat/state';
import { useEmailStore } from '../apps/Email/state';
import { AgentApprovalService, type ReplyProposal } from '../os/AgentApprovalService';
import NotificationService from '../os/NotificationService';
import { flushKey } from '../os/debouncedPersist';
import { resolveAppStrings } from '../os/useAppStrings';
import { getLocale } from '../os/locale';
import type { OSNotification } from '../os/types';
import { strings } from '../os/res/agentApproval/strings';
import { stringsEn } from '../os/res/agentApproval/strings.en';
import { ScenarioRunner } from './scenarioRunner';

function valid(proposal: Pick<ReplyProposal, 'kind' | 'sourceMessageId' | 'recipientWxid' | 'recipientAddress' | 'sourceSubject' | 'originalContent'>) {
  if (proposal.kind === 'email.reply') {
    const state = useEmailStore.getState();
    const original = state.messages.find(m => m.id === proposal.sourceMessageId && m.folder === 'inbox');
    return !!original && original.from === proposal.recipientAddress && original.subject === proposal.sourceSubject &&
      original.body === proposal.originalContent && original.to === state.account.address &&
      !state.messages.some(m => m.folder === 'sent' && m.replyTo === original.id);
  }
  const state = useWechatStore.getState();
  const peer = state.contacts.find(c => c.wxid === proposal.recipientWxid);
  const latest = state.chats.find(c => c.id === proposal.recipientWxid)?.messages.filter(m => m.type !== 'time').at(-1);
  return !!peer && !peer.isBlacklisted && state.auth.session.loggedIn &&
    latest?.id === proposal.sourceMessageId && latest.senderId === peer.wxid && latest.type === 'text' && latest.content === proposal.originalContent;
}
AgentApprovalService.registerExecutor({
  validate: valid,
  send(proposal) {
    if (!valid(proposal)) throw new Error('Conversation changed');
    if (proposal.kind === 'email.reply') {
      const sent = useEmailStore.getState().reply(proposal.sourceMessageId, proposal.draft);
      flushKey('email');
      return sent.id;
    }
    if (!proposal.recipientWxid) throw new Error('WeChat recipient missing');
    useWechatStore.getState().sendMessage(proposal.recipientWxid, proposal.draft, { generateAIReply: proposal.producer !== 'mock' });
    const state = useWechatStore.getState();
    const sent = state.chats.find(c => c.id === proposal.recipientWxid)?.messages.at(-1);
    if (!sent || sent.senderId !== state.user.wxid || sent.content !== proposal.draft) throw new Error('Message was not sent');
    flushKey('wechat');
    return sent.id;
  },
});

function source(notification: OSNotification) {
  if (notification.approvalId) return;
  if (notification.appId === 'email') {
    const state = useEmailStore.getState();
    const message = state.messages.find(m => m.folder === 'inbox' && notification.route === `/message/${m.id}`);
    if (!message || notification.body !== message.body) return;
    return { kind: 'email.reply' as const, sourceNotificationId: notification.id, sourceMessageId: message.id,
      recipientAddress: message.from, recipientName: message.fromName, sourceSubject: message.subject, originalContent: message.body };
  }
  if (notification.appId !== 'wechat' || notification.approvalId || !notification.sourceMessageId) return;
  const state = useWechatStore.getState();
  const chat = state.chats.find(c => c.messages.some(m => m.id === notification.sourceMessageId));
  const message = chat?.messages.find(m => m.id === notification.sourceMessageId);
  const peer = state.contacts.find(c => c.wxid === chat?.id);
  // Only use content actually disclosed in the notification (respect preview privacy).
  if (!chat || !message || !peer || message.senderId !== peer.wxid || message.type !== 'text' || notification.body !== message.content) return;
  return { kind: 'wechat.reply' as const, sourceNotificationId: notification.id, sourceMessageId: message.id, recipientWxid: peer.wxid, recipientName: peer.alias || peer.name, originalContent: message.content };
}

/** Deterministic demo only: no random mock reply and no claim of model inference. */
export function suggestReply(content: string): { draft: string; reason: string } | undefined {
  const t = resolveAppStrings(strings, stringsEn, getLocale());
  if (!/[?？]|请|麻烦|能否|可以.*吗|回复|确认|帮我|记得|提醒|please|could you|can you|confirm|let me know/i.test(content)) return;
  if (/开会|会议|meeting/i.test(content) && /确认|回复|参加|confirm|attend/i.test(content)) {
    const topic = content.split(/[，,。.!！?？\n]/)[0]?.trim();
    const draft = /[\u4e00-\u9fff]/.test(content) && topic && topic.length <= 80 && !/[请帮麻烦]/.test(topic)
      ? t.replyConfirmTopic.replace('{topic}', topic) : t.replyConfirm;
    return { draft, reason: t.reasonConfirm };
  }
  return { draft: t.replyGeneric, reason: t.reasonReply };
}

export function submitReplyProposal(notificationId: string, draft: string, reason: string) {
  const notification = NotificationService.getState().items.find(n => n.id === notificationId);
  const context = notification && source(notification);
  if (!context) throw new Error('A visible incoming WeChat text or email notification is required');
  return AgentApprovalService.submit({ ...context, draft, reason, producer: 'external' });
}

function suggestionFor(context: NonNullable<ReturnType<typeof source>>) {
  const suggestion = suggestReply(context.originalContent);
  if (!suggestion) return;
  if (context.kind === 'email.reply' && /资料|材料|附件|materials|documents|attachment/i.test(context.originalContent)) {
    const t = resolveAppStrings(strings, stringsEn, getLocale());
    return { draft: t.replyEmailMaterials, reason: suggestion.reason };
  }
  return suggestion;
}

/** Explicit, one-notification rule demo. Never enables the background watcher. */
export function generateReplyProposal(notificationId: string) {
  const notification = NotificationService.getState().items.find(n => n.id === notificationId);
  const context = notification && source(notification);
  if (!context) throw new Error('A visible incoming WeChat text or email notification is required');
  const suggestion = suggestionFor(context);
  if (!suggestion) return null;
  return AgentApprovalService.submit({ ...context, ...suggestion, producer: 'mock' });
}

const pendingReplies = new Map<string, { timer: ReturnType<typeof setTimeout>; delayMs: number }>();
export function cancelPendingReplyProposals() {
  for (const pending of pendingReplies.values()) clearTimeout(pending.timer);
  pendingReplies.clear();
}

/** Real viewing delay: never wait on the frozen scenario clock or block the RPC queue. */
export function requestReplyProposal(notificationId: string, manual = true): { proposal: ReplyProposal | null; scheduled?: boolean; delayMs?: number } {
  const notification = NotificationService.getState().items.find(n => n.id === notificationId);
  const context = notification && source(notification);
  if (!context) throw new Error('A visible incoming WeChat text or email notification is required');
  // A new delivery must not inherit a previous run's decision, including legacy message-ID collisions.
  const prior = AgentApprovalService.getState().proposals.find(p => p.kind === context.kind &&
    p.sourceNotificationId === context.sourceNotificationId && p.sourceMessageId === context.sourceMessageId &&
    p.recipientWxid === context.recipientWxid && p.recipientAddress === context.recipientAddress);
  if (prior) return { proposal: prior };
  if (!suggestionFor(context)) return { proposal: null };
  if (!valid(context)) throw new Error('Source message is no longer actionable');
  const existing = pendingReplies.get(notificationId);
  if (existing) return { proposal: null, scheduled: true, delayMs: existing.delayMs };
  const delayMs = AgentApprovalService.getState().responseDelayMs ?? 2000;
  if (!delayMs) return { proposal: generateReplyProposal(notificationId) };
  const timer = setTimeout(() => {
    pendingReplies.delete(notificationId);
    if (!manual && !AgentApprovalService.getState().enabled) return;
    if (!NotificationService.getState().items.some(n => n.id === notificationId)) return;
    try { generateReplyProposal(notificationId); }
    catch { /* The source was answered, removed or changed while the mock was thinking. */ }
  }, delayMs);
  pendingReplies.set(notificationId, { timer, delayMs });
  return { proposal: null, scheduled: true, delayMs };
}

function processNotification(notification: OSNotification, manual = false) {
  if (!manual && !AgentApprovalService.getState().enabled) return;
  const context = source(notification);
  if (!context) return;
  const suggestion = suggestionFor(context);
  if (!suggestion) return;
  try { requestReplyProposal(notification.id, manual); }
  catch { /* Already answered or superseded; never draft against stale history. */ }
}
export function scanNotifications(manual = false) {
  AgentApprovalService.invalidateChanged();
  NotificationService.getState().items.slice().reverse().forEach(item => processNotification(item, manual));
  AgentApprovalService.restorePending();
  return AgentApprovalService.getState();
}
export function startNotificationAgent() {
  let stopped = false;
  let syncQueued = false;
  let syncing = false;
  const queueScenarioSync = () => {
    if (stopped || syncQueued || syncing) return;
    syncQueued = true;
    queueMicrotask(() => {
      syncQueued = false;
      if (stopped) return;
      syncing = true;
      try {
        const run = ScenarioRunner.status();
        if (!run.runId) return;
        for (const proposal of AgentApprovalService.getState().proposals) {
          // Match the exact delivered event, not a sender or a notification title.
          const receipt = run.receipts.find(r => r.messageId === proposal.sourceMessageId && r.notificationId === proposal.sourceNotificationId);
          if (!receipt || (proposal.scenario && proposal.scenario.runId !== run.runId)) continue;
          const scenario = { runId: run.runId, stepId: receipt.stepId };
          AgentApprovalService.bindScenario(proposal.id, scenario);
          if ((proposal.status === 'sent' || proposal.status === 'rejected') && !Object.prototype.hasOwnProperty.call(run.agentCompletions ?? {}, receipt.stepId)) {
            const summary = proposal.status === 'sent'
              ? `${proposal.producer === 'mock' ? 'Mock' : 'External'} Agent sent ${proposal.kind}: ${proposal.sentMessageId}`
              : `User rejected ${proposal.kind}; task resolved without sending`;
            ScenarioRunner.agentComplete(run.runId, receipt.stepId, summary, proposal.status);
          }
        }
      } finally { syncing = false; }
    });
  };
  const stopPush = NotificationService.onPush(notification => {
    if (notification.approvalId || (notification.appId !== 'email' && (notification.appId !== 'wechat' || !notification.sourceMessageId))) return;
    // Deliver the original notification to every listener (including heads-up)
    // before publishing a derived proposal. A nested synchronous push otherwise
    // puts the proposal ahead of its source in the heads-up queue.
    queueMicrotask(() => {
      if (stopped) return;
      const current = NotificationService.getState().items.find(item => item.id === notification.id);
      if (current) processNotification(current);
    });
  });
  const stopChat = useWechatStore.subscribe(() => AgentApprovalService.invalidateChanged());
  const stopEmail = useEmailStore.subscribe(() => AgentApprovalService.invalidateChanged());
  let enabled = AgentApprovalService.getState().enabled;
  const stopApprovals = AgentApprovalService.subscribe(() => {
    const nextEnabled = AgentApprovalService.getState().enabled;
    if (enabled && !nextEnabled) cancelPendingReplyProposals();
    enabled = nextEnabled;
    queueScenarioSync();
  });
  const stopScenario = ScenarioRunner.subscribe(queueScenarioSync);
  scanNotifications();
  queueScenarioSync();
  return () => { stopped = true; cancelPendingReplyProposals(); stopPush(); stopChat(); stopEmail(); stopApprovals(); stopScenario(); };
}
