"""Host-side EventScheduleAgent worker on the Claude Agent SDK (claude-sonnet-5-5, effort low by default).

Runs outside the N2A service and its container, using the host's Claude Code login (never an API key).
It polls `script.plan.claim` for one run, plans with the same system prompt, tools, draft validation and
limits as `n2a_service.scheduler_agent`, and returns the result with `script.plan.submit`, where the service
re-validates the whole draft before committing it. The service must run with N2A_SCHEDULER_PROTOCOL=external.

Host-only dependency: `claude-agent-sdk` (see requirements-event-schedule-worker.txt); it is not part of the
service image. Usage:

    N2A_PLANNER_TOKEN=... python -m n2a_studio.event_schedule_worker --base-url http://127.0.0.1:3100 --run-id run-...

N2A_PLANNER_TOKEN is optional for a loopback service without an operator token. Logs carry per-plan metrics
only (rounds, wall time, turns, cost), never raw SDK messages, prompts' system/init data or credentials.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from n2a_service.public import planner_contract as sa  # noqa: E402  single source: SYSTEM, TOOLS, ALIASES, execute, limits
from n2a_protocol.client import N2AClient, N2ATransportError  # noqa: E402
from n2a_service.public import Draft  # noqa: E402

log = logging.getLogger('n2a.event_schedule_worker')

DEFAULT_MODEL, DEFAULT_EFFORT = 'claude-sonnet-5-5', 'low'
PROTOCOL = 'claude-agent-sdk'
SERVER = 'n2a'
# Credentials the SDK must not see: the worker uses the host's Claude Code login only.
STRIPPED_ENV = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'N2A_PLANNER_TOKEN')
SAME_ROUND = '同一轮里有工具调用失败，请先根据错误修正，再调用 script_finish'


def _json(value):
    return json.dumps(value, ensure_ascii=False)


# ---------------------------------------------------------------- tools (SDK-independent, unit-tested)
def handlers(draft, state):
    """One async handler per model tool name, returning MCP tool results.

    Same-round rule: the SDK does not tell a handler which assistant message a call came from, so a failed edit
    sets a flag that refuses the next script_finish once (the refusal reports it, like the in-service loop);
    a later finish is accepted unless another edit failed in between."""
    def make(alias, name):
        async def handler(args):
            entry = {'tool': name, 'modelName': alias}
            state['calls'].append(entry)
            try:
                if not isinstance(args, dict):
                    raise ValueError('Tool arguments must be an object')
                entry['arguments'] = args
                if name == 'script.finish':
                    if state['failedEdit']:
                        state['failedEdit'] = False
                        raise ValueError(SAME_ROUND)
                    summary = args.get('summary')
                    if not isinstance(summary, str) or not summary.strip():
                        raise ValueError('summary is required')
                    state['summary'] = summary.strip()[:1000]
                    entry['result'] = {'ok': True}
                    return {'content': [{'type': 'text', 'text': _json({'ok': True})}]}
                output = {'ok': True, **sa.execute(draft, name, args), 'pending': draft.view()}
                entry['result'] = {k: v for k, v in output.items() if k != 'pending'}
                return {'content': [{'type': 'text', 'text': _json(output)}]}
            except (ValueError, TypeError) as error:
                if name != 'script.finish':
                    state['failedEdit'] = True
                entry['error'] = str(error)
                return {'content': [{'type': 'text', 'text': _json({'ok': False, 'error': str(error)})}], 'is_error': True}
        return handler
    return {alias: make(alias, name) for alias, name in sa.ALIASES.items()}


# ---------------------------------------------------------------- one plan
async def _converse(sdk, claim, model, effort, system, draft, state, metrics, cwd):
    tools = []
    for alias, handler in handlers(draft, state).items():
        description, schema = sa.TOOLS[sa.ALIASES[alias]]
        tools.append(sdk.tool(alias, description, schema)(handler))
    server = sdk.create_sdk_mcp_server(name=SERVER, version='1.0.0', tools=tools)

    async def stop_after_finish(input_data, tool_use_id, context):
        # End the loop once script_finish succeeded instead of paying for a closing turn.
        return {'continue_': False, 'stopReason': 'script_finish'} if state['summary'] is not None else {}

    env = {'ENABLE_TOOL_SEARCH': 'false', 'NO_PROXY': '127.0.0.1,localhost', 'no_proxy': '127.0.0.1,localhost'}
    options = sdk.ClaudeAgentOptions(
        model=model, effort=effort, system_prompt=system,
        tools=[],  # no built-in tools
        allowed_tools=[f'mcp__{SERVER}__{alias}' for alias in sa.ALIASES],
        mcp_servers={SERVER: server}, setting_sources=[], cwd=cwd, max_turns=sa.MAX_ROUNDS, env=env,
        extra_args={'strict-mcp-config': None, 'no-session-persistence': None},
        hooks={'PostToolUse': [sdk.HookMatcher(matcher=f'mcp__{SERVER}__script_finish', hooks=[stop_after_finish])]})
    started, ids, rounds = metrics['started'], [], []
    async with sdk.ClaudeSDKClient(options=options) as client:
        await client.query(sa.prompt(claim))
        async for message in client.receive_response():
            if isinstance(message, sdk.AssistantMessage):
                key = getattr(message, 'message_id', None) or id(message)
                if key not in ids:
                    ids.append(key)
                    rounds.append({'round': len(rounds) + 1, 'text': '', 'calls': [], 'at': round(time.monotonic() - started, 2)})
                record = rounds[ids.index(key)]
                for block in message.content:
                    if isinstance(block, sdk.TextBlock):
                        record['text'] = (record['text'] + block.text)[:4000]
                    elif isinstance(block, sdk.ToolUseBlock):
                        alias = block.name.split('__')[-1]
                        record['calls'].append({'tool': sa.ALIASES.get(alias, alias), 'modelName': alias, 'arguments': block.input})
            elif isinstance(message, sdk.ResultMessage):
                metrics.update(numTurns=message.num_turns, totalCostUsd=message.total_cost_usd, durationApiMs=message.duration_api_ms,
                               resultSubtype=message.subtype, isError=message.is_error,
                               models=sorted((getattr(message, 'model_usage', None) or {}).keys()))
    return rounds


def plan(claim, model=DEFAULT_MODEL, effort=DEFAULT_EFFORT, sdk=None):
    """Same contract as scheduler_agent.plan, plus `metrics`; never raises for model or tool problems."""
    if sdk is None:
        import claude_agent_sdk as sdk
    for key in STRIPPED_ENV:  # The SDK's CLI inherits this process's environment: keep it on the host login.
        os.environ.pop(key, None)
    system = sa.SYSTEM.format(owner=claim['owner'])
    meta = {'protocol': PROTOCOL, 'model': model, 'system': system}
    draft = Draft.load(claim['script'], claim['draft'], claim['nowSim'], claim['people'], claim['zone'])
    state = {'calls': [], 'summary': None, 'failedEdit': False}
    metrics = {'effort': effort, 'started': time.monotonic()}
    rounds, failure = [], None
    with tempfile.TemporaryDirectory(prefix='n2a-planner-cwd-') as cwd:  # empty: nothing for the CLI to read
        try:
            rounds = asyncio.run(asyncio.wait_for(_converse(sdk, claim, model, effort, system, draft, state, metrics, cwd),
                                                  timeout=sa.LIMIT_SECONDS))
        except (asyncio.TimeoutError, TimeoutError):
            failure = ('timeout', f'超过 {sa.LIMIT_SECONDS} 秒仍未完成')
        except Exception as error:  # SDK, CLI or login problems
            failure = ('model', 'Agent SDK error: ' + type(error).__name__ + ': ' + str(error)[:300])
    metrics['wallSeconds'] = round(time.monotonic() - metrics.pop('started'), 2)
    metrics['toolCalls'] = len(state['calls'])
    if failure is None and state['summary'] is None:
        failure = ('rounds', f'{sa.MAX_ROUNDS} 轮内没有调用 script.finish')
    if failure:
        return {**meta, 'outcome': 'failed', 'code': failure[0], 'message': failure[1], 'rounds': rounds, 'metrics': metrics}
    return {**meta, 'outcome': 'finish', 'draft': draft.data, 'summary': state['summary'], 'rounds': rounds, 'metrics': metrics}


# ---------------------------------------------------------------- polling loop
TRANSIENT = (OSError, N2ATransportError, ValueError)  # URLError/timeouts are OSError; a non-JSON proxy page is ValueError


class Worker:
    def __init__(self, client, model=DEFAULT_MODEL, effort=DEFAULT_EFFORT, poll=1.0, record=None, planner=plan):
        self.client, self.model, self.effort, self.poll = client, model, effort, poll
        self.record, self.planner = record, planner
        self.stopping, self.planning = threading.Event(), False

    def write(self, entry):
        log.info('plan %s', _json(entry))
        if self.record:
            with open(self.record, 'a') as output:
                output.write(_json(entry) + '\n')

    def submit(self, plan_id, result):
        for attempt in range(5):
            try:
                return self.client.call('script.plan.submit', {'planId': plan_id, 'result': result})
            except TRANSIENT as error:
                log.warning('submit failed (%s); retrying', type(error).__name__)
                if self.stopping.wait(min(8, 2 ** attempt)):
                    break
            except RuntimeError as error:
                if 'already has a result' in str(error):
                    return None  # An earlier attempt reached the service.
                raise
        raise RuntimeError('Could not submit the plan result')

    def step(self):
        """Claim and run at most one plan. Returns True when a plan was handled."""
        claim = self.client.call('script.plan.claim')
        if not claim:
            return False
        self.planning = True
        try:
            result = self.planner(claim, self.model, self.effort)
        finally:
            self.planning = False
        committed = self.submit(claim['planId'], result)
        metrics = result.get('metrics') or {}
        self.write({'planId': claim['planId'], 'outcome': result['outcome'], 'status': (committed or {}).get('status', 'discarded'),
                    'code': result.get('code'), 'summary': result.get('summary'),
                    'rounds': [len(r.get('calls', [])) for r in result.get('rounds', [])], **metrics})
        return True

    def run(self):
        failures = 0
        while not self.stopping.is_set():
            try:
                handled = self.step()
                failures = 0
            except TRANSIENT as error:
                failures += 1
                log.warning('service unreachable (%s)', type(error).__name__)
                handled = False
            except RuntimeError as error:  # service-side refusal, e.g. external planning off or run closed
                failures += 1
                log.warning('service refused: %s', str(error)[:200])
                handled = False
            if not handled:
                self.stopping.wait(min(30, self.poll * (2 ** min(failures, 5))) if failures else self.poll)


class Stop(BaseException):
    pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--base-url', required=True, help='N2A service URL, e.g. http://127.0.0.1:3100')
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--model', default=DEFAULT_MODEL)
    parser.add_argument('--effort', default=DEFAULT_EFFORT, choices=['low', 'medium', 'high', 'xhigh', 'max'])
    parser.add_argument('--poll', type=float, default=1.0, help='Seconds between claims (default 1)')
    parser.add_argument('--record', type=Path, help='Append one JSON line of metrics per plan')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    token = os.environ.get('N2A_PLANNER_TOKEN') or None
    for key in STRIPPED_ENV:  # The SDK subprocess inherits the environment; keep it on the host login.
        os.environ.pop(key, None)
    for key in ('NO_PROXY', 'no_proxy'):
        os.environ[key] = ','.join(filter(None, [os.environ.get(key), '127.0.0.1,localhost']))
    worker = Worker(N2AClient(args.base_url, run_id=args.run_id, token=token, timeout=60), args.model, args.effort, args.poll, args.record)

    def terminate(_signum, _frame):
        worker.stopping.set()
        if worker.planning:
            raise Stop()  # Abort the SDK conversation; its subprocess is closed by the async context.
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    log.info('EventScheduleAgent worker for %s at %s (model %s, effort %s)', args.run_id, args.base_url, args.model, args.effort)
    try:
        worker.run()
    except Stop:
        pass
    log.info('worker stopped')
    return 0


if __name__ == '__main__':
    sys.exit(main())
