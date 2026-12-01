"""Queue only native follow-ups known not to have reached Claude or DSH."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from autoswarm import handoff, managed_handoff, native_handoff_threads
from autoswarm.records import Records, read_json, write_json


PEER = """
import json
import sys
from pathlib import Path

root = Path.cwd()
thread = "d4f41fe9-92b8-481d-8192-9e16f2798712"
def emit(value):
    print(json.dumps(value), flush=True)
def record(name):
    with (root / "wire").open("a", encoding="utf-8") as stream:
        stream.write(name + "\\n")
if "agents" in sys.argv:
    row = {"sessionId": thread, "cwd": str(root), "name": "Review"}
    row.update({"kind":"interactive", "pid":1234, "status":"idle"} if (root/"held").exists()
               else {"kind":"background", "state":"done"})
    emit([row])
    sys.exit()
if "-p" in sys.argv:
    assert "--resume=" + thread in sys.argv
    assert not (root/"held").exists()
    for line in sys.stdin:
        event = json.loads(line)
        if event["type"] == "control_request":
            emit({"type":"control_response", "response":{"subtype":"success","request_id":event["request_id"],"response":{}}})
        elif event["type"] == "user":
            assert "follow-up" in str(event["message"]["content"])
            record("prompt")
            emit({"type":"system","subtype":"init","session_id":thread})
            emit({"type":"result","session_id":thread,"result":"finished","is_error":False})
    sys.exit()
for line in sys.stdin:
    req = json.loads(line)
    method = req["method"]
    if method == "initialize":
        result = {"protocolVersion":1,"agentCapabilities":{"sessionCapabilities":{"list":{},"resume":{}}}}
    elif method == "session/list":
        result = {"sessions":[{"sessionId":thread,"cwd":str(root),"title":"Review"}]}
    elif method == "session/resume":
        assert req["params"]["sessionId"] == thread
        record("resume")
        if (root/"held").exists():
            emit({"id":req["id"], "error":{"code":-32603,"message":"Internal error"}})
            continue
        result = {"sessionId":thread}
    elif method == "session/prompt":
        assert req["params"]["sessionId"] == thread and "follow-up" in req["params"]["prompt"][0]["text"]
        record("prompt")
        if (root/"uncertain").exists():
            emit({"id":req["id"], "error":{"code":-32603,"message":"Internal error"}})
            continue
        result = {"stopReason":"end_turn"}
    else:
        raise AssertionError(method)
    emit({"id":req["id"],"result":result})
