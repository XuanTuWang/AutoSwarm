"""Non-Desk senders address an authorized native thread without taking another agent's identity."""
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from autoswarm import engine, handoff, handoff_queue, messages
from autoswarm.records import Records, SwarmError, write_json


THREAD = "00000000-0000-4000-8000-000000000123"
FIXTURE = Path(__file__).parent / "fixtures/provider.py"


class ProjectHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.records = Records(self.root / "state")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("AUTOSWARM_") and k not in {"CLAUDE_SESSION_ID", "CODEX_THREAD_ID"}}
        env["CODEX_HOME"] = str(self.root / "isolated-codex")
        self.env = patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.trace = self.root / "requests"
        self.provider()
        lookup = patch("autoswarm.desk.codex_threads.require_thread",
                       return_value={"id": THREAD, "workspace": str(self.workspace)})
        self.require = lookup.start()
        self.addCleanup(lookup.stop)
        background = patch("autoswarm.handoff_queue.start")
        self.background = background.start()
        self.addCleanup(background.stop)

    def provider(self, *args):
        write_json(self.records.home / "config.json", {"providers": {"codex": {"command": [
            sys.executable, str(FIXTURE.resolve()), "codex", "--selection-trace=" + str(self.trace), *args]}}})

    def send(self, prompt="Fix the output", key="r1"):
        return handoff.send(self.records, self.workspace, THREAD, prompt, request_id=key)

    def status(self, sent, workspace=None):
        return handoff.status(self.records, sent["receipt_id"], workspace=workspace or self.workspace)

    def process_queued(self, sent):
        path = next((self.records.home / "handoffs").glob("*/" + sent["receipt_id"] + ".json"))
        handoff_queue._step(self.records, path)
        return self.status(sent)

    def bound(self, **changes):
        agent_id = "main_" + "5" * 32
        agent = {"agent_id": agent_id, "owner_id": None, "call_id": None,
                 "parent": {"host": "codex", "session_id": THREAD, "workspace": str(self.workspace),
                            "endpoint": "unix:///fixture.sock"}, **changes}
        write_json(messages.agent_path(self.records, agent_id) / "agent.json", agent)
        return agent_id

    def test_concurrent_retry_sends_once_as_the_project_service_and_status_does_not_replay(self):
        with ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(lambda _: self.send(), range(2)))
        self.assertEqual(receipts[0]["receipt_id"], receipts[1]["receipt_id"])
        self.assertEqual(receipts[0]["call_id"], receipts[1]["call_id"])
        result = engine.wait(self.records, [receipts[0]["call_id"]])[0]
        self.assertEqual(result["native_session_id"], THREAD)
        self.assertIn("AutoSwarm collaboration message from project handoff service", result["content"])
        self.assertIn("Fix the output", result["content"])
        self.assertEqual(self.status(receipts[0])["delivery"], {"state": "completed", "continued": True})
        self.assertEqual(len(list(self.records.calls())), 1)
        self.assertEqual(self.require.call_count, 1)
        self.assertNotIn("Fix the output", json.dumps(self.status(receipts[0])))
        with self.assertRaises(SwarmError) as conflict:
            self.send("Different work")
        self.assertEqual(conflict.exception.code, "handoff_request_conflict")
        wrong_project = self.root / "another"
        wrong_project.mkdir()
        with self.assertRaises(SwarmError) as foreign:
            self.status(receipts[0], wrong_project)
        self.assertEqual(foreign.exception.code, "handoff_not_found")

    def test_foreign_managed_target_and_unauthorized_worker_cannot_launch(self):
        self.bound(owner_id="main_" + "9" * 32)
        with self.assertRaises(SwarmError) as denied:
            self.send()
        self.assertEqual(denied.exception.code, "codex_thread_owned")
        worker = "call_" + "a" * 32
        write_json(self.records.call(worker) / "task.json", {"call_id": worker, "agent_id": worker, "provider": "claude-code",
                                                          "workspace": str(self.workspace), "controller_id": "main_" + "2" * 32})
        write_json(messages.agent_path(self.records, worker) / "agent.json",
                   {"agent_id": worker, "call_id": worker, "owner_id": "main_" + "2" * 32})
        self.bound()
        with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": worker}), self.assertRaises(SwarmError) as denied:
            self.send()
        self.assertEqual(denied.exception.code, "peer_not_allowed")
        self.assertFalse(self.trace.exists())

    def test_writer_conflict_and_wrong_thread_are_reported_without_a_turn(self):
        self.provider("resume-busy")
        sent = self.send()
        engine.wait(self.records, [sent["call_id"]])
        self.assertEqual(self.status(sent)["delivery"], {"state": "queued", "continued": False, "error_code": "native_session_busy"})
        self.assertEqual(self.send()["state"], "queued")
        self.assertNotIn("turn/start", self.trace.read_text())
        self.require.side_effect = SwarmError("codex_thread_not_found", "Archived")
        with self.assertRaises(SwarmError):
            self.send(key="next")
        self.assertEqual(len(list(self.records.calls())), 1)

    def test_legacy_call_without_an_agent_index_is_still_owned(self):
        old = "call_" + "c" * 32
        write_json(self.records.call(old) / "task.json", {"call_id": old, "provider": "codex", "workspace": str(self.workspace),
                   "controller_id": "main_" + "e" * 32, "native_session_id": THREAD})
        with self.assertRaises(SwarmError) as owned:
            self.send()
        self.assertEqual(owned.exception.code, "codex_thread_owned")
        self.assertFalse(self.trace.exists())

    def test_original_host_busy_is_not_interrupted_and_lost_ack_is_not_replayed(self):
        self.bound()
        resumed = {"thread": {"id": THREAD}}
        def read(state, cwd=None):
            return {"thread": {"id": THREAD, "cwd": str(cwd or self.workspace), "status": {"type": state}}}
        with patch("autoswarm.hosts.RPC") as client:
            rpc = client.return_value.__enter__.return_value
            rpc.request.side_effect = [resumed, read("active"), resumed, read("idle", self.root),
                                       resumed, read("idle"), ConnectionResetError()]
            busy = self.send()
            self.assertEqual(busy["delivery"], {"state": "queued", "continued": False, "error_code": "native_turn_active"})
            next_item = self.send(key="r2")
            self.assertEqual(next_item["delivery"]["error_code"], "handoff_waiting")
            self.assertEqual(self.process_queued(busy)["delivery"]["error_code"], "handoff_workspace_mismatch")
            unknown = self.process_queued(next_item)
            self.assertEqual(unknown["state"], "unknown")
            self.assertEqual(self.send(key="r2"), unknown)
            self.assertEqual(self.status(unknown), unknown)
            self.assertEqual([c.args[0] for c in rpc.request.call_args_list].count("turn/start"), 1)
            self.assertNotIn("turn/steer", [c.args[0] for c in rpc.request.call_args_list])
        self.assertFalse(list(self.records.calls()))

    def test_acknowledged_native_host_receipt_does_not_reveal_response_or_change_owner(self):
        target = self.bound()
        with patch("autoswarm.hosts.RPC") as client:
            rpc = client.return_value.__enter__.return_value
            rpc.request.side_effect = [{"thread": {"id": THREAD}}, {"thread": {"id": THREAD, "cwd": str(self.workspace),
                                       "status": {"type": "idle"}}}, {"turn": {"id": "confirmed"}}]
            result = self.send()
        self.assertEqual(result["delivery"], {"state": "submitted", "continued": True})
        self.assertEqual(result["turn_id"], "confirmed")
        self.assertIsNone(messages.agent(self.records, target)["owner_id"])
        self.assertFalse(list(self.records.calls()))

    def test_unregistered_thread_on_fixed_socket_requires_a_loaded_matching_thread(self):
        def reply(state):
            return {"thread": {"id": THREAD, "cwd": str(self.workspace), "status": {"type": state}}}
        with patch("autoswarm.hosts.local_codex_endpoint", return_value="unix:///fixture.sock"), patch("autoswarm.hosts.RPC") as client:
            rpc = client.return_value.__enter__.return_value
            rpc.request.side_effect = [reply("active"), reply("idle"), {"turn": {"id": "confirmed"}}, reply("notLoaded")]
            waiting = self.send()
            self.assertEqual(waiting["delivery"]["error_code"], "native_turn_active")
            outcome = self.process_queued(waiting)
            self.assertEqual((outcome["state"], outcome["turn_id"]), ("submitted", "confirmed"))
            self.assertFalse(list(self.records.calls()))
            offline = self.send(key="released")
            engine.wait(self.records, [offline["call_id"]])
            self.assertEqual(self.status(offline)["state"], "completed")
            self.assertEqual([c.args[0] for c in rpc.request.call_args_list], ["thread/read", "thread/read", "turn/start", "thread/read"])
            for call in rpc.request.call_args_list:
                if call.args[0] == "thread/read":
                    self.assertEqual(call.args[1], {"threadId": THREAD, "includeTurns": False})

    def test_queue_uses_the_restored_owner_socket_after_a_runner_failed_to_acquire_the_writer(self):
        self.provider("resume-busy")
        first = self.send()
        engine.wait(self.records, [first["call_id"]])
        self.assertEqual(self.status(first)["state"], "queued")
        with patch("autoswarm.hosts.local_codex_endpoint", return_value="unix:///restored.sock"), patch("autoswarm.hosts.RPC") as client:
            rpc = client.return_value.__enter__.return_value
            rpc.request.side_effect = [{"thread": {"id": THREAD, "cwd": str(self.workspace), "status": {"type": "idle"}}},
                                       {"turn": {"id": "owner-confirmed"}}]
            delivered = self.process_queued(first)
            self.assertEqual((delivered["state"], delivered["turn_id"]), ("submitted", "owner-confirmed"))
            self.assertEqual(self.send(), delivered)
            self.assertEqual([c.args[0] for c in rpc.request.call_args_list], ["thread/read", "turn/start"])
        self.assertEqual(len(list(self.records.calls())), 1)
