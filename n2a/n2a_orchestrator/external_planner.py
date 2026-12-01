"""Studio side of the external EventScheduleAgent: one host worker process per script experiment.

The experiment's N2A service runs with N2A_SCHEDULER_PROTOCOL=external and accepts a per-experiment
N2A_PLANNER_TOKEN that can only claim and submit plans. Studio starts `n2a_orchestrator.event_schedule_worker`
on the host once the service reports its run id, and stops it with the experiment or when Studio exits.
The token lives only in memory and in the two child environments, never in job files.
"""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
MODES = ('service', 'external')
# The worker must use the host's Claude Code login, never forwarded API credentials.
STRIPPED = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_BASE_URL')


def new_token():
    return secrets.token_urlsafe(32)


class ExternalPlanners:
    def __init__(self, folder, python=None, model=None, effort=None, save=None):
        self.folder, self.python = Path(folder), python or sys.executable
        self.model, self.effort, self.save = model, effort, save or (lambda job: None)
        self.processes, self.stopped, self.lock = {}, set(), threading.Lock()

    def status(self, job, value, error=None):
        job['plannerWorker'] = {'status': value, 'error': error}
        self.save(job)

    def start(self, job, client, token, wait=120):
        """Wait (in the background) for the experiment's run id, then start the worker for it."""
        with self.lock:
            self.stopped.discard(job['id'])
        self.status(job, 'starting')
        threading.Thread(target=self._start, args=(job, client, token, wait), name='n2a-planner-start', daemon=True).start()

    def _start(self, job, client, token, wait):
        deadline, run_id = time.monotonic() + wait, None
        while run_id is None and time.monotonic() < deadline:
            with self.lock:
                if job['id'] in self.stopped:
                    return
            try:
                run_id = client().run_id
            except Exception:
                time.sleep(1)
        if run_id is None:
            return self.status(job, 'failed', 'The experiment service did not report a run; EventScheduleAgent is not running')
        directory = self.folder / job['id']
        env = {key: value for key, value in os.environ.items() if key not in STRIPPED}
        env.update(N2A_PLANNER_TOKEN=token, PYTHONPATH=str(ROOT) + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else ''))
        command = [self.python, '-m', 'n2a_orchestrator.event_schedule_worker', '--base-url', f"http://127.0.0.1:{job['port']}",
                   '--run-id', run_id, '--record', str(directory / 'planner-plans.jsonl')]
        command += ['--model', self.model] if self.model else []
        command += ['--effort', self.effort] if self.effort else []
        with self.lock:
            if job['id'] in self.stopped:
                return
            with (directory / 'planner-worker.log').open('a') as output:
                process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
            self.processes[job['id']] = process
        self.status(job, 'running')
        code = process.wait()
        with self.lock:
            stopped = job['id'] in self.stopped
            self.processes.pop(job['id'], None)
        if not stopped:
            self.status(job, 'exited', f'EventScheduleAgent worker exited with code {code}; see planner-worker.log')

    def stop(self, job, timeout=10):
        with self.lock:
            self.stopped.add(job['id'])
            process = self.processes.pop(job['id'], None)
        if process is None:
            if (job.get('plannerWorker') or {}).get('status') in {'starting', 'running'}:
                self.status(job, 'stopped')
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait(timeout=5)
        self.status(job, 'stopped')

    def close(self, jobs):
        for job in jobs:
            if job['id'] in self.processes or (job.get('plannerWorker') or {}).get('status') == 'starting':
                self.stop(job)
