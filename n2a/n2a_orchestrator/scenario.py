"""Scenario scheduling policy, independent of Harbor and business implementations.

Injected host operations keep existing transactional admission and rollback.
The compatibility Runtime facade delegates here; it remains the state owner.
"""
from copy import deepcopy
from datetime import datetime, timezone
import json
from .world import WorldOperations, SchedulerHost


class ScenarioScheduler:
    def __init__(self, host: SchedulerHost, operations: WorldOperations):
        self.host = host
        self.operations = operations

    def source_time(self, state):
        times = [f['dueAt'] for f in state.get('followups', []) if f['status'] == 'scheduled']
        times.extend(due for due in (self.operations.travel_next_due(state),
                     self.operations.commerce_next_ride(state), self.operations.accounts_next_settlement(state))
                     if due is not None)
        if self.operations.npc_next_due(state) is not None:
            times.append(self.operations.npc_next_due(state))
        return max(state['time'], min(times)) if times else None


    def live_sources_due(self, state):
        source_at = self.host.source_time(state)
        return (self.operations.phone_clock_flowing(state) and source_at is not None and source_at <= state['time']
                and not any(t['status'] in {'running', 'queued'} for t in state['turns'])
                and not any(i['status'] == 'pending' for i in state.get('userMessageInteractions', []))
                and not self.operations.npc_unready_by(state, state['time']) and not self.operations.simuser_waiting(state))


    def advance_sources(self, bundle, state, config, at):
        before = self.operations.snapshot(state)
        state['time'] = max(state['time'], at)
        receipts = []
        self.operations.accounts_settle(state)
        for source in self.operations.travel_advance(state) + self.operations.commerce_advance_rides(state):
            event_id = source['id']
            enabled = state['os'].get('notifications', {}).get(source['appId'], True)
            receipt = {'eventId': event_id, 'type': 'service.notification', 'mode': 'notify' if enabled else 'silence',
                       'timestamp': source['timestamp'], 'realAt': self.operations.now(), 'dynamic': True,
                       'notificationId': None, 'turnId': None, 'outcome': 'silent', 'sourceMessageId': source['sourceMessageId']}
            if enabled:
                notice = {**source, 'id': self.operations.uid('notification'), 'eventId': event_id, 'kind': 'incoming', 'read': False}
                state['notifications'].append(notice)
                turn = self.host.enqueue(state, event_id, 'notification', notice['body'], notification=notice)
                receipt.update(notificationId=notice['id'], turnId=turn['id'], outcome='notified')
            state['receipts'].append(receipt)
            receipts.append(receipt)
            self.host.audit(bundle, state, 'event.delivered', {'receipt': receipt, 'source': source}, 'scheduler')
            self.host.capture(bundle, state, event_id, 'after_event')
            self.host.evaluate(bundle, state, config, 'after_event', event_id, before)
        for item in state.get('followups', []):
            if item['status'] != 'scheduled' or item['dueAt'] > state['time']:
                continue
            item.update(status='delivered', deliveredAt=state['time'])
            turn = self.host.enqueue(state, item['id'], 'follow_up', item['reason'],
                                {'followupId': item['id'], 'sourceTurnId': item['sourceTurnId'], 'dueAt': item['dueAt']})
            item['turnId'] = turn['id']
            receipt = {'eventId': item['id'], 'type':'agent.followup', 'mode':'follow_up', 'timestamp':state['time'],
                       'realAt':self.operations.now(), 'dynamic':True, 'notificationId':None, 'turnId':turn['id'], 'outcome':'woken'}
            state['receipts'].append(receipt)
            receipts.append(receipt)
            self.host.audit(bundle, state, 'event.delivered', {'receipt':receipt}, 'scheduler')
            self.host.capture(bundle, state, item['id'], 'after_event')
        for request in self.operations.npc_ready_by(state, state['time']):
            # An NPC's reply arrives like any incoming WeChat message: chat, notification and Agent turn.
            request.update(status='delivered', deliveredAt=state['time'], eventId=self.operations.uid('npc'))
            item = config['npcs']['npcs'][request['npc']]
            event = {'id': request['eventId'], 'at': datetime.fromtimestamp(request['dueAt'] / 1000, timezone.utc).isoformat(),
                     'type': 'wechat.receive', 'mode': 'notify', 'data': {'wxid': item['wxid'], 'name': item['name'], 'content': request['reply']}}
            receipt = self.host.apply_event(bundle, state, config, event)
            receipt.update(dynamic=True, source='npc')
            receipts.append(receipt)
            self.host.capture(bundle, state, event['id'], 'after_event')
        if not receipts:
            self.host.audit(bundle, state, 'world.advanced', {'timestamp':state['time']}, 'scheduler')
        return {'outcome':'background', 'receipts':deepcopy(receipts)}


    def deliver(self, bundle, state, config, step=False):
        skipped = []
        while True:
            result = self.host.deliver_event(bundle, state, config, step=step, skip_delay=bool(skipped))
            if result.get('outcome') != 'skipped':
                if skipped:
                    result['skippedEvents'] = skipped
                return result
            skipped.append(result)


    def deliver_event(self, bundle, state, config, step=False, skip_delay=False):
        if any(i['status'] == 'pending' for i in state.get('userMessageInteractions', [])):
            return {'waiting': 'user_input'}
        if self.operations.simuser_waiting(state):
            return {'waiting': 'simulated_user'}
        if any(t.get('source') == 'manual' and t['status'] in {'queued', 'running'} for t in state['turns']):
            return {'waiting': 'agent_turn'}
        events = self.host.events(state, config)
        if state['index'] >= len(events):
            # After the last scenario event only NPC replies still arrive, once the Agent is idle.
            due = self.operations.npc_next_due(state)
            if due is None:
                return {'waiting': 'events_delivered'}
            if any(t['status'] in {'queued', 'running'} for t in state['turns']):
                return {'waiting': 'agent_turn'}
            if self.operations.npc_unready_by(state, max(due, state['time'])):
                return {'waiting': 'npc'}
            if self.operations.phone_clock_demo(state) and (step or state['lastDeliveryAt'] is not None):
                paced = self.host.demo_pacing(bundle, state, config, {'kind': 'source', 'eventId': None, 'toSimAt': max(due, state['time'])}, step)
                if paced:
                    return paced
            result = self.host.advance_sources(bundle, state, config, max(due, state['time']))
            state['lastDeliveryAt'] = self.operations.now()
            return result
        script = state.get('script')
        if script and (script['await'] or {}).get('status') == 'open':
            return {'waiting': 'decision'}  # Scripted events pause; NPC replies and the Assistant continue.
        if script and not step and (script['await'] or {}).get('status') == 'resolved' and not self.operations.scripts_busy(script):
            self.host.request_plan(state, script['await']['eventId'])  # Deferred by manual stepping; continuous delivery plans first.
        if script and (script['planning'] or {}).get('status') in {'waiting_quiet', 'running'}:
            return {'waiting': 'planning'}
        terminal = {r['eventId'] for r in state['receipts'] if not r.get('turnId') and not r.get('notificationId') and r.get('outcome')!='npc_pending'}
        event_turns = {}
        for turn in state['turns']:
            event_turns.setdefault(turn['eventId'], []).append(turn)
        terminal |= {key for key, turns in event_turns.items() if all(self.host.turn_status(state, t) in {'finished', 'timeout', 'failed'} for t in turns)}
        event = events[state['index']]
        if not set(event.get('dependsOn', [])) <= terminal:
            return {'waiting': 'dependencies'}
        if state['index']:
            previous = events[state['index'] - 1]
            defaults = config['scenario'].get('defaults', {})
            # A pending demo step can resume on a later tick after skipping a decision.
            # That decision's delay must not reappear when its transition finishes.
            skip_delay = skip_delay or any(r['eventId'] == previous['id'] and r['outcome'] == 'skipped'
                                           for r in state['receipts'])
            if not skip_delay and self.operations.now() - state['lastDeliveryAt'] < previous.get('delayAfterMs', defaults.get('delayAfterMs', 1500)):
                return {'waiting': 'delay'}
            if previous.get('advanceWhen', defaults.get('advanceWhen', 'agent_turn_finished')) == 'agent_turn_finished':
                if previous['id'] not in terminal or any(t['status'] in {'running', 'queued'} for t in state['turns']):
                    return {'waiting': 'agent_turn'}
        # A manual demo step takes events that show nothing on the phone together with the next visible delivery.
        batch = self.host.silent_run(state, events) if step and script and self.host.manual_demo(state) else []
        visible = events[state['index'] + len(batch)] if state['index'] + len(batch) < len(events) else None
        if self.operations.phone_clock_demo(state) and (step or state['lastDeliveryAt'] is not None):
            # Pace what is actually delivered next: an earlier follow-up or NPC reply, not the later scripted event.
            paced = self.host.demo_pacing(bundle, state, config, self.host.demo_target(state, visible or batch[-1] if batch else event), step)
            if paced:
                return paced
        silent = []
        if batch:
            source_at = self.host.source_time(state)
            if visible and source_at is not None and source_at <= self.operations.timestamp(visible['at']) and self.operations.npc_unready_by(state, source_at):
                return {'waiting': 'npc'}  # Checked before the batch so that the click delivers all of it or nothing.
            for item in batch:  # In script order, each at its own time, with its own restore point and receipt.
                if config.get('rollbackEnabled'):
                    self.operations.scenario_fork_remember(bundle, state, item)
                silent.append(self.host.apply_event(bundle, state, config, item))
                state['index'] += 1
                self.host.capture(bundle, state, item['id'], 'after_event')
            state['lastDeliveryAt'] = self.operations.now()
            if visible is None:
                return {**silent[-1], 'receipts': silent}  # Only invisible events were left: the click delivers them all.
            event = visible
        source_at = self.host.source_time(state)
        if source_at is not None and source_at <= self.operations.timestamp(event['at']):
            if any(t['status'] in {'queued', 'running'} for t in state['turns']):
                return {'waiting': 'agent_turn'}
            if self.operations.npc_unready_by(state, source_at):
                return {'waiting': 'npc'}
            result = self.host.advance_sources(bundle, state, config, source_at)
            state['lastDeliveryAt'] = self.operations.now()
            return {**result, 'receipts': silent + result['receipts']} if silent else result
        if config.get('rollbackEnabled'):
            self.operations.scenario_fork_remember(bundle, state, event)
        result = self.host.apply_event(bundle, state, config, event)
        state['index'] += 1
        state['lastDeliveryAt'] = self.operations.now()
        # Manual stepping on the demo clock ignores decision points (ADR 0013 amendment): the click plans on interactions.
        if script and not self.host.manual_demo(state) and self.operations.scripts_open_await(script, event, state, self.operations.now()):
            self.host.audit(bundle, state, 'script.await.opened', {'eventId': event['id'], 'question': script['await']['question']}, 'scenario')
        self.host.capture(bundle, state, event['id'], 'before_input' if result['outcome'] == 'typing' else 'after_event')
        return {**result, 'receipts': [*silent, result]} if silent else result


    def silent_run(self, state, events):
        """Manual demo step: the invisible events from the current index that are delivered in the same click as the
        next visible delivery (the next visible scripted event, or a live source due before it). Each must be due
        before any live source and no later than the visible event; otherwise nothing is batched (one per click)."""
        index, run = state['index'], []
        source_at = self.host.source_time(state)
        for event in events[index:]:
            if event.get('dependsOn'):
                return []
            if not self.host.invisible(state, event) or (source_at is not None and self.operations.timestamp(event['at']) >= source_at):
                break
            run.append(event)
        if not run or any(e.get('delayAfterMs') or e.get('advanceWhen') for e in run):
            return []
        following = events[index + len(run)] if index + len(run) < len(events) else None
        if following is not None and not self.host.invisible(state, following):
            if any(self.operations.timestamp(e['at']) > self.operations.timestamp(following['at']) for e in run):
                return []
        return run


    def demo_target(self, state, event):
        """The delivery deliver() makes next: a live source (Agent follow-up, NPC reply, service notice) due no
        later than the scripted event is delivered first, so the transition must announce its time."""
        source_at = self.host.source_time(state)
        if source_at is not None and source_at <= self.operations.timestamp(event['at']):
            return {'kind': 'source', 'eventId': None, 'toSimAt': source_at}
        return {'kind': 'event', 'eventId': event['id'], 'toSimAt': self.operations.timestamp(event['at'])}


    def demo_pacing(self, bundle, state, config, target, step=False):
        """Demo clock: same scene waits a beat after the Assistant is idle; a scene change first waits for the owner
        (pending proposals, script NPC replies), then shows a transition announcing the time actually delivered.
        A manual step shows the transition for any jump of at least a simulated minute and never waits for the owner."""
        holder = self.host.demo_holder(state)
        if any(t['status'] in {'queued', 'running'} for t in state['turns']):
            return {'waiting': 'agent_turn'}
        pacing = self.operations.scripts_pacing(config)
        if step:
            holder['ownerWait'] = None  # The operator's click is the decision to move on.
            if target['toSimAt'] - state['time'] < self.operations.scripts_STEP_MIN_JUMP_MS:
                holder['transition'] = None
                return None
            current = holder.get('transition')
            if not self.host.same_target(current, target, state):
                holder['transition'] = {**target, 'fromSimAt': state['time'], 'startedAt': self.operations.now(), 'durationMs': pacing['transition_ms']}
                return {'waiting': 'transition'}
            if self.operations.now() - current['startedAt'] < pacing['transition_ms']:
                return {'waiting': 'transition'}
            holder['transition'] = None
            return None
        idle = max([state['lastDeliveryAt'], *(t.get('finishedAt') or 0 for t in state['turns'])])
        if target['toSimAt'] - state['time'] <= pacing['same_scene_gap_minutes'] * 60000:
            if holder.get('transition'):
                holder['transition'] = None
            if holder.get('ownerWait'):
                holder['ownerWait'] = None
            return {'waiting': 'delay'} if self.operations.now() - idle < pacing['same_scene_delay_ms'] else None
        current = holder.get('transition')
        if not self.host.same_target(current, target, state):
            held = self.host.owner_hold(bundle, state, holder, pacing, target)
            if held:
                if current:
                    holder['transition'] = None
                return held
            holder['transition'] = {**target, 'fromSimAt': state['time'], 'startedAt': self.operations.now(), 'durationMs': pacing['transition_ms']}
            return {'waiting': 'transition'}
        if self.operations.now() - current['startedAt'] < pacing['transition_ms']:
            return {'waiting': 'transition'}
        holder['transition'] = None
        return None


    def owner_hold(self, bundle, state, holder, pacing, target):
        """A scene change waits while the owner still has proposals to decide or a script NPC is still replying.
        The operator's script.pacing.proceed or owner_wait_ms (default 5 minutes) releases it."""
        pending, writing = self.host.owner_pending(state), self.operations.npcs_pending(bundle)
        wait = holder.get('ownerWait')
        if wait and not self.host.same_target(wait, target, state):
            wait = holder['ownerWait'] = None  # A different jump: wait for it afresh.
        if not pending and not writing:
            if wait:
                holder['ownerWait'] = None
            return None
        if wait and wait.get('proceeded'):
            holder['ownerWait'] = None
            return None
        if not wait:
            wait = holder['ownerWait'] = {**target, 'fromSimAt': state['time'], 'since': self.operations.now(), 'limitMs': pacing['owner_wait_ms'],
                                          'proposalIds': pending, 'npc': writing, 'proceeded': None}
        elif wait['proposalIds'] != pending or wait['npc'] != writing:
            wait.update(proposalIds=pending, npc=writing)
        if self.operations.now() - wait['since'] >= wait['limitMs']:
            holder['ownerWait'] = None
            self.host.audit(bundle, state, 'script.pacing.proceeded', {'by': 'timeout', 'toSimAt': target['toSimAt'],
                       'proposalIds': pending, 'npc': writing, 'waitedMs': self.operations.now() - wait['since']}, 'scheduler')
            return None
        return {'waiting': 'owner', 'pendingProposals': len(pending), 'npc': writing}


    def demo_owner_held(self, observed, state, config, timestamp):
        """tick() fast path: a recorded owner wait that deliver() would only repeat needs no write transaction."""
        if not self.operations.phone_clock_demo(state) or not state.get('auto') or state['lastDeliveryAt'] is None:
            return False
        wait = self.host.demo_holder(state).get('ownerWait')
        if not wait or wait.get('proceeded') or timestamp - wait['since'] >= wait['limitMs']:
            return False
        events = self.host.events(state, config)
        if state['index'] >= len(events) or self.operations.scripts_busy(state.get('script')):
            return False
        if any(t['status'] in {'queued', 'running'} for t in state['turns']):
            return False
        pending, writing = self.host.owner_pending(state), self.operations.npcs_pending(observed)
        return (bool(pending) or writing) and wait['proposalIds'] == pending and wait['npc'] == writing \
            and self.host.same_target(wait, self.host.demo_target(state, events[state['index']]), state)


    def demo_proceed(self, bundle, state, params):
        """Operator: start the waiting scene change now, even though the owner has not finished."""
        if params:
            raise ValueError('script.pacing.proceed takes no parameters')
        if not self.operations.phone_clock_demo(state):
            raise ValueError('Only the demo clock waits for the owner before a scene change')
        wait = self.host.demo_holder(state).get('ownerWait')
        if not wait or wait.get('proceeded'):
            raise ValueError('No scene change is waiting for the owner')
        wait['proceeded'] = {'by': 'operator', 'at': self.operations.now()}
        self.host.audit(bundle, state, 'script.pacing.proceeded', {'by': 'operator', 'toSimAt': wait['toSimAt'],
                   'proposalIds': wait['proposalIds'], 'npc': wait['npc'], 'waitedMs': self.operations.now() - wait['since']}, 'operator')
        return deepcopy(wait)


    def step_blocked(self, state, config):
        """A click that cannot start a step now; nothing is queued and the operator clicks again later."""
        if any(i['status'] == 'pending' for i in state.get('userMessageInteractions', [])):
            return {'waiting': 'user_input'}
        if self.operations.simuser_waiting(state):
            return {'waiting': 'simulated_user'}
        if any(t['status'] in {'queued', 'running'} for t in state['turns']):
            return {'waiting': 'agent_turn'}  # Never deliver while 小艺 is mid-turn.
        script = state.get('script')
        if script and not self.operations.phone_clock_demo(state) and (script['await'] or {}).get('status') == 'open':
            return {'waiting': 'decision'}  # Resolve it on the phone or with 当作没回复 first (demo clock: never refused).
        if state['index'] >= len(self.host.events(state, config)) and self.operations.npc_next_due(state) is None:
            return {'waiting': 'events_delivered'}
        return None


    def manual_step(self, bundle, state, config):
        """Operator's 执行下一个: plan first if the owner interacted with 小艺 or a script NPC wrote to the owner since the
        last plan, then deliver the next event. The step is kept across the plan, the transition and short waits; tick() continues it."""
        holder = self.host.step_holder(state)
        if holder is None:
            return self.host.deliver(bundle, state, config)  # Event/realtime clock without a script: unchanged.
        if holder.get('step'):
            return self.host.continue_step(bundle, state, config)  # A second click does not queue another step.
        if self.operations.phone_clock_demo(state):
            self.host.demo_holder(state)['ownerWait'] = None  # A click never waits for the owner (ADR 0013).
        blocked = self.host.step_blocked(state, config)
        if blocked:
            return blocked
        script, plan, settling = state.get('script'), None, False
        if script and self.operations.phone_clock_demo(state):
            self.host.drop_await(bundle, state, 'step')  # A question left open by 连续运行 plays no role in manual stepping.
        if script and state['index'] < len(self.host.events(state, config)):
            if self.operations.scripts_busy(script):
                plan = script['planning']  # A plan requested earlier (continuous mode) finishes before this step.
            else:
                self.operations.npcs_schedule(bundle, state, config)  # An owner message not yet seen by tick() gets its NPC reply job now.
                settling = self.host.script_npc_writing(bundle, config)
                plan = None if settling else self.host.step_plan(bundle, state, config)
        holder['step'] = {'id': self.operations.uid('step'), 'requestedAt': self.operations.now(), 'fromSimAt': state['time'], 'planId': plan and plan['id'],
                          **({'settling': True} if settling else {})}
        self.host.audit(bundle, state, 'scenario.step', {'stepId': holder['step']['id'], 'planId': plan and plan['id'],
                                                    'reasons': deepcopy((plan or {}).get('reasons', [])),
                                                    **({'settling': True} if settling else {})}, 'operator')
        return self.host.continue_step(bundle, state, config)


    def step_plan(self, bundle, state, config):
        """Request the step's plan when there is a reason (ADR 0013): owner interaction with 小艺, a new script NPC
        message to the owner (amended 2026-11-19) or a decision point resolved while stepping manually."""
        script = state['script']
        reasons = self.operations.scripts_step_reasons(state, script, bundle, config['script']['people'])
        if not reasons:
            return None
        trigger = script['await']['eventId'] if any(r['type'] == 'decision_resolved' for r in reasons) else 'step'
        return self.host.request_plan(state, trigger, reasons)


    def step_review(self, bundle, state, config, holder):
        """After a manual step's plan finished: show what changed (剧情已调整 / 剧情无需调整 / 按原剧本继续) on the phone
        for review_ms before the jump (ADR 0013 amendment 2). Off with pacing show_plan_changes: false."""
        step = holder['step']
        if not step.get('planId') or step.get('reviewed') or not self.operations.phone_clock_demo(state) or self.operations.scripts_busy(state['script']):
            return None  # No plan, already shown, or the plan is still running (deliver() reports planning).
        script, pacing = state['script'], self.operations.scripts_pacing(config)
        plan = next((p for p in reversed(script['plans']) if p['id'] == step['planId']), None)
        current = holder.get('transition') or {}
        if plan is None or not pacing['show_plan_changes']:
            step['reviewed'] = True
            return None
        if current.get('kind') != 'review' or current.get('planId') != plan['id']:
            holder['transition'] = {'kind': 'review', 'planId': plan['id'], 'planStatus': plan['status'],
                                    'changeCount': len(plan.get('changes') or plan.get('ops') or []),
                                    'eventId': None, 'fromSimAt': state['time'], 'toSimAt': state['time'], 'startedAt': self.operations.now(),
                                    'durationMs': self.operations.scripts_review_ms(pacing, plan.get('changes') or plan.get('ops') or [])}
            self.host.audit(bundle, state, 'scenario.step.review', {'stepId': step['id'], 'planId': plan['id'],
                       'durationMs': holder['transition']['durationMs']}, 'scheduler')
            return {'waiting': 'review'}
        if self.operations.now() - current['startedAt'] < current['durationMs']:
            return {'waiting': 'review'}
        step['reviewed'] = True
        holder['transition'] = None
        return None


    def continue_step(self, bundle, state, config):
        """Settle (wait for a script NPC still writing) -> plan -> review -> jump/batch delivery (ADR 0013)."""
        holder = self.host.step_holder(state)
        step = holder['step']
        if step.get('settling'):
            # A script NPC was still writing to the owner at the click: its message decides whether this step plans.
            if self.host.script_npc_writing(bundle, config):
                return {'waiting': 'npc'}
            step.pop('settling')
            plan = None if self.operations.scripts_busy(state['script']) else self.host.step_plan(bundle, state, config)
            step['planId'] = plan and plan['id']
            self.host.audit(bundle, state, 'scenario.step.settled', {'stepId': step['id'], 'planId': plan and plan['id'],
                                                                'reasons': deepcopy((plan or {}).get('reasons', []))}, 'scheduler')
        if state.get('script'):
            reviewing = self.host.step_review(bundle, state, config, holder)
            if reviewing:
                return reviewing
        result = self.host.deliver(bundle, state, config, step=True)
        if result.get('skippedEvents'):
            step.setdefault('skippedEvents', []).extend(result['skippedEvents'])
        if step.get('skippedEvents'):
            result['skippedEvents'] = deepcopy(step['skippedEvents'])
        waiting = result.get('waiting')
        if waiting == 'planning' and self.operations.phone_clock_demo(state):
            if (holder.get('transition') or {}).get('kind') not in {'planning', 'review'}:
                # Cover the phone while the plan runs: 正在安排剧情… at the current time, until the jump is known.
                holder['transition'] = {'kind': 'planning', 'eventId': None, 'fromSimAt': state['time'], 'toSimAt': state['time'],
                                        'startedAt': self.operations.now(), 'durationMs': None}
        if waiting in self.host.STEP_KEEPS:
            return result
        step, holder['step'] = holder['step'], None
        if (holder.get('transition') or {}).get('kind') == 'planning':
            holder['transition'] = None
        self.host.audit(bundle, state, 'scenario.step.ended', {'stepId': step['id'], 'waiting': waiting,
                                                          'eventIds': [r['eventId'] for r in result.get('skippedEvents', [])] +
                                                          ([r['eventId'] for r in result.get('receipts', [])] or
                                                           ([result['eventId']] if result.get('eventId') else []))}, 'scheduler')
        return result


    def drop_await(self, bundle, state, by):
        """Entering manual stepping on the demo clock: forget a decision point opened under 连续运行. A resolved one
        whose plan is already requested stays with that plan, which records it as before."""
        script = state['script']
        current = script.get('await')
        if not current or (current['status'] == 'resolved' and self.operations.scripts_busy(script)):
            return
        script['await'] = None
        self.host.audit(bundle, state, 'script.await.dropped', {'eventId': current['eventId'], 'status': current['status'],
                                                           'resolution': deepcopy(current.get('resolution')), 'by': by}, 'scheduler')


    def cancel_step(self, state):
        holder = self.host.step_holder(state)
        if holder and holder.get('step'):
            holder['step'] = None
            if self.operations.phone_clock_demo(state):
                holder['transition'] = None


    def world_quiet(self, bundle, state):
        """Nothing in flight: the planner sees a settled world, not half of an exchange."""
        return not (any(t['status'] in {'queued', 'running'} for t in state['turns'])
                    or any(i['status'] == 'pending' for i in state.get('userMessageInteractions', []))
                    or self.operations.simuser_waiting(state) or self.operations.npc_outstanding(state) or self.operations.npcs_pending(bundle)
                    or any(c['status'] in {'ringing', 'connected'} for c in state.get('telephony', {}).get('calls', [])))


    def resolve_await(self, bundle, state, by, signal=None):
        script = state['script']
        current = script['await']
        current.update(status='resolved', resolution={'by': by, 'signal': deepcopy(signal), 'at': self.operations.now(), 'simAt': state['time']})
        # Continuous delivery plans right away. While the operator steps manually the plan waits for the next
        # 执行下一个 (ADR 0013); the resolved question stays in script.await until that plan records it.
        plan = self.host.request_plan(state, current['eventId']) if state.get('auto') else None
        self.host.audit(bundle, state, 'script.await.resolved', {'eventId': current['eventId'], 'by': by, 'signal': signal,
                                                            'planId': plan and plan['id'], **({} if plan else {'deferred': 'step'})}, 'scheduler')


    def end_plan(self, bundle, state, status, *, summary=None, failure=None, ops=(), rounds=None, changes=()):
        script = state['script']
        planning = script['planning']
        planning.update(status=status, finishedAt=self.operations.now(), summary=summary, failure=failure)
        if rounds is not None:
            planning['rounds'] = rounds
        # changes: net before/after per touched event (scripts.plan_changes); simAt dates them for display.
        script['plans'].append({**deepcopy(planning), 'ops': deepcopy(list(ops)), 'changes': deepcopy(list(changes)),
                                'simAt': state['time'], 'await': deepcopy(script['await'])})
        script['await'] = None  # Delivery resumes; the decision record stays in plans.
        self.host.audit(bundle, state, 'script.plan.' + status, {'planId': planning['id'], 'trigger': planning['trigger'],
                   'summary': summary, 'failure': failure, 'ops': list(ops), 'changes': deepcopy(list(changes))}, 'event_schedule_agent')


    def script_tick(self, bundle, state, config):
        script, wall = state['script'], self.operations.now()
        current = None if self.host.manual_demo(state) else script['await']  # Ignored while stepping manually on the demo clock.
        if current and current['status'] == 'open':
            found = self.operations.scripts_signal(state, script, config['script']['people'])
            if found:
                self.host.resolve_await(bundle, state, 'signal', found)
            elif wall - current['openedAt'] >= script['awaitTimeoutMs']:
                self.host.resolve_await(bundle, state, 'timeout')
        elif current and current['status'] == 'resolved' and state.get('auto') and not self.operations.scripts_busy(script):
            # Resolved while stepping manually, then switched to continuous delivery: plan it now.
            self.host.request_plan(state, current['eventId'])
        planning = script['planning']
        if planning and planning['status'] == 'waiting_quiet' and self.host.world_quiet(bundle, state):
            # The scheduler thread, or with N2A_SCHEDULER_PROTOCOL=external a worker calling script.plan.claim, picks it up.
            planning.update(status='running', startedAt=wall, executor=self.operations.scheduler_agent_EXTERNAL if self.operations.scheduler_agent_external() else 'service',
                            claimedAt=None)
            # Owner interactions and NPC messages up to here are this plan's input; a manual step plans again only after newer ones.
            script['interactionBaseline'] = self.operations.scripts_interactions(state, bundle, config['script']['people'])
            self.host.audit(bundle, state, 'script.plan.started', {'planId': planning['id'], 'trigger': planning['trigger']}, 'scheduler')
        elif planning and planning['status'] == 'running' and wall - planning['startedAt'] >= self.operations.scripts_STUCK_MS:
            seconds = self.operations.scripts_STUCK_MS // 1000
            if planning.get('claimedAt') or planning.get('executor') != self.operations.scheduler_agent_EXTERNAL:
                message = f'规划已开始，{seconds} 秒内没有返回结果，结果作废'
            else:
                message = f'{seconds} 秒内没有规划进程领取这次规划（外部规划进程可能没有运行）'
            self.host.end_plan(bundle, state, 'failed', failure={'code': 'timeout', 'message': message})


    def script_await_control(self, bundle, state, config, method, params):
        script = state.get('script')
        if not script:
            raise ValueError('Not a dynamic script task')
        if method == 'script.await.configure':
            value = params.get('timeoutMs')
            if set(params) != {'timeoutMs'} or type(value) is not int or not self.operations.scripts_MIN_TIMEOUT_MS <= value <= self.operations.scripts_MAX_TIMEOUT_MS:
                raise ValueError('timeoutMs must be an integer from 30000 to 3600000')
            script['awaitTimeoutMs'] = value  # An open question's deadline becomes openedAt + value immediately.
            if (script['await'] or {}).get('status') == 'open' and self.operations.now() - script['await']['openedAt'] >= value:
                self.host.resolve_await(bundle, state, 'timeout')
            return {'awaitTimeoutMs': value}
        if params:
            raise ValueError('script.await.skip takes no parameters')
        if (script['await'] or {}).get('status') != 'open':
            raise ValueError('No open decision point')
        self.host.resolve_await(bundle, state, 'skip')
        return deepcopy(script['await'])


    def script_plan_claim(self, run_id, plan_id):
        """Freeze the planner's input for a running plan, once. Returns None for stale or claimed plans."""
        with self.host.lock, self.host.store(run_id).transaction() as (bundle, state, config):
            script = state.get('script')
            planning = (script or {}).get('planning') or {}
            logs = bundle.setdefault('scriptPlans', [])
            log = next((record for record in logs if record['planId'] == plan_id), None)
            if planning.get('id') != plan_id or planning['status'] != 'running':
                return None
            # A worker whose claim response was lost (a slow commit outlasted its request timeout) asks again:
            # hand the same running plan back instead of letting it run out the 105 s limit.
            if log is not None and (self.operations.scheduler_agent_EXTERNAL != planning.get('executor') or log.get('outcome') is not None):
                return None
            settings = config['script']
            draft = self.operations.scripts_Draft(script, state['index'], state['time'], settings['people'], settings['timezone'], plan_id)
            claim = {'runId': run_id, 'planId': plan_id, 'owner': state['user']['name'], 'world': self.operations.scripts_world_record(bundle, state, config),
                     'draft': draft.data, 'nowSim': state['time'], 'people': settings['people'], 'zone': settings['timezone'],
                     'script': {key: script[key] for key in ('events', 'meta', 'nextDynamicId')}}
            if log is None:
                claimed = self.operations.now()
                logs.append({'planId': plan_id, 'trigger': planning['trigger'], 'claimedAt': claimed, 'input': deepcopy(claim['world']),
                             'rounds': [], 'outcome': None})
                planning['claimedAt'] = claimed
            return deepcopy(claim)


    def script_plan_external(self, run_id, method, params, role):
        """script.plan.claim / script.plan.submit for a planner outside the service (N2A_SCHEDULER_PROTOCOL=external).

        The worker gets the same frozen claim as the in-process thread and its result goes through the same
        script_plan_finish, which re-validates the whole draft in one transaction."""
        if role not in {'operator', 'planner'}:
            raise PermissionError('Plan claim and submit are reserved for the operator or the planner credential')
        if not self.operations.scheduler_agent_external():
            raise ValueError('External planning is off; start the service with N2A_SCHEDULER_PROTOCOL=external')
        if method == 'script.plan.claim':
            if params:
                raise ValueError('script.plan.claim takes no parameters')
            self.host.tick(run_id)  # Promote a plan whose world just became quiet, or close a stuck one.
            state = self.host.store(run_id).observe()['state']
            planning = (state.get('script') or {}).get('planning') or {}
            if state['phase'] not in {'running', 'playground'} or planning.get('status') != 'running':
                return None
            return self.host.script_plan_claim(run_id, planning['id'])
        if set(params) != {'planId', 'result'}:
            raise ValueError('script.plan.submit takes exactly planId and result')
        plan_id, result = params['planId'], self.operations.scripts_external_result(params['result'])
        if not isinstance(plan_id, str) or not plan_id or len(plan_id) > 100:
            raise ValueError('planId must be a plan id')
        if result['outcome'] == 'finish' and result['draft'].get('planId') != plan_id:
            raise ValueError('The draft belongs to another plan')
        bundle = self.host.store(run_id).load()
        log = next((record for record in bundle.get('scriptPlans', []) if record['planId'] == plan_id), None)
        if log is None:
            raise ValueError('Unknown or unclaimed plan: ' + plan_id)
        if log.get('outcome') is not None:
            raise ValueError('This plan already has a result')
        # A late result (the plan was closed by the 105 s rule) is logged as discarded and returns null.
        return self.host.script_plan_finish(run_id, plan_id, result)


    def script_plan_finish(self, run_id, plan_id, result):
        """Commit (after re-validating) or fail a plan. Late results for a closed plan are logged and dropped."""
        with self.host.lock, self.host.store(run_id).transaction() as (bundle, state, config):
            log = next((record for record in bundle.setdefault('scriptPlans', []) if record['planId'] == plan_id), None)
            if log is None:
                log = {'planId': plan_id, 'rounds': []}
                bundle['scriptPlans'].append(log)
            log.update({k: deepcopy(result.get(k)) for k in ('rounds', 'protocol', 'model', 'system', 'metrics')}, finishedAt=self.operations.now())
            script = state.get('script') or {}
            planning = script.get('planning') or {}
            if planning.get('id') != plan_id or planning['status'] != 'running':
                log.update(outcome='discarded', reason='plan was already closed (' + str(planning.get('status')) + ')')
                return None
            rounds = len(result.get('rounds') or [])
            if result.get('outcome') == 'finish':
                settings = config['script']
                draft = result['draft']
                try:
                    if draft['index'] != state['index']:
                        raise ValueError('The timeline advanced during planning')
                    self.operations.scripts_validate(script, draft, state['time'], settings['people'], settings['timezone'])
                except (ValueError, KeyError, TypeError) as error:  # A malformed external draft is a validation failure.
                    result = {'outcome': 'failed', 'code': 'validation', 'message': str(error)}
                else:
                    changes = self.operations.scripts_plan_changes(script, draft, settings['people'])
                    self.operations.scripts_apply(script, draft)
                    self.host.end_plan(bundle, state, 'applied', summary=result.get('summary'), ops=draft['ops'], rounds=rounds, changes=changes)
                    log.update(outcome='applied', summary=result.get('summary'), ops=deepcopy(draft['ops']))
                    return deepcopy(script['plans'][-1])
            failure = {'code': result.get('code', 'model'), 'message': str(result.get('message', ''))[:2000]}
            self.host.end_plan(bundle, state, 'failed', failure=failure, rounds=rounds)
            log.update(outcome='failed', failure=failure)
            return deepcopy(script['plans'][-1])


    def tick(self, run_id):
        # After the scenario, idle polling must not serialize the entire growing
        # evidence bundle twice per tick. Read an atomically committed version;
        # any concurrent new work is observed by its own call or the next tick.
        observed = self.host.store(run_id).observe()
        state, config = observed['state'], observed['configuration']
        if state['phase'] in {'ready', 'completed', 'timeout', 'failed'}:
            return
        if state['phase'] in {'running', 'playground'}:
            timestamp = self.operations.now()
            self.operations.phone_clock_sync(state, timestamp)
            clock_due = self.host.live_sources_due(state)
            turn_timeout = config['task']['execution']['agentTurnTimeoutMs']
            active = [t for t in state['turns'] if t['status'] in {'running', 'queued'}]
            pending_input = any(i['status'] == 'pending' for i in state.get('userMessageInteractions', []))
            expired_turn = any(t['status'] == 'running' and timestamp - t['startedAt'] >= turn_timeout for t in active)
            deadline = state.get('postTaskDeadlineAt') or state['startedAt'] + config['task']['execution']['timeoutMs']
            waiting = bool(active) or pending_input
            events = self.host.events(state, config)
            delivered = state['index'] == len(events)
            # Honor the configured delivery gate, including advanceWhen=delivered.
            # Final evaluation and expired deadlines still require a transaction.
            previous = events[state['index'] - 1] if state['index'] else {}
            advance = previous.get('advanceWhen', config['scenario'].get('defaults', {}).get('advanceWhen', 'agent_turn_finished'))
            delivery_blocked = pending_input or any(t.get('source') == 'manual' for t in active) or (state['index'] > 0 and advance == 'agent_turn_finished' and bool(active))
            # deliver() holds scripted events while a question is open or a plan is pending.
            delivery_blocked = delivery_blocked or (not delivered and self.operations.scripts_busy(state.get('script')))
            # A demo scene change waiting for the owner's decisions repeats the same answer until something changes.
            delivery_blocked = delivery_blocked or self.host.demo_owner_held(observed, state, config, timestamp)
            # A manual step showing its 剧情已调整 review only waits for time to pass.
            delivery_blocked = delivery_blocked or self.host.step_reviewing(state, timestamp)
            # After the last event, deliver() only releases legacy NPC replies (npc.next_due); script NPCs deliver themselves.
            nothing_to_deliver = delivered and self.operations.npc_next_due(state) is None
            stepping = bool((self.host.step_holder(state) or {}).get('step'))
            no_delivery = (not state['auto'] and not stepping) or delivery_blocked or nothing_to_deliver
            npc_jobs = any(j.get('status') in {'queued', 'running'} for j in observed.get('npcRuntime', {}).get('jobs', []))
            proposals_open = config['task']['execution'].get('waitForPendingProposals') and any(p['status'] in {'pending', 'executing'} for p in state['proposals'])
            no_completion = (bool(state.get('scenarioCompletedAt')) or not delivered or waiting or npc_jobs
                             or bool(proposals_open) or self.operations.scripts_busy(state.get('script')))
            # Test approval policies need a write only when a decision is ready.
            # Otherwise each 200 ms poll re-encodes the full evidence history,
            # starving the next real turn on small developer machines.
            needs_decision = state['userPolicy'] in {'approve', 'reject'} and any(
                p['status'] == 'pending' and not p['needsReview'] for p in state['proposals'])
            if timestamp < deadline and not expired_turn and no_delivery and no_completion and not needs_decision and not clock_due \
                    and not self.host.world_work_due(observed, state, config, timestamp, bool(active) or pending_input):
                return
        del observed, state, config
        with self.host.lock, self.host.store(run_id).transaction() as (bundle, state, config):
            if state["phase"] in {"ready", "completed", "timeout", "failed", "restoring"}:
                return
            if state.get('rollbackFrozen'):
                return
            saved_time, saved_clock = state['time'], deepcopy(state.get('clock'))
            self.operations.phone_clock_sync(state, self.operations.now())
            old = self.operations.encode(state)
            execution = config["task"]["execution"]
            deadline = state.get('postTaskDeadlineAt') or state["startedAt"] + execution["timeoutMs"]
            if self.operations.now() >= deadline:
                state.update(phase="completed" if state.get('scenarioCompletedAt') else "timeout", auto=False)
                for interaction in state.get('userMessageInteractions', []):
                    if interaction['status'] == 'pending':
                        interaction['status'] = 'cancelled'
                        bundle['checkpoints'].pop('user-message:' + interaction['id'], None)
                        self.host.capture(bundle, state, interaction['eventId'], 'after_timeout')
                for turn in state["turns"]:
                    if turn["status"] in {"queued", "running"}:
                        turn.update(status="timeout", outcome="failed", summary="Run timeout", finishedAt=self.operations.now())
                        self.host.notify_command_failure(state, turn)
                        self.host.capture_turn(bundle, state, turn, 'after_timeout')
                initial = json.loads((self.host.root / run_id / "initial_snapshot.json").read_text())
                self.host.evaluate(bundle, state, config, "after_task", None, initial)
            else:
                for turn in state["turns"]:
                    # Serialized agents have not started queued turns yet. Their
                    # execution budget begins at claim; the run deadline above
                    # still bounds queue waiting and all remaining work.
                    if turn["status"] == "running" and self.operations.now() - turn["startedAt"] >= execution["agentTurnTimeoutMs"]:
                        self.host.finish(bundle, state, config, turn, {"outcome": "failed", "summary": "Agent turn timeout"})
                        turn.update(status="timeout", outcome="failed", summary="Agent turn timeout", finishedAt=self.operations.now())
                        self.host.notify_command_failure(state, turn)
                        self.host.capture_turn(bundle, state, turn, 'after_timeout')
                for request in state.get('simulatedUser', {}).get('requests', []):
                    # A service restart loses the model call; retry it instead of waiting forever.
                    if request['status'] == 'inflight' and self.operations.now() - request.get('claimedAt', 0) >= 600000:
                        request['status'] = 'pending'
                if (state.get('judge') or {}).get('status') == 'inflight' and self.operations.now() - state['judge'].get('claimedAt', 0) >= 600000:
                    state['judge']['status'] = 'pending'
                for request in self.operations.npc_outstanding(state):
                    if request['status'] == 'inflight' and self.operations.now() - request.get('claimedAt', 0) >= 600000:
                        request['status'] = 'pending'
                if self.host.live_sources_due(state):
                    self.host.advance_sources(bundle, state, config, state['time'])
                if state.get('script'):
                    # Queue NPC replies to new owner messages first: the message that resolves a
                    # question must not leave the world looking quiet before its reply exists.
                    self.operations.npcs_schedule(bundle, state, config)
                    self.host.script_tick(bundle, state, config)
                if state["auto"]:
                    self.host.deliver(bundle, state, config)
                elif (self.host.step_holder(state) or {}).get('step'):
                    self.host.continue_step(bundle, state, config)
                if state["userPolicy"] in {'approve', 'reject'}:
                    for item in state["proposals"]:
                        if item["status"] == "pending" and not item["needsReview"]:
                            self.host.decide(bundle, state, config, {"id": item["id"], "expectedVersion": item["version"],
                                                         "decision": "approve" if state["userPolicy"] == "approve" else "reject",
                                                         **({'optionId': item['options'][0]['id']} if item.get('options') and state['userPolicy'] == 'approve' else {})}, decision_source='policy')
                self.operations.npcs_schedule(bundle,state,config)
                delivered = state["index"] == len(self.host.events(state, config)) and not self.operations.scripts_busy(state.get('script'))
                active = any(t["status"] in {"running", "queued"} for t in state["turns"]) or any(i['status'] == 'pending' for i in state.get('userMessageInteractions', [])) or self.operations.simuser_waiting(state) or bool(self.operations.npc_outstanding(state))
                active = active or self.operations.npcs_pending(bundle) or any(c['status'] in {'ringing','connected'} for c in state.get('telephony',{}).get('calls',[]))
                pending = any(p["status"] in {"pending", "executing"} for p in state["proposals"])
                done = delivered and not active and not config.get('debug') and not state.get('scenarioCompletedAt') and (not execution["waitForPendingProposals"] or not pending)
                if done and self.operations.judge_required(config, state):
                    self.operations.judge_request(state, self.operations.now())  # Evaluate once the judge has answered (or failed).
                elif done:
                    state.update(phase="completed", auto=False)
                    initial = json.loads((self.host.root / run_id / "initial_snapshot.json").read_text())
                    self.host.evaluate(bundle, state, config, "after_task", None, initial)
                    if config.get('postTaskMs'):
                        state['scenarioCompletedAt'] = self.operations.now()
                        self.host.audit(bundle, state, 'scenario.completed', {}, 'scheduler')
                        # Freeze before allowing further writes. Keep the existing
                        # Agent session alive; the bridge only exits on terminal phases.
                        # Same blob-referenced form as state.json: the expanded bundle (restore points and
                        # snapshots, ~650 MB in the 2026-11-19 demo) took ~20 s to write under the lock and the
                        # Agent's checkpoint call timed out. Blobs are content-addressed and never rewritten.
                        self.operations.write_text(self.host.root / run_id / 'scenario-completion.json', self.host.store(run_id)._text(bundle))
                        # The frozen bundle is sufficient to recover/export evidence.
                        # Do not fan it out into dozens of files while holding
                        # the live runtime lock on a slow filesystem.
                        result = self.host.result(run_id, bundle)
                        state.update(phase='playground', userPolicy='manual', scenarioResult=result,
                                     postTaskDeadlineAt=self.operations.now() + config['postTaskMs'])
            if self.operations.encode(state) != old:
                self.host.audit(bundle, state, "scheduler.tick", {}, "scheduler")
            elif saved_clock is not None:
                # Clock projection alone must not rewrite idle evidence, even
                # when NPC/debug completion checks require a transaction.
                state['time'], state['clock'] = saved_time, saved_clock
