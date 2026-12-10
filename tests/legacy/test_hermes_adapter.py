"""Contract tests; the fake gateway is not a real Hermes/model evaluation."""
from __future__ import annotations

import copy
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2] / 'n2a'
sys.path.insert(0, str(ROOT))
from scripts.dev.hermes_notifications import HermesGateway, NotificationDispatcher, journal_lock
from scripts.dev.mobilegym_tools import available_tools, call_phone_tool


class Phone:
    base_url = "http://127.0.0.1:3000"
    session = "test-phone"

    def __init__(self):
        self.notifications, self.proposals, self.results, self.calls = [], [], [], []
        self.scenario = {"runId": "scenario-1", "receipts": [], "script": {"secret_future": "DO NOT EXPOSE"}}

    def receive(self, nid="n1", app="wechat"):
        self.notifications.insert(0, {"id": nid, "appId": app, "title": "张伟", "body": "请确认会议", "timestamp": 123, "read": False})
        self.scenario["receipts"].append({"notificationId": nid, "stepId": nid})

    def call(self, method, **params):
        self.calls.append((method, params))
        values = {"notifications.list": {"items": self.notifications}, "agent.proposals.list": self.proposals,
                  "agent.results.list": self.results, "scenario.status": self.scenario,
                  "system.info": {"now": 123, "user": {"name": "Owner"}}, "wechat.moments.like": {"liked": True}}
        return copy.deepcopy(values[method])


class Gateway:
    base_url = "http://127.0.0.1:8642"

    def __init__(self):
        self.calls, self.runs = [], {}
        self.fail_submit = False

    def request(self, path, body=None, **kwargs):
        self.calls.append((path, body, kwargs))
        if path == "/v1/runs":
            if self.fail_submit:
                raise TimeoutError("Acceptance uncertain")
            rid = f"run_{len(self.runs) + 1}"
            self.runs[rid] = {"run_id": rid, "status": "running"}
            return copy.deepcopy(self.runs[rid])
        rid = path.split("/")[3]
        if path.endswith("/stop"):
            self.runs[rid]["status"] = "cancelled"
        return copy.deepcopy(self.runs[rid])


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "journal.json"
        self.phone, self.gateway = Phone(), Gateway()
        self.runner = NotificationDispatcher(self.phone, self.gateway, self.path)

    def test_idle_and_silent_events_never_call_hermes(self):
        self.runner.tick()
        self.assertEqual(self.gateway.calls, [])
        self.phone.notifications = [{"id": "result", "title": "Done"}, {"id": "approval", "appId": "wechat", "approvalId": "p"}]
        self.runner.tick()
        self.assertEqual(self.gateway.calls, [])

    def test_dedup_restart_and_only_visible_event_in_prompt(self):
        self.phone.receive()
        self.runner.tick()
        self.runner = NotificationDispatcher(self.phone, self.gateway, self.path)
        self.runner.tick()
        submissions = [call for call in self.gateway.calls if call[0] == "/v1/runs"]
        self.assertEqual(len(submissions), 1)
        body = submissions[0][1]
        self.assertEqual(json.loads(body["input"])["notification"]["id"], "n1")
        self.assertNotIn("DO NOT EXPOSE", json.dumps(body))
        self.assertTrue(submissions[0][2]["event_key"].startswith("mobilegym-"))

    def test_collects_new_events_while_model_runs_and_approval_does_not_block(self):
        self.phone.receive("n1")
        self.runner.tick()
        self.phone.receive("n2", "email")
        self.runner.tick()
        self.assertEqual(len(self.gateway.runs), 1)
        self.phone.proposals.append({"id": "p1", "sourceNotificationId": "n1", "status": "pending"})
        self.gateway.runs["run_1"]["status"] = "completed"
        self.runner.tick()
        self.runner.tick()
        self.assertEqual(self.runner.state["jobs"]["n1"]["status"], "waiting_approval")
        self.assertEqual(len(self.gateway.runs), 2)
        self.phone.proposals[0]["status"] = "rejected"
        self.runner.tick()
        self.assertEqual(self.runner.state["jobs"]["n1"]["status"], "completed")

    def test_final_answer_without_result_is_not_task_completion(self):
        self.phone.receive()
        self.runner.tick()
        self.gateway.runs["run_1"]["status"] = "completed"
        self.runner.tick()
        self.runner.tick()
        self.assertEqual(self.runner.state["jobs"]["n1"]["status"], "failed")
        self.assertFalse(any(m == "scenario.agent.complete" for m, _ in self.phone.calls))

    def test_refreshes_phone_snapshot_after_hermes_finishes(self):
        self.phone.receive()
        self.runner.tick()
        self.gateway.runs["run_1"]["status"] = "completed"
        self.runner.tick()
        self.phone.results.append({"notificationId": "n1", "summary": "Done"})
        self.runner.tick()
        self.assertEqual(self.runner.state["jobs"]["n1"]["status"], "completed")

    def test_expired_proposal_does_not_complete_or_repeat(self):
        self.phone.receive()
        self.runner.tick()
        self.gateway.runs["run_1"]["status"] = "completed"
        self.phone.proposals.append({"id": "p", "sourceNotificationId": "n1", "status": "expired"})
        self.runner.tick()
        self.runner.tick()
        self.assertEqual(self.runner.state["jobs"]["n1"]["status"], "failed")
        self.assertEqual(len(self.gateway.runs), 1)

    def test_unknown_submission_is_not_retried_after_restart(self):
        self.phone.receive()
        self.gateway.fail_submit = True
        with self.assertRaises(TimeoutError):
            self.runner.tick()
        self.gateway.fail_submit = False
        self.phone.receive("n2")
        resumed = NotificationDispatcher(self.phone, self.gateway, self.path)
        resumed.tick()
        self.assertEqual(resumed.state["jobs"]["n1"]["status"], "uncertain")
        self.assertEqual(len(self.gateway.calls), 1)

    def test_reset_cancels_previous_run_before_next_work(self):
        self.phone.receive()
        self.runner.tick()
        self.phone.scenario = {"runId": "scenario-2", "receipts": []}
        self.phone.notifications = []
        self.runner.tick()
        self.runner.tick()
        self.assertEqual(self.runner.state["jobs"]["n1"]["status"], "cancelled")
        self.assertTrue(any(path.endswith("/stop") for path, _, _ in self.gateway.calls))

    def test_journal_scope_and_single_writer(self):
        self.runner.save()
        self.phone.session = "other"
        with self.assertRaises(ValueError):
            NotificationDispatcher(self.phone, self.gateway, self.path)
        with journal_lock(self.path):
            with self.assertRaises(RuntimeError):
                with journal_lock(self.path):
                    pass