"""


class NativeHandoffQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.records = Records(self.root / "records")
        self.target = "d4f41fe9-92b8-481d-8192-9e16f2798712"
        peer = self.root / "peer.py"
        peer.write_text(PEER, encoding="utf-8")
        write_json(self.records.home / "config.json", {"providers": {
            p: {"command": [sys.executable, str(peer)]} for p in ("dsh", "claude-code")}})
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AUTOSWARM_", "DSH_", "CLAUDE", "CODEX_"))}
        env.update(AUTOSWARM_HOME=str(self.records.home), HOME=str(self.root), CLAUDE_CONFIG_DIR=str(self.root / ".claude"),
                   PYTHONPATH=str(Path(handoff.__file__).resolve().parents[1]))
        context = patch.dict(os.environ, env, clear=True)
        context.start()
        self.addCleanup(context.stop)

    def external_send(self, provider):
        client = ("import json,sys; from autoswarm import managed_handoff; from autoswarm.records import Records; "
                  "print(json.dumps(managed_handoff.send(Records(),sys.argv[1],sys.argv[2],'follow-up',"
                  "provider=sys.argv[3],request_id='same-request')))")
        output = subprocess.check_output([sys.executable, "-c", client, str(self.root), self.target, provider],
                                         text=True, timeout=20)
        return json.loads(output)

    def wait(self, check):
        end = time.monotonic() + 20
        while not check():
            self.assertLess(time.monotonic(), end, "The retained handoff did not reach the expected state")
            time.sleep(.05)

    def receipt_path(self, sent):
        return next((self.records.home / "managed-handoffs").glob("*/" + sent["receipt_id"] + ".json"))

    def check_detached_handoff(self, provider, reason):
        held = self.root / "held"
        held.touch()
        sent = self.external_send(provider)
        path = self.receipt_path(sent)
        def queued():
            return managed_handoff.status(self.records, sent["receipt_id"], workspace=self.root, provider=provider)["delivery"]
        self.wait(lambda: queued() == {"state":"queued", "continued":False, "error_code":reason})
        self.assertEqual(self.external_send(provider)["receipt_id"], sent["receipt_id"])
        self.assertNotIn("prompt", (self.root / "wire").read_text() if (self.root / "wire").exists() else "")
        held.unlink()
        self.wait(lambda: read_json(path)["state"] == "completed")
        self.assertNotIn("prompt", read_json(path))
        self.assertEqual(self.external_send(provider)["state"], "completed")
        self.assertEqual((self.root / "wire").read_text().splitlines().count("prompt"), 1)

    def test_dsh_retries_explicit_resume_rejection_after_sender_exits(self):
        self.check_detached_handoff("dsh", "native_resume_rejected_before_prompt")

    def test_claude_waits_even_when_original_terminal_is_idle(self):
        self.check_detached_handoff("claude-code", "native_session_busy")

    def test_dsh_does_not_retry_identical_rpc_error_from_prompt(self):
        (self.root / "uncertain").touch()
        sent = self.external_send("dsh")
        path = self.receipt_path(sent)
        self.wait(lambda: read_json(path)["state"] == "unknown" and "call_id" in read_json(path))
        self.assertEqual(self.external_send("dsh")["state"], "unknown")
        self.assertFalse(managed_handoff.native_queue_step(self.records, path))
        self.assertEqual((self.root / "wire").read_text().splitlines(), ["resume", "prompt"])

    def test_distinct_followups_keep_order_and_check_the_adopted_claude_terminal_again(self):
        held = self.root / "held"
        def send(key):
            return managed_handoff.send(self.records, self.root, self.target, "follow-up " + key,
                                        provider="claude-code", request_id=key)
        with patch("autoswarm.handoff_queue.start"):
            held.touch()
            first, second = send("first"), send("second")
            first_path, second_path = self.receipt_path(first), self.receipt_path(second)
            self.assertEqual(second["delivery"]["error_code"], "handoff_waiting")
            held.unlink()
            self.assertTrue(managed_handoff.native_queue_step(self.records, second_path))
            self.assertFalse((self.root / "wire").exists())
            self.assertTrue(managed_handoff.native_queue_step(self.records, first_path))
            self.wait(lambda: not managed_handoff.native_queue_step(self.records, first_path))
            self.assertEqual(read_json(first_path)["state"], "completed")
            held.touch()  # Its original terminal is open again after the first retained call finished.
            self.assertTrue(managed_handoff.native_queue_step(self.records, second_path))
            self.assertEqual(read_json(second_path)["error_code"], "native_session_busy")
            third = send("third")
            self.assertNotIn("message_id", third)
            self.assertEqual(third["delivery"]["error_code"], "handoff_waiting")
            self.assertEqual((self.root / "wire").read_text().splitlines(), ["prompt"])
            held.unlink()
            self.assertTrue(managed_handoff.native_queue_step(self.records, second_path))
            self.wait(lambda: not managed_handoff.native_queue_step(self.records, second_path))
            third_path = self.receipt_path(third)
            self.assertTrue(managed_handoff.native_queue_step(self.records, third_path))
            self.wait(lambda: not managed_handoff.native_queue_step(self.records, third_path))
            self.assertEqual(read_json(first_path)["agent_id"], read_json(third_path)["agent_id"])
            self.assertEqual((self.root / "wire").read_text().splitlines(), ["prompt"] * 3)

    def test_expired_claimed_and_exhausted_requests_stay_unsent(self):
        (self.root / "held").touch()
        with patch("autoswarm.handoff_queue.start"):
            first = managed_handoff.send(self.records, self.root, self.target, "follow-up", provider="claude-code", request_id="1")
            path = self.receipt_path(first)
            entry = read_json(path)
            write_json(path, {**entry, "expires_at":0})
            self.assertFalse(managed_handoff.native_queue_step(self.records, path))
            self.assertEqual(read_json(path)["state"], "expired")
            write_json(path, entry)
            with patch.object(managed_handoff, "_bindings", return_value=({self.target:{"another-owner"}}, {})), \
                    patch.object(native_handoff_threads, "dispatch") as dispatch:
                self.assertFalse(managed_handoff.native_queue_step(self.records, path))
                dispatch.assert_not_called()
            self.assertEqual(read_json(path)["error_code"], "peer_not_allowed")
            sent = managed_handoff.send(self.records, self.root, self.target, "follow-up", provider="dsh", request_id="2")
            path = self.receipt_path(sent)
            self.wait(lambda: (self.records.call(sent["call_id"]) / "result.json").is_file())
            self.assertEqual(read_json(self.records.call(sent["call_id"]) / "result.json")["diagnostics"]["phase"], "session")
            with patch.object(managed_handoff, "MAX_RESUME_REJECTIONS", 1):
                self.assertFalse(managed_handoff.native_queue_step(self.records, path))
            self.assertEqual(read_json(path)["state"], "not_sent")
            self.assertEqual(read_json(path)["error_code"], "native_resume_retry_limit")
            self.assertNotIn("prompt", read_json(path))

    def test_connector_initialization_and_status_do_not_deliver_unapproved_legacy_work(self):
        from autoswarm import claude_handoff

        def connect():
            client = claude_handoff.Connection(self.records, [self.root])
            client.reply({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-11-25"}})
            client.reply({"jsonrpc": "2.0", "method": "notifications/initialized"})
            return client

        held = self.root / "held"
        held.touch()
        with patch("autoswarm.handoff_queue.start"):
            sent = managed_handoff.send(self.records, self.root, self.target, "follow-up",
                                        provider="claude-code", request_id="legacy")
        held.unlink()
        path = self.receipt_path(sent)
        with patch("autoswarm.handoff_queue.start") as start:
            client = connect()
            result = client.reply({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                   "params": {"name": "handoff_status", "arguments": {
                                       "project": str(self.root), "provider": "claude-code", "receipt_id": sent["receipt_id"]}}})
            self.assertEqual(result["result"]["structuredContent"]["delivery"]["state"], "queued")
            start.assert_not_called()
            self.assertNotIn("user_approved", read_json(path))
            managed_handoff.send(self.records, self.root, self.target, "follow-up",
                                 provider="claude-code", request_id="legacy", user_approved=True)
        self.assertIs(read_json(path)["user_approved"], True)
        connect()
        self.wait(lambda: read_json(path)["state"] == "completed")
        self.assertEqual((self.root / "wire").read_text().splitlines().count("prompt"), 1)

    def test_restart_only_rearms_native_receipts_for_its_sender_and_workspace(self):
        source, _ = handoff._source(self.records, str(self.root))
        foreign = "main_" + "0" * 32
        receipt = "handoff_" + "a" * 32
        for i, (is_native, scope, state, owner) in enumerate([
                (True, str(self.root), "queued", source["agent_id"]),
                (True, str(self.root), "unknown", source["agent_id"]),
                (False, str(self.root), "queued", source["agent_id"]),
                (True, str(self.root.parent), "pending", source["agent_id"]),
                (True, str(self.root), "queued", foreign)]):
            key = receipt if i == 0 else "handoff_" + str(i) * 32
            write_json(self.records.home / "managed-handoffs" / owner / (key + ".json"), {
                "receipt_id":key, "native_queue":is_native, "workspace":scope, "state":state})
        with patch("autoswarm.handoff_queue.start") as start:
            handoff.recover(self.records, str(self.root))
        start.assert_called_once_with(self.records, source["agent_id"], receipt, "managed-handoffs")
