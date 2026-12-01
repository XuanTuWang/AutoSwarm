"""A blocked handoff survives its sending process and never replays an uncertain turn."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from autoswarm import handoff, handoff_queue, platform
from autoswarm.records import Records, SwarmError, read_json, write_json


PEER = """
import json, os, sys
from pathlib import Path
root = Path(os.environ["HANDOFF_FIXTURE"])
thread = "00000000-0000-4000-8000-000000000123"
def emit(value):
    print(json.dumps(value), flush=True)
for line in sys.stdin:
    r = json.loads(line)
    name = r["method"]
    if name == "initialize":
        emit({"id":r["id"], "result":{"userAgent":"autoswarm/0.171.0 (test)"}})
    elif name == "thread/list":
        assert r["params"]["currentAccountOnly"] and not r["params"]["archived"]
        emit({"id":r["id"],"result":{"data":[{"id":thread,"name":"Project","cwd":str(root),"updatedAt":1}],"nextCursor":None}})
    elif name == "thread/resume":
        assert r["params"]["threadId"] == thread
        if (root / "held").exists():
            emit({"id":r["id"],"error":{"code":-32600,"message":"thread already has an active writer"}})
        else:
            emit({"id":r["id"],"result":{"thread":{"id":thread,"cwd":str(root)}}})
    elif name == "turn/start":
        assert r["params"]["threadId"] == thread
        with (root / "turns").open("a", encoding="utf-8") as stream:
            stream.write(r["params"]["input"][0]["text"]+"\\n")
        emit({"id":r["id"],"result":{"turn":{"id":"confirmed"}}})
        emit({"method":"turn/completed","params":{"threadId":thread,"turn":{"id":"confirmed","status":"completed"}}})
    elif name != "initialized":
        raise AssertionError(name)
"""


class HandoffQueueTests(unittest.TestCase):
    def test_writer_releases_after_sender_exit_then_one_turn_is_delivered(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            records = Records(root / "records")
            fixture = root / "peer.py"
            fixture.write_text(PEER, encoding="utf-8")
            write_json(records.home / "config.json", {"providers": {"codex": {"command": [sys.executable, str(fixture)]}}})
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("AUTOSWARM_") and k not in {"CLAUDE_SESSION_ID", "CODEX_THREAD_ID"}}
            env.update(HANDOFF_FIXTURE=str(root), CODEX_HOME=str(root / "isolated-codex"), AUTOSWARM_HOME=str(records.home),
                       PYTHONPATH=str(Path(handoff.__file__).resolve().parents[1]))
            script = ('from autoswarm import handoff; from autoswarm.records import Records; import json,os; '
                      'print(json.dumps(handoff.send(Records(),os.environ["HANDOFF_FIXTURE"],'
                      '"00000000-0000-4000-8000-000000000123","deliver exactly once",request_id="transaction-1")))')
            gate = root / "held"
            gate.touch()
            sent = json.loads(subprocess.check_output([sys.executable, "-c", script], env=env, text=True, timeout=20))
            with patch.dict(os.environ, env, clear=True):
                until = time.monotonic() + 20
                while handoff.status(records, sent["receipt_id"], workspace=root)["state"] != "queued":
                    self.assertLess(time.monotonic(), until, "The native writer was not reported as queued")
                    time.sleep(.05)
                repeated = json.loads(subprocess.check_output([sys.executable, "-c", script], env=env, text=True, timeout=20))
                self.assertEqual(repeated["receipt_id"], sent["receipt_id"])
                self.assertFalse((root / "turns").exists())
                gate.unlink()  # No live client or Desk remains to send the message.
                until = time.monotonic() + 30
                while handoff.status(records, sent["receipt_id"], workspace=root)["state"] != "completed":
                    self.assertLess(time.monotonic(), until, "The independent queue worker did not deliver the turn")
                    time.sleep(.1)
                final = json.loads(subprocess.check_output([sys.executable, "-c", script], env=env, text=True, timeout=20))
                self.assertEqual(final["state"], "completed")
                self.assertEqual((root / "turns").read_text().count("deliver exactly once"), 1)
                receipt = next((records.home / "handoffs").glob("*/" + sent["receipt_id"] + ".json"))
                while read_json(receipt)["state"] not in {"submitted", "completed"}:
                    self.assertLess(time.monotonic(), until, "The worker did not persist its final receipt")
                    time.sleep(.05)
                while True:
                    try:
                        with platform.session_lease(receipt.with_suffix(".worker.lock")):
                            break  # On Windows the entry cannot be removed while the worker still holds its lock.
                    except SwarmError as error:
                        self.assertEqual(error.code, "session_busy")
                        self.assertLess(time.monotonic(), until, "The queue worker did not exit")
                        time.sleep(.05)

    def test_service_restart_rearms_only_queued_or_pending_entries_for_its_own_project(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            workspace = Path(temporary).resolve()
            records = Records(workspace / "state")
            sender, _ = handoff._source(records, str(workspace))
            owner = sender["agent_id"]
            for index, state in enumerate(["pending", "queued", "unknown", "submitted"]):
                receipt = "handoff_" + str(index) * 32
                write_json(records.home / "handoffs" / owner / (receipt + ".json"),
                           {"workspace": str(workspace), "receipt_id": receipt, "state": state})
            wrong = workspace / "other"
            wrong.mkdir()
            with patch("autoswarm.handoff_queue.start") as start:
                handoff.recover(records, wrong)
                start.assert_not_called()
                handoff.recover(records, workspace)
            self.assertEqual({c.args[2] for c in start.call_args_list}, {"handoff_" + digit * 32 for digit in ("0", "1")})

    def test_expiry_visibility_change_and_uncertain_ack_stop_an_attempt(self):
        with tempfile.TemporaryDirectory() as temporary:
            records = Records(Path(temporary) / "state")
            path = records.home / "receipt.json"
            entry = {"state": "queued", "prompt": "private task", "thread_id": "exact", "expires_at": 0}
            write_json(path, entry)
            with patch.object(handoff, "_selected") as selection:
                self.assertFalse(handoff_queue._step(records, path))
                selection.assert_not_called()
            self.assertEqual(read_json(path)["state"], "expired")
            self.assertNotIn("prompt", read_json(path))
            entry["expires_at"] = time.time() + 60
            write_json(path, entry)
            with patch.object(handoff, "_selected", side_effect=SwarmError("codex_thread_not_found", "gone")):
                self.assertFalse(handoff_queue._step(records, path))
                self.assertEqual(read_json(path)["state"], "not_sent")
            write_json(path, {**entry, "state": "unknown"})
            with patch.object(handoff, "_attempt") as attempt:
                self.assertFalse(handoff_queue._step(records, path))
                attempt.assert_not_called()