class ToolTests(unittest.TestCase):
    def test_schema_and_allowlist_block_private_and_disabled_methods(self):
        phone = Phone()
        for name in ("scenario.load", "system.snapshot", "phone.open", "wechat.messages.send"):
            with self.assertRaises(ValueError):
                call_phone_tool(phone, "mobilegym_" + name.replace(".", "_"), {})
        self.assertEqual(phone.calls, [])
        self.assertIn("mobilegym_wechat_messages_send", available_tools(True))
        with self.assertRaises(Exception):
            call_phone_tool(phone, "mobilegym_wechat_moments_like", {"momentId": "m", "liked": "true"})
        self.assertEqual(phone.calls, [])
        self.assertEqual(call_phone_tool(phone, "mobilegym_wechat_moments_like", {"momentId": "m", "liked": True}), {"liked": True})


class ProtocolTests(unittest.TestCase):
    def test_real_native_hermes_plugin_discovery_and_http_forwarding(self):
        from scripts.dev.setup_hermes_api import configure
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "data": {"items": [], "unreadCount": 0}}).encode())

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as temporary:
                home = Path(temporary)
                configure(home, "test-phone", f"http://127.0.0.1:{http.server_port}", 8642, False)
                source = Path(os.environ.get("MOBILEGYM_HERMES_SOURCE", ROOT.parent / "hermes-agent"))
                script = '''
import json
from hermes_cli.plugins import get_plugin_manager
from tools.registry import registry
manager = get_plugin_manager()
manager.discover_and_load()
names = registry.get_tool_names_for_toolset("mobilegym")
assert "mobilegym_notifications_list" in names, names
assert "mobilegym_wechat_messages_send" not in names, names
result = json.loads(registry.dispatch("mobilegym_notifications_list", {}, scope=manager.scope_key))
assert result == {"ok": True, "data": {"items": [], "unreadCount": 0}}, result
invalid = json.loads(registry.dispatch("mobilegym_wechat_moments_like", {"momentId":"m", "liked":"true"}, scope=manager.scope_key))
assert invalid["ok"] is False, invalid
print("Native Hermes registration, validation and HTTP forwarding passed")
'''
                result = subprocess.run([sys.executable, "-c", script], cwd=source,
                                        env={**os.environ, "HERMES_HOME": str(home)}, text=True, capture_output=True, timeout=90)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(calls, [{"session": "test-phone", "method": "notifications.list", "params": {}}])
        finally:
            http.shutdown()
            http.server_close()


if __name__ == "__main__":
    unittest.main()
