import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from autoswarm import codex_route_native as routes
from autoswarm.native import Native, Output
from autoswarm.records import Records, SwarmError, write_json


class CodexRouteNativeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.sessions = root / "codex" / "sessions"
        self.sessions.mkdir(parents=True)
        env = patch.dict(os.environ, {"CODEX_HOME": str(self.sessions.parent)})
        env.start()
        self.addCleanup(env.stop)
        self.work = str(root / "work")
        self.parent = self.thread("parent")
        self.child = self.thread("child", "parent")
        self.settings = {"cwd": self.work, "model": "parent-model", "model_provider_id": "parent-provider",
                         "approval_policy": "on-request", "approvals_reviewer": "user",
                         "permission_profile": {"type": "managed", "network": "restricted", "file_system": {
                             "type": "restricted", "entries": [
                                 {"path": {"type": "special", "value": {"kind": "root"}}, "access": "read"}]}}}
        self.publish(self.parent, self.settings)
        self.records = Records(root / "records")
        self.call = "call_" + "1" * 32
        self.records.call(self.call).mkdir(parents=True)
        self.fields = {}
        self.stdin = io.BytesIO()

    def thread(self, sid, attached=None):
        path = self.sessions / ("rollout-test-" + sid + ".jsonl")
        path.touch()
        return {"id": sid, "path": str(path), "model": "parent-model", "modelProvider": "parent-provider",
                "cwd": self.work, "projectId": "project", "forkedFromId": "parent" if sid != "parent" else None,
                "attachedToThreadId": attached, "name": "Parent" if sid == "parent" else "",
                "historyMode": "paginated"}

    def row(self, thread, event):
        with Path(thread["path"]).open("a") as f:
            f.write(json.dumps(event) + "\n")

    def publish(self, thread, settings):
        self.row(thread, {"type": "event_msg", "payload": {
            "type": "thread_settings_applied", "thread_id": thread["id"], "thread_settings": settings}})

    def start(self, dest, **extra):
        task = {"call_id": self.call, "provider": "codex", "prompt": "Authorized prompt", "workspace": self.work,
                "native_options": {"model": "connector-default", "effort": "high", "sandbox": "danger-full-access"},
                "codex_route": {"parent_thread_id": "parent", "project_id": "project", "destination": dest,
                                "title": "Sender · task", **extra}}
        self.native = Native(self.records, task, Mock(stdin=self.stdin), Output(), lambda sid: None,
                             lambda phase, **fields: self.fields.update(fields))
        self.native.start()
        self.assertTrue(self.last()["params"]["capabilities"]["experimentalApi"])
        self.reply("initialize", {})
        self.assertEqual(self.last()["params"], {"threadId": "parent", "includeTurns": False})
        self.reply("thread/read", {"thread": self.parent})

    def last(self):
        return json.loads(self.stdin.getvalue().splitlines()[-1])

    def reply(self, method, value, *, error=False):
        last = self.last()
        self.assertEqual(last["method"], method)
        self.native.feed(json.dumps({"id": last["id"], "error" if error else "result": value}))

    def opened(self, thread):
        return {"thread": thread, "model": "parent-model", "modelProvider": "parent-provider", "cwd": self.work,
                "approvalPolicy": "on-request", "approvalsReviewer": "user",
                "sandbox": {"type": "readOnly", "networkAccess": False}}

    def acknowledge_settings(self, target):
        self.assertEqual(self.last()["method"], "thread/settings/update")
        self.publish(target, self.settings)
        self.reply("thread/settings/update", {})

    def test_main_without_turn_context_inherits_published_settings_and_tracks_actual_turn(self):
        self.start("main")
        p = self.last()["params"]
        self.assertEqual((p["threadId"], p["model"], p["sandbox"], p["approvalPolicy"]),
                         ("parent", "parent-model", "read-only", "on-request"))
        self.reply("thread/resume", self.opened(self.parent))
        self.acknowledge_settings(self.parent)
        self.assertEqual(self.last()["params"], {"threadId": "parent", "input": [{"type": "text", "text": "Authorized prompt"}]})
        self.native.feed(json.dumps({"method": "turn/completed", "params": {"threadId": "parent", "turn": {
            "id": "another-turn", "status": "completed"}}}))
        self.reply("turn/start", {"turn": {"id": "this-turn"}})
        self.assertFalse(self.native.output.terminal)
        self.assertEqual(self.fields["native_turn_id"], "this-turn")
        self.assertEqual(self.fields["destination"], "main")
        self.native.feed(json.dumps({"method": "turn/completed", "params": {"threadId": "parent", "turn": {
            "id": "this-turn", "status": "failed", "error": {"message": "details", "codexErrorInfo": "usageLimitExceeded"}}}}))
        self.assertEqual(self.native.output.error_code, "usage_limit_exceeded")

    def test_attachment_is_verified_named_and_started_on_child_only(self):
        self.start("side")
        params = self.last()["params"]
        self.assertTrue(params["attachToSource"])
        self.assertNotIn("deferGoalContinuation", params)
        self.reply("thread/fork", self.opened(self.child))
        self.acknowledge_settings(self.child)
        self.assertEqual(self.last()["params"], {"threadId": "child", "name": "Sender · task"})
        self.reply("thread/name/set", {})
        self.assertEqual(self.last()["params"]["threadId"], "child")
        self.assertEqual(self.fields["destination"], "side")

    def test_side_reuses_only_the_verified_attachment(self):
        self.start("side", reuse_thread_id="child", reuse_title="Prior title")
        self.reply("thread/read", {"thread": self.child})
        self.assertEqual(self.last()["params"]["threadId"], "child")
        self.reply("thread/resume", self.opened(self.child))
        self.acknowledge_settings(self.child)
        self.assertEqual(self.last()["method"], "turn/start")
        self.assertEqual(self.fields["target_title"], "Prior title")

    def test_busy_child_creates_new_attachment_then_busy_parent_falls_back_to_one_independent_fork(self):
        self.start("side", reuse_thread_id="child")
        self.reply("thread/read", {"thread": self.child})
        self.reply("thread/resume", {"code": -32602, "message": "already has an active writer"}, error=True)
        self.assertTrue(self.last()["params"]["attachToSource"])
        self.reply("thread/fork", {"code": -32602, "message": "already has an active writer"}, error=True)
        self.assertNotIn("attachToSource", self.last()["params"])
        self.assertTrue(self.last()["params"]["deferGoalContinuation"])
        independent = self.thread("fork")
        self.reply("thread/fork", self.opened(independent))
        self.acknowledge_settings(independent)
        self.assertEqual(self.last()["params"]["name"], "Sender · task（来自 Parent）")
        self.reply("thread/name/set", {})
        self.assertEqual(self.fields["destination"], "fork")
        self.assertEqual(self.fields["fallback_reason"], "parent_writer_busy")

    def test_explicit_fork_rejects_parent_or_unrelated_thread_before_turn(self):
        self.start("fork")
        self.assertTrue(self.last()["params"]["deferGoalContinuation"])
        with self.assertRaises(SwarmError):
            self.reply("thread/fork", self.opened(self.parent))
        self.assertNotIn(b'turn/start', self.stdin.getvalue())

    def test_settings_after_last_turn_win_and_custom_named_profile_is_compared_in_full(self):
        old = {**self.settings, "approval_policy": "never", "sandbox_policy": {"type": "danger-full-access"}}
        self.row(self.parent, {"type": "turn_context", "payload": old})
        self.settings = {**self.settings, "active_permission_profile": {"id": "custom"}}
        self.publish(self.parent, self.settings)
        self.start("main")
        p = self.last()["params"]
        self.assertEqual((p["approvalPolicy"], p["permissions"]), ("on-request", "custom"))
        self.assertNotIn("sandbox", p)
        self.reply("thread/resume", {**self.opened(self.parent), "activePermissionProfile": {"id": "custom"}})
        self.publish(self.parent, {**self.settings, "permission_profile": {"type": "disabled"}})
        with self.assertRaisesRegex(SwarmError, "preserve"):
            self.reply("thread/settings/update", {})
        self.assertNotIn(b'turn/start', self.stdin.getvalue())

    def test_incomplete_workspace_grant_is_never_promoted_to_workspace_write(self):
        self.row(self.parent, {"type": "turn_context", "payload": {
            **self.settings, "sandbox_policy": {"type": "workspace-write"}}})
        with self.assertRaisesRegex(SwarmError, "preserve"):
            self.start("side")
        self.assertNotIn(b'thread/fork', self.stdin.getvalue())

    def test_custom_named_profile_round_trips_exactly_before_main_turn(self):
        rule = {"path": {"type": "path", "path": str(Path(self.work) / "private")}, "access": "deny"}
        self.settings["permission_profile"]["file_system"]["entries"].append(rule)
        self.settings["active_permission_profile"] = {"id": "restricted-project"}
        self.publish(self.parent, self.settings)
        self.start("main")
        self.assertEqual(self.last()["params"]["permissions"], "restricted-project")
        self.reply("thread/resume", {**self.opened(self.parent), "activePermissionProfile": {"id": "restricted-project"}})
        self.acknowledge_settings(self.parent)
        self.assertEqual(self.last()["method"], "turn/start")

    def test_unverifiable_parent_settings_stop_before_resuming(self):
        Path(self.parent["path"]).write_bytes(b'{"type":"session_meta","payload":{}}\n')
        with self.assertRaisesRegex(SwarmError, "preserve"):
            self.start("main")
        self.assertNotIn(b'thread/resume', self.stdin.getvalue())

    def test_withdrawn_before_native_turn_sends_no_prompt(self):
        self.start("main")
        self.reply("thread/resume", self.opened(self.parent))
        write_json(self.records.call(self.call) / "route-turn.json", {"state": "withdrawn"})
        with self.assertRaises(SwarmError) as caught:
            self.acknowledge_settings(self.parent)
        self.assertEqual(caught.exception.code, "withdrawn")
        self.assertNotIn(b'turn/start', self.stdin.getvalue())

    def test_unknown_attachment_error_does_not_attempt_a_second_fork(self):
        self.start("side")
        with self.assertRaises(SwarmError):
            self.reply("thread/fork", {"code": -32603, "message": "Storage write failed after reservation"}, error=True)
        self.assertEqual(self.stdin.getvalue().count(b'thread/fork'), 1)

    def test_metadata_ignores_embedded_type_tag_and_unrelated_settings(self):
        self.row(self.parent, {"type": "response_item", "payload": {"name": "turn_context", "text": "never settings"}})
        self.row(self.parent, {"type": "event_msg", "payload": {"type": "thread_settings_applied",
                  "thread_id": "other", "thread_settings": {"approval_policy": "never"}}})
        self.assertEqual(routes._metadata(self.parent), self.settings)
        with self.assertRaises(SwarmError):
            routes._metadata({**self.parent, "path": str(Path(self.work) / "rollout-test-parent.jsonl")})
