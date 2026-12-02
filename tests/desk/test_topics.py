"""Project topics in a local Desk snapshot, without starting a native provider."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autoswarm import topic_routes
from autoswarm.desk.watch import Scanner, diff
from autoswarm.records import Records, write_json


class DeskTopicTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict("os.environ", {"HOME": str(self.root), "CODEX_HOME": str(self.root / "codex")})
        env.start()
        self.addCleanup(env.stop)
        self.home = self.root / "records"
        self.records = Records(self.home)
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.topic_id = "topic_" + "0" * 32
        self.owner = "main_" + "1" * 32
        self.call = "call_" + "2" * 32
        self.bindings = {p: {"provider": p, "thread_id": native, "title": "Same name"}
                         for p, native in (("codex", "source"), ("dsh", "target"))}
        stat = self.workspace.stat()
        self.identity = [stat.st_dev, stat.st_ino]
        self.registry = {"version": 1, "topics": {self.topic_id: {
            "topic_id": self.topic_id, "title": "Same name", "workspace": str(self.workspace),
            "workspace_identity": self.identity, "bindings": self.bindings}}, "requests": {}}
        self.registry_path = self.home / "conversation-topics" / "registry.json"
        write_json(self.registry_path, self.registry)
        self.receipt = {"topic_id": self.topic_id, "action": "create_topic_thread", "sender": self.owner,
                        "workspace": str(self.workspace), "workspace_identity": self.identity, "provider": "dsh",
                        "source_provider": "codex", "source_thread_id": "source", "thread_id": "target",
                        "request_id": "request-one", "call_id": self.call, "state": "unknown",
                        "prompt": "PRIVATE INSTRUCTION", "title": "Same name"}
        self.receipt_path = topic_routes._path(self.records, self.topic_id, self.owner, "request-one")
        write_json(self.receipt_path, self.receipt)
        self.task = {"call_id": self.call, "agent_id": self.call, "controller_id": self.owner, "provider": "dsh",
                     "workspace": str(self.workspace), "prompt": "PRIVATE ORIGINAL HISTORY", "native_session_id": "target"}
        self.directory = self.home / "calls" / self.call
        write_json(self.directory / "task.json", self.task)
        self.scanner = Scanner(self.home)

    def routes(self):
        return self.scanner.scan()["topics"][self.topic_id]["routes"]

    def test_live_result_appears_for_exact_owned_call_without_writing(self):
        lock = self.directory / "runner.lock"
        write_json(self.directory / "handle.json", {"runner_lock": str(lock), "native_session_id": "target"})
        before = self.scanner.scan()
        self.assertFalse(lock.exists())
        write_json(self.directory / "result.json", {"outcome": "completed", "content": "Selected answer",
                                                   "native_session_id": "target"})
        after = self.scanner.scan()
        self.assertTrue(any(e["event"] == "topic.changed" for e in diff(before, after)))
        public = after["topics"][self.topic_id]
        self.assertNotIn("PRIVATE", json.dumps(public))
        self.assertEqual((public["routes"][0]["state"], public["routes"][0]["reply"]), ("completed", "Selected answer"))
        for change in ({"controller_id": "main_" + "4" * 32}, {"workspace": str(self.root)}, {"provider": "codex"},
                       {"native_session_id": "different"}):
            with self.subTest(change=change):
                write_json(self.directory / "task.json", {**self.task, **change})
                self.assertNotIn("reply", self.routes()[0])
        self.assertFalse(lock.exists())

    def test_native_project_or_title_failure_hides_output(self):
        write_json(self.receipt_path, {**self.receipt, "project_id": "app-project-one"})
        write_json(self.directory / "result.json", {"outcome": "completed", "content": "Unrelated project"})
        self.assertNotIn("reply", self.routes()[0])
        write_json(self.directory / "task.json", {**self.task, "project_id": "app-project-one"})
        for code in ("native_project_mismatch", "native_title_failed"):
            write_json(self.directory / "result.json", {"outcome": "failed", "error_code": code, "content": "Unassigned"})
            self.assertEqual(self.routes()[0]["error_code"], code)
            self.assertNotIn("reply", self.routes()[0])

    def test_replaced_directory_and_wrong_source_are_excluded(self):
        write_json(self.receipt_path, {**self.receipt, "source_thread_id": "same-title-different-id"})
        self.assertEqual(self.routes(), [])
        self.workspace.rename(self.root / "old")
        self.workspace.mkdir()
        self.assertEqual(self.scanner.scan()["topics"], {})

    def test_mailbox_ack_updates_without_reading_turns_or_reusing_call_result(self):
        msg = "msg_" + "3" * 32
        r = {**self.receipt, "action": "send_topic", "transport": "mailbox",
             "delivery_id": msg, "target_agent": self.call}
        write_json(self.receipt_path, r)
        path = self.home / "agents" / self.call / "messages" / msg
        write_json(path / "message.json", {"message_id": msg, "kind": "project_handoff", "from": self.owner, "to": self.call,
                                           "native_target": {"provider": "dsh", "id": "target"}})
        write_json(self.directory / "result.json", {"outcome": "completed", "content": "Unrelated reply"})
        self.assertEqual(self.routes()[0]["state"], "queued")
        write_json(path / "delivery.json", {"state": "delivered", "mechanism": "native_turn_completed"})
        route, = self.routes()
        self.assertEqual(route["state"], "completed")
        self.assertNotIn("reply", route)

    def test_mailbox_receipts_match_topic_status_for_each_message_kind(self):
        msg = "msg_" + "3" * 32
        receipt = {**self.receipt, "action": "send_topic", "transport": "mailbox",
                   "target_agent": self.call, "delivery_id": msg}
        write_json(self.receipt_path, receipt)
        path = self.home / "agents" / self.call / "messages" / msg
        for kind in ("project_handoff", "agent_message"):
            write_json(path / "message.json", {"message_id": msg, "kind": kind, "from": self.owner, "to": self.call,
                                               "native_target": {"provider": "dsh", "id": "target"}})
            for ack in ({"state": "delivered"}, {"state": "submitted"}, {"state": "submitted", "call_id": self.call},
                        {"state": "delivered", "mechanism": "native_turn_completed"},
                        {"state": "needs_attention", "error_code": "native_session_busy"},
                        {"state": "needs_attention", "error_code": "native_delivery_uncertain"}):
                with self.subTest(kind=kind, ack=ack):
                    write_json(path / "delivery.json", ack)
                    desk, = self.routes()
                    cli = topic_routes.receipt_view(self.records, receipt)
                    self.assertEqual((desk["state"], desk.get("error_code")), (cli["state"], cli.get("error_code")))
                    self.assertNotIn("reply", desk)

    def test_native_failure_reason_matches_topic_status(self):
        delivery = "handoff_" + "3" * 32
        receipt = {**self.receipt, "action": "send_topic", "transport": "handoff", "delivery_id": delivery}
        write_json(self.receipt_path, receipt)
        entry = {"receipt_id": delivery, "workspace": str(self.workspace), "thread_id": "target", "provider": "dsh",
                 "call_id": self.call, "agent_id": self.call, "state": "pending"}
        write_json(self.home / "managed-handoffs" / self.owner / (delivery + ".json"), entry)
        write_json(self.directory / "result.json", {"outcome": "failed", "error_code": "native_session_busy"})
        desk, = self.routes()
        cli = topic_routes.receipt_view(self.records, receipt)
        self.assertEqual((desk["state"], desk["error_code"]), ("not_sent", "native_session_busy"))
        self.assertEqual((cli["state"], cli["error_code"]), (desk["state"], desk["error_code"]))

    def test_malformed_registry_reports_warning_and_preserves_other_calls(self):
        write_json(self.registry_path, {"broken": True})
        snap = self.scanner.scan()
        self.assertEqual(snap["topics"], {})
        self.assertTrue(snap["warnings"])
        self.assertIn(self.call, snap["calls"])
