"""Route by the topic of the actual caller, including a reply from the child."""
import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from autoswarm import conversation_topics as topics
from autoswarm import engine, handoff, handoff_queue, messages, topic_routes as routes
from autoswarm.records import Records, SwarmError, read_json, write_json


class TopicRouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.workspace = root / "project"
        self.workspace.mkdir()
        self.records = Records(root / "state")
        self.host = {"host": "codex", "session_id": "original", "workspace": str(self.workspace),
                     "endpoint": "unix:///fixture.sock"}
        env = {k: v for k, v in os.environ.items() if not k.startswith("AUTOSWARM_")
               and k not in {"CLAUDE_SESSION_ID", "CODEX_THREAD_ID"}}
        env.update(CODEX_HOME=str(root / "codex"), AUTOSWARM_PARENT=json.dumps(self.host))
        self.use(patch.dict(os.environ, env, clear=True))
        self.confirm = self.use(patch.object(routes.project_consent, "confirm"))
        fixture = Path(__file__).resolve().parent / "fixtures/provider.py"
        write_json(self.records.home / "config.json", {"providers": {
            key: {"command": [sys.executable, str(fixture), key]} for key in ("dsh", "codex", "hermes")}})
        self.topic = topics.begin(self.records, self.workspace, "Report", request_id="begin")
        self.confirm.reset_mock()

    def use(self, context):
        value = context.start()
        self.addCleanup(context.stop)
        return value

    def send(self, provider="dsh", text="Read the table.", key="first", context=None):
        return routes.route(self.records, self.workspace, provider, text, request_id=key, context=context)

    def status(self, key="first"):
        return routes.status(self.records, self.workspace, key)

    def finish(self, creation):
        engine.wait(self.records, [creation["call_id"]], mark_received=False, include_inbox=False)
        return self.status(creation["request_id"])

    def test_concurrent_retries_create_once_preserve_explicit_context_and_follow_existing_native(self):
        with ThreadPoolExecutor(2) as pool:
            calls = list(pool.map(lambda _: self.send(context="Use column B."), range(2)))
        self.assertEqual(calls[0]["call_id"], calls[1]["call_id"])
        first = self.finish(calls[0])
        self.assertEqual((first["state"], first["thread_id"]), ("completed", "fixture-session"))
        self.assertEqual(self.confirm.call_count, 1)
        requested = self.confirm.call_args.kwargs
        self.assertEqual(requested["prompt"], "Context:\nUse column B.\n\nTask:\nRead the table.")
        _, task = self.records.require(first["call_id"])
        self.assertEqual(task["prompt"], requested["prompt"])
        self.assertEqual(task["attachments"], [])
        self.assertFalse(task["delegate_approvals"])
        again = self.send(text="Read the next column.", key="again")
        self.assertEqual((again["action"], again["thread_id"]), ("send_topic", "fixture-session"))
        end = time.monotonic() + 12
        while time.monotonic() < end and self.status("again")["state"] != "completed":
            time.sleep(0.03)
        final = self.status("again")
        self.assertEqual(final["state"], "completed")
        self.assertEqual(self.send(text="Read the next column.", key="again")["delivery_id"], final["delivery_id"])
        self.assertEqual(self.confirm.call_count, 2)
        self.assertNotIn("prompt", final)
        self.assertEqual(len(list(self.records.calls())), 2)
        with self.assertRaises(SwarmError) as error:
            self.send(text="changed", key="again")
        self.assertEqual(error.exception.code, "project_request_conflict")

    def test_child_replies_to_original_busy_codex_without_changing_its_owner(self):
        first = self.send()
        # Child may be the first process to observe the assigned native ID.
        engine.wait(self.records, [first["call_id"]], include_inbox=False, mark_received=False)
        lookup = {"id": "original", "workspace": str(self.workspace)}
        with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": first["call_id"]}), \
                patch("autoswarm.desk.codex_threads.require_thread", return_value=lookup), \
                patch("autoswarm.hosts.RPC") as client, patch.object(handoff_queue, "start"):
            rpc = client.return_value.__enter__.return_value
            def respond(method, params):
                if method == "thread/resume":
                    return {"thread": {"id": params["threadId"]}}
                if method == "thread/read":
                    return {"thread": {**lookup, "cwd": str(self.workspace), "status": {"type": activity[0]}}}
                if method == "turn/start":
                    return {"turn": {"id": "reply-turn"}}
                self.fail(method)
            activity = ["active"]
            rpc.request.side_effect = respond
            with self.assertRaises(SwarmError) as ordinary:
                handoff.send(self.records, self.workspace, "original", "ordinary", request_id="ordinary")
            self.assertEqual(ordinary.exception.code, "peer_not_allowed")
            waiting = self.send("codex", "Column B checked.", "reply")
            self.assertEqual(waiting["state"], "queued")
            self.assertEqual(waiting["topic_id"], self.topic["topic_id"])
            self.assertEqual(waiting["thread_id"], "original")
            path = self.records.home / "handoffs" / first["call_id"] / (waiting["delivery_id"] + ".json")
            activity[0] = "idle"
            handoff_queue._step(self.records, path)
            sent = self.status("reply")
            self.assertEqual((sent["state"], sent["turn_id"]), ("submitted", "reply-turn"))
            self.assertEqual(self.send("codex", "Column B checked.", "reply"), sent)
            starts = [arg.args[1] for arg in rpc.request.call_args_list if arg.args[0] == "turn/start"]
            self.assertEqual(len(starts), 1)
            self.assertEqual(starts[0]["threadId"], "original")
            self.assertIn("Column B checked.", starts[0]["input"][0]["text"])
            self.assertNotIn("turn/steer", [arg.args[0] for arg in rpc.request.call_args_list])
        parent = messages.agent(self.records, messages.parent_id(self.host))
        self.assertIsNone(parent.get("call_id"))
        self.assertIsNone(parent.get("owner_id"))
        self.assertEqual(len(list(self.records.calls())), 1)

    def test_native_parent_without_push_gets_readable_mail_and_truthful_receipt(self):
        parent = {"host": "claude-code", "session_id": "other", "workspace": str(self.workspace)}
        with patch.dict(os.environ, {"AUTOSWARM_PARENT": json.dumps(parent)}):
            topic = topics.begin(self.records, self.workspace, "Other", request_id="other-begin")
            first = self.send()
            self.finish(first)
            with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": first["call_id"]}):
                result = self.send("claude-code", "Ready.", "back")
                self.assertEqual((result["state"], result["topic_id"]), ("queued", topic["topic_id"]))
            inbox = messages.receive(self.records, messages.parent_id(parent))
            self.assertEqual([(m["content"], m["from"]) for m in inbox], [("Ready.", first["call_id"])])
            with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": first["call_id"]}):
                self.assertEqual(self.status("back")["state"], "received")

    def test_worker_can_create_its_own_helper_in_same_topic_but_cannot_route_to_an_ungranted_sibling(self):
        first = self.send()
        self.finish(first)
        with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": first["call_id"]}):
            second = self.send("hermes", "Count the entries.", "helper")
            created = self.finish(second)
            self.assertEqual(created["topic_id"], self.topic["topic_id"])
            self.assertEqual(created["provider"], "hermes")
            _, task = self.records.require(second["call_id"])
            self.assertEqual(task["controller_id"], first["call_id"])
            with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": second["call_id"]}):
                current = topics.current(self.records, self.workspace)
                self.assertEqual(current["topic_id"], self.topic["topic_id"])
                self.assertEqual({b["provider"] for b in current["bindings"]}, {"hermes", "dsh"})
                self.confirm.reset_mock()
                with self.assertRaises(SwarmError) as error:
                    self.send("codex", "Unrelated task", "forbidden")
                self.assertEqual(error.exception.code, "topic_target_unavailable")
                self.confirm.assert_not_called()
                with self.assertRaises(SwarmError) as absent:
                    self.status("forbidden")
                self.assertEqual(absent.exception.code, "topic_request_not_found")
        self.assertEqual(len(list(self.records.calls())), 2)

    def test_denied_operations_do_not_launch_and_identical_retry_does_not_prompt_again(self):
        self.confirm.side_effect = SwarmError("consent_denied", "declined")
        for _ in range(2):
            with self.assertRaises(SwarmError) as error:
                self.send()
            self.assertEqual(error.exception.code, "consent_denied")
        self.assertEqual(self.confirm.call_count, 1)
        self.assertEqual(self.status()["state"], "denied")
        self.assertFalse(list(self.records.calls()))
        self.assertIsNone(topics.read_slot(self.records, self.topic["topic_id"], "dsh"))

    def test_uncertain_launch_keeps_slot_and_prevents_second_request_from_starting(self):
        with patch.object(engine, "start_call", side_effect=OSError("connection lost")) as start:
            with self.assertRaises(OSError):
                self.send()
            status = self.status()
            self.assertEqual(status["state"], "unknown")
            self.assertEqual(self.send()["call_id"], status["call_id"])
            with self.assertRaises(SwarmError) as error:
                self.send(key="another")
            self.assertEqual(error.exception.code, "topic_target_pending")
            start.assert_called_once()
        self.assertEqual(self.confirm.call_count, 1)

    def test_codex_project_id_reaches_native_creation_and_is_checked_after_consent_on_continuation(self):
        parent = {"host": "dsh", "session_id": "origin-dsh", "workspace": str(self.workspace)}
        trace = self.records.home / "trace.jsonl"
        config = read_json(self.records.home / "config.json")
        config["providers"]["codex"]["command"].append("--selection-trace=" + str(trace))
        write_json(self.records.home / "config.json", config)
        with patch.dict(os.environ, {"AUTOSWARM_PARENT": json.dumps(parent)}):
            topics.begin(self.records, self.workspace, "Project ID", request_id="named")
            self.confirm.reset_mock()
            checks = []
            with patch.object(routes.codex_projects, "require_project",
                              side_effect=lambda *a: checks.append((self.confirm.call_count, a[-1]))):
                created = routes.route(self.records, self.workspace, "codex", "Start.", request_id="c", project_id="one")
                complete = self.finish(created)
                self.assertEqual((complete["state"], complete["project_id"]), ("completed", "one"))
                self.assertEqual(checks, [(1, "one")])
                self.assertEqual(self.confirm.call_args.kwargs["project_id"], "one")
                events = [json.loads(s) for s in trace.read_text().splitlines()]
                starts = [e["params"] for e in events if e.get("method") == "thread/start"]
                self.assertEqual([item["projectId"] for item in starts], ["one"])
                with self.assertRaises(SwarmError) as error:
                    routes.route(self.records, self.workspace, "codex", "Start.", request_id="c", project_id="two")
                self.assertEqual(error.exception.code, "project_request_conflict")
                with patch.object(routes.codex_threads, "require_thread",
                                  side_effect=SwarmError("codex_thread_not_found", "outside project")) as thread:
                    with self.assertRaises(SwarmError) as error:
                        routes.route(self.records, self.workspace, "codex", "Continue.", request_id="f", project_id="two")
                    self.assertEqual(error.exception.code, "codex_thread_not_found")
                    thread.assert_called_once_with(self.records, str(self.workspace), complete["thread_id"], project_id="two")
                self.assertEqual(checks[-1], (2, "two"))
                self.assertEqual(len(list(self.records.calls())), 1)
        self.confirm.reset_mock()
        with self.assertRaises(SwarmError) as error:
            routes.route(self.records, self.workspace, "dsh", "Read.", request_id="bad", project_id="one")
        self.assertEqual(error.exception.code, "invalid_input")
        self.confirm.assert_not_called()

    def test_changed_project_during_consent_and_anonymous_caller_cannot_send(self):
        def replace(*args, **kwargs):
            self.workspace.rename(self.workspace.with_name("retained"))
            self.workspace.mkdir()
        self.confirm.side_effect = replace
        with self.assertRaises(SwarmError) as error:
            self.send()
        self.assertEqual(error.exception.code, "project_changed")
        with patch.dict(os.environ, {"AUTOSWARM_PARENT": ""}):
            with self.assertRaises(SwarmError) as error:
                self.send()
            self.assertEqual(error.exception.code, "topic_identity_unavailable")
        self.assertEqual(self.confirm.call_count, 1)
        self.assertFalse(list(self.records.calls()))
