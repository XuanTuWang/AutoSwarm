"""Human-selected Codex threads use their existing identities, queues and writer locks."""
import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from autoswarm import engine, messages, platform
from autoswarm.desk import control
from autoswarm.native import Native, Output
from autoswarm.records import Records, SwarmError, read_json, write_json

try:
    from autoswarm_test_support import cleanup_temporary
except ImportError:
    from tests.autoswarm_test_support import cleanup_temporary


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/provider.py"
THREAD = "00000000-0000-4000-8000-000000000123"


class CodexContinueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name).resolve()
        self.records = Records(self.workspace / "autoswarm")
        self.trace = self.workspace / "trace.jsonl"
        env = {k: v for k, v in os.environ.items() if not k.startswith("AUTOSWARM_") and k != "CODEX_THREAD_ID"}
        env["CODEX_HOME"] = str(self.workspace / "codex")
        self.env = patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.controller = control.initialize(self.records)["controller_id"]
        self.provider()
        lookup = patch("autoswarm.desk.codex_threads.require_thread", return_value={"id": THREAD, "workspace": str(self.workspace)})
        self.require = lookup.start()
        self.addCleanup(lookup.stop)

    def tearDown(self):
        calls = [t["call_id"] for _, t in self.records.calls()]
        for cid in calls:
            engine.cancel(self.records, cid)
        deadline = time.monotonic() + 10
        while any(platform.running(read_json(self.records.call(cid) / "handle.json")) for cid in calls) and time.monotonic() < deadline:
            time.sleep(.01)
        cleanup_temporary(self.temp, deadline)
        self.env.stop()

    def provider(self, *args):
        write_json(self.records.home / "config.json", {"providers": {"codex": {"command": [
            sys.executable, str(FIXTURE), "codex", "--selection-trace=" + str(self.trace), *args]}}})

    def send(self, prompt="continue the selected thread"):
        return control.continue_codex(self.records, self.controller, str(self.workspace), THREAD, prompt)

    def rpc(self):
        return [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]

    def stored_host(self, **binding):
        agent_id = "main_" + "e" * 32
        write_json(messages.agent_path(self.records, agent_id) / "agent.json", {"agent_id": agent_id, "owner_id": None,
                   "call_id": None, "parent": {"host": "codex", "session_id": THREAD, **binding}})
        return agent_id

    def test_unbound_continues_exact_thread_and_next_input_uses_same_agent(self):
        first = self.send()
        result = engine.wait(self.records, [first["call_id"]])[0]
        self.assertEqual(result["native_session_id"], THREAD)
        self.assertEqual(result["content"], "continue the selected thread|session=" + THREAD)
        second = self.send("a later message")
        self.assertEqual(first["agent_id"], second["agent_id"])
        latest = messages.agent(self.records, first["agent_id"])["call_id"]
        self.assertIn("a later message", engine.wait(self.records, [latest])[0]["content"])
        receipt = messages.inspect(self.records, second["message_id"])["delivery"]
        self.assertEqual((receipt["state"], receipt["turn_id"]), ("submitted", "native-turn"))
        requests = self.rpc()
        self.assertNotIn("thread/start", [r.get("method") for r in requests])
        for r in requests:
            if r.get("method") == "thread/resume":
                self.assertEqual(r["params"], {"threadId": THREAD, "cwd": str(self.workspace)})

    def test_native_writer_rejects_once_and_manual_retry_gets_a_new_call_receipt(self):
        self.provider("resume-busy")
        first = self.send()
        result = engine.wait(self.records, [first["call_id"]])[0]
        self.assertEqual(result["error_code"], "native_session_busy")
        second = self.send("try again")
        self.assertNotEqual(first["call_id"], second["call_id"])
        self.assertEqual(first["agent_id"], second["agent_id"])
        self.assertEqual(engine.wait(self.records, [second["call_id"]])[0]["error_code"], "native_session_busy")
        self.assertEqual(len(list(self.records.calls())), 2)
        self.assertNotIn("turn/start", [r.get("method") for r in self.rpc()])

    def test_running_managed_thread_queues_second_message_and_preserves_both_turns(self):
        gate = self.workspace / "release"
        first = self.send(f"gate:{gate}\nfirst")
        try:
            second = self.send("second")
            self.assertEqual(second["state"], "queued")
            self.assertEqual(second["agent_id"], first["agent_id"])
            self.assertEqual(len(list(self.records.calls())), 1)
        finally:
            gate.touch()
        self.assertIn("second", engine.wait(self.records, [first["call_id"]])[0]["content"])
        self.assertEqual(messages.inspect(self.records, second["message_id"])["delivery"]["turn_id"], "native-turn")

    def test_concurrent_selections_create_one_managed_agent(self):
        gate = self.workspace / "release"
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(self.send, [f"gate:{gate}\nfirst", f"gate:{gate}\nsecond"]))
            self.assertEqual(len({item["agent_id"] for item in results}), 1)
            self.assertEqual(sum("call_id" in item for item in results), 1)
            self.assertEqual(sum("message_id" in item for item in results), 1)
        finally:
            gate.touch()
        call = next(r["call_id"] for r in results if "call_id" in r)
        self.assertEqual(engine.wait(self.records, [call])[0]["outcome"], "completed")

    def test_mismatched_native_resume_id_never_receives_prompt(self):
        task = {"provider": "codex", "native_session_id": THREAD, "call_id": "call_" + "a" * 32,
                "workspace": str(self.workspace)}
        native = Native(self.records, task, None, Output(session_id=THREAD), lambda _: None)
        with patch.object(native, "send"), patch.object(native, "request") as request:
            native.start()
            request.call_args.args[2]({})
            self.assertEqual(request.call_args.args[0], "thread/resume")
            with self.assertRaises(SwarmError) as mismatch:
                request.call_args.args[2]({"thread": {"id": "a-different-thread"}})
            self.assertEqual(mismatch.exception.code, "native_session_mismatch")
            self.assertEqual([call.args[0] for call in request.call_args_list], ["initialize", "thread/resume"])

    def test_message_is_submitted_only_after_the_native_turn_acknowledgement(self):
        agent_id = self.stored_host()
        sent = messages.send(self.records, agent_id, "human text", sender=self.controller, kind="user_message", internal=True)
        task = {"provider": "codex", "native_session_id": THREAD, "call_id": "call_" + "a" * 32,
                "workspace": str(self.workspace), "agent_id": agent_id, "message_only": True, "prompt": "follow up"}
        native = Native(self.records, task, None, Output(session_id=THREAD), lambda _: None)
        with patch.object(native, "send"), patch.object(native, "request") as request:
            native.start()
            request.call_args.args[2]({})
            request.call_args.args[2]({"thread": {"id": THREAD}})
            self.assertEqual(request.call_args.args[0], "turn/start")
            self.assertEqual(messages.inspect(self.records, sent["message_id"])["delivery"]["state"], "queued")
            request.call_args.args[2]({"turn": {"id": "acknowledged-turn"}})
        delivery = messages.inspect(self.records, sent["message_id"])["delivery"]
        self.assertEqual((delivery["state"], delivery["turn_id"]), ("submitted", "acknowledged-turn"))

    def test_known_host_without_endpoint_resumes_exact_thread_if_local_history_is_unavailable(self):
        agent = self.stored_host()
        sent = self.send()
        self.assertEqual(sent["agent_id"], agent)
        latest = messages.agent(self.records, agent)["call_id"]
        self.assertEqual(engine.wait(self.records, [latest])[0]["native_session_id"], THREAD)

    def test_original_endpoint_keeps_after_turn_message_queued_while_native_owner_is_busy(self):
        agent = self.stored_host(endpoint="unix:///fixture.sock", workspace=str(self.workspace))
        with patch("autoswarm.hosts.RPC") as client:
            rpc = client.return_value.__enter__.return_value
            rpc.request.side_effect = [{"thread": {"id": THREAD}}, {"thread": {"id": THREAD, "status": {"type": "active"}}}]
            sent = self.send()
        client.assert_called_once()
        self.assertEqual(client.call_args.args[0], "unix:///fixture.sock")
        self.assertEqual([call.args[0] for call in rpc.request.call_args_list], ["thread/resume", "thread/read"])
        self.assertEqual((sent["state"], sent["agent_id"]), ("queued", agent))
        self.assertEqual(sent["delivery"]["error_code"], "native_turn_active")
        self.assertFalse(list(self.records.calls()))

    def test_workspace_mismatch_and_foreign_managed_thread_do_not_start_calls(self):
        agent = self.stored_host(workspace=str(self.workspace / "other"))
        with self.assertRaises(SwarmError) as mismatch:
            self.send()
        self.assertEqual(mismatch.exception.code, "codex_binding_mismatch")
        path = messages.agent_path(self.records, agent) / "agent.json"
        value = read_json(path)
        value["parent"]["workspace"] = str(self.workspace)
        value["owner_id"] = "call_" + "a" * 32
        write_json(path, value)
        with self.assertRaises(SwarmError) as owned:
            self.send()
        self.assertEqual(owned.exception.code, "codex_thread_owned")
        self.assertFalse(list(self.records.calls()))

    def test_original_endpoint_with_a_lost_ack_does_not_resend_on_refresh(self):
        agent = self.stored_host(endpoint="unix:///fixture.sock", workspace=str(self.workspace))
        with patch("autoswarm.hosts.RPC") as client:
            rpc = client.return_value.__enter__.return_value
            rpc.request.side_effect = [{"thread": {"id": THREAD}}, {"thread": {"id": THREAD, "status": {"type": "idle"}}},
                                       ConnectionResetError("Lost turn acknowledgement")]
            sent = self.send()
            control._external(self.records, messages.agent(self.records, agent))
            self.assertEqual([call.args[0] for call in rpc.request.call_args_list], ["thread/resume", "thread/read", "turn/start"])
        self.assertEqual(sent["state"], "needs_attention")
        self.assertEqual(sent["delivery"]["error_code"], "native_delivery_uncertain")
        self.assertFalse(messages.pending(self.records, agent))

    def test_unrelated_stale_agent_does_not_block_selection_and_only_known_errors_are_exposed(self):
        agent = "call_" + "a" * 32
        write_json(messages.agent_path(self.records, agent) / "agent.json", {"agent_id": agent, "call_id": agent})
        info = {"agent_id": agent, "call_id": agent, "state": "returned",
                "result": {"outcome": "failed", "error_code": "native_session_busy", "error": "private provider detail"}}
        with patch.object(engine, "start_call", return_value=info):
            self.assertEqual(self.send(), {"thread_id": THREAD, "agent_id": agent, "call_id": agent, "state": "returned",
                                          "outcome": "failed", "error_code": "native_session_busy"})
            info["result"]["error_code"] = "unknown_provider_error"
            self.assertNotIn("error_code", self.send())

    def test_agent_cannot_open_human_path_and_archived_or_moved_thread_is_rejected(self):
        with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": "call_" + "b" * 32}):
            with self.assertRaises(SwarmError) as ctx:
                self.send()
        self.assertEqual(ctx.exception.code, "desk_context_conflict")
        self.require.assert_not_called()
        self.require.side_effect = SwarmError("codex_thread_unavailable", "No longer visible")
        with self.assertRaises(SwarmError) as missing:
            self.send()
        self.assertEqual(missing.exception.code, "codex_thread_unavailable")
        self.assertFalse(list(self.records.calls()))
