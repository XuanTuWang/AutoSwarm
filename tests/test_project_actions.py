import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from autoswarm import engine, messages, project_actions as actions
from autoswarm.providers import BINARIES
from autoswarm.records import Records, SwarmError, read_json, write_json


class ProjectActionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.records = Records(self.root / "records")
        env = {k: v for k, v in os.environ.items() if not k.startswith("AUTOSWARM_")
               and k not in {"CLAUDE_SESSION_ID", "CODEX_THREAD_ID"}}
        env["CODEX_HOME"] = str(self.root / "codex")
        self.enter_patch(patch.dict(os.environ, env, clear=True))
        self.confirm = self.enter_patch(patch.object(actions.project_consent, "confirm"))
        fixture = Path(__file__).parent.resolve() / "fixtures/provider.py"
        write_json(self.records.home / "config.json", {"providers": {
            name: {"command": [sys.executable, str(fixture), name],
                   **({"python": [sys.executable, str(fixture), name]} if name in {"nanobot", "jiuwen"} else {})}
            for name in BINARIES
        }})

    def enter_patch(self, context):
        result = context.start()
        self.addCleanup(context.stop)
        return result

    def project(self, name="my project", request_id="project-1"):
        return actions.create_project(self.records, self.workspace, name, request_id=request_id)

    def thread(self, provider="codex", request_id="thread-1", prompt="A first turn", *, project_id=None):
        return actions.create_thread(self.records, self.workspace, provider, prompt,
                                     title="设计 review", request_id=request_id, project_id=project_id)

    def test_invalid_project_names_and_relative_roots_never_prompt(self):
        for name in (".", "..", "nested/else", "../else", str(self.root), "A\\B", "\0", " "):
            with self.subTest(name=name), self.assertRaises(SwarmError):
                self.project(name)
        for parent in (None, ".", "~/sample"):
            with self.subTest(parent=parent), self.assertRaises(SwarmError):
                actions.create_project(self.records, parent, "sample", request_id="p")
        self.confirm.assert_not_called()

    @unittest.skipUnless(os.mkdir in os.supports_dir_fd, "Requires directory-relative mkdir")
    def test_target_existence_is_checked_only_after_consent(self):
        (self.workspace / "existing").mkdir()
        (self.workspace / "alias").symlink_to(self.root / "missing")
        for name in ("existing", "alias", "absent"):
            self.confirm.side_effect = SwarmError("consent_denied", "denied")
            with self.subTest(name=name), self.assertRaises(SwarmError) as caught:
                self.project(name)
            self.assertEqual(caught.exception.code, "consent_denied")
        self.confirm.side_effect = None
        for name in ("existing", "alias"):
            with self.subTest(name=name), self.assertRaises(SwarmError) as caught:
                self.project(name)
            self.assertEqual(caught.exception.code, "project_exists")

    @unittest.skipUnless(os.mkdir in os.supports_dir_fd, "Requires directory-relative mkdir")
    def test_create_one_directory_for_concurrent_retries_and_reject_key_reuse(self):
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda _: self.project(), range(2))
        self.assertEqual(first, second)
        self.assertEqual(first, {"request_id": "project-1", "workspace": str(self.workspace / "my project"),
                                 "state": "created"})
        self.assertEqual(list((self.workspace / "my project").iterdir()), [])
        self.confirm.assert_called_once_with("create_project", parent=str(self.workspace),
                                             project=str(self.workspace / "my project"))
        with self.assertRaises(SwarmError) as caught:
            self.project("other")
        self.assertEqual(caught.exception.code, "project_request_conflict")
        self.assertFalse((self.workspace / "other").exists())

    @unittest.skipUnless(os.mkdir in os.supports_dir_fd, "Requires directory-relative mkdir")
    def test_replacement_of_approved_directory_cannot_redirect_creation(self):
        moved = self.root / "moved"
        other = self.root / "other"
        other.mkdir()
        def replace(*args, **kwargs):
            self.workspace.rename(moved)
            self.workspace.symlink_to(other, target_is_directory=True)
        self.confirm.side_effect = replace
        with self.assertRaises(SwarmError) as caught:
            self.project()
        self.assertEqual(caught.exception.code, "project_changed")
        self.assertFalse((other / "my project").exists())
        self.assertFalse((moved / "my project").exists())

    def test_approval_refusal_or_unavailability_starts_nothing(self):
        for code in ("consent_denied", "consent_unavailable"):
            self.confirm.side_effect = SwarmError(code, "approval withheld")
            with self.subTest(code=code), self.assertRaises(SwarmError) as caught:
                self.thread()
            self.assertEqual(caught.exception.code, code)
            if os.mkdir in os.supports_dir_fd:
                with self.assertRaises(SwarmError) as caught:
                    self.project()
                self.assertEqual(caught.exception.code, code)
        self.assertFalse((self.workspace / "my project").exists())
        self.assertEqual(list(self.records.calls()), [])

    def test_replaced_workspace_never_receives_first_message(self):
        def replace(*args, **kwargs):
            self.workspace.rename(self.root / "old")
            self.workspace.mkdir()
        self.confirm.side_effect = replace
        with self.assertRaises(SwarmError) as caught:
            self.thread()
        self.assertEqual(caught.exception.code, "project_changed")
        self.assertEqual(list(self.records.calls()), [])

    def test_managed_caller_cannot_create_another_projects_thread_or_sibling_folder(self):
        worker = "call_" + "1" * 32
        owner = "main_" + "2" * 32
        write_json(self.records.call(worker) / "task.json", {"call_id": worker, "agent_id": worker,
                   "provider": "codex", "workspace": str(self.workspace), "controller_id": owner})
        write_json(messages.agent_path(self.records, worker) / "agent.json",
                   {"agent_id": worker, "call_id": worker, "owner_id": owner})
        write_json(self.records.call(worker) / "result.json", {"native_session_id": "worker-session"})
        for env in ({"AUTOSWARM_CALL_ID": worker}, {"CODEX_THREAD_ID": "worker-session"}):
            with patch.dict(os.environ, env):
                for action in (lambda: actions.create_project(self.records, self.root, "sibling", request_id="a"),
                               lambda: self.project("nested"),
                               lambda: actions.create_thread(self.records, self.root, "dsh", "first", request_id="b")):
                    with self.assertRaises(SwarmError) as caught:
                        action()
                    self.assertEqual(caught.exception.code, "handoff_workspace_mismatch")
        binding = {"host": "claude-code", "session_id": "host", "workspace": str(self.workspace)}
        with patch.dict(os.environ, {"AUTOSWARM_PARENT": json.dumps(binding)}):
            with self.assertRaises(SwarmError) as caught:
                self.project("nested")
            self.assertEqual(caught.exception.code, "handoff_workspace_mismatch")
        self.confirm.assert_not_called()

    def test_live_project_binding_narrows_older_host_metadata_without_writing_it(self):
        old_binding = {"host": "codex", "session_id": "bound-later"}
        sender = messages.parent_id(old_binding)
        path = messages.agent_path(self.records, sender) / "agent.json"
        original = {"agent_id": sender, "call_id": None, "owner_id": None, "parent": old_binding}
        write_json(path, original)
        current = {**old_binding, "workspace": str(self.workspace)}
        with patch.dict(os.environ, {"AUTOSWARM_PARENT": json.dumps(current)}):
            _, source = actions.project_scope(self.records, self.workspace)
            self.assertEqual(source["parent"]["workspace"], str(self.workspace))
            with self.assertRaises(SwarmError) as caught:
                self.project("subproject")
        self.assertEqual(caught.exception.code, "handoff_workspace_mismatch")
        self.assertEqual(read_json(path), original)
        self.confirm.assert_not_called()

    def test_each_native_protocol_creates_one_fresh_call_and_reports_its_native_id(self):
        for provider in BINARIES:
            with self.subTest(provider=provider):
                request = "request-" + provider
                with ThreadPoolExecutor(2) as pool:
                    first, second = pool.map(lambda _: self.thread(provider, request), range(2))
                self.assertEqual(first["call_id"], second["call_id"])
                self.confirm.assert_called_once_with("create_thread", project=str(self.workspace), provider=provider,
                                                     title="设计 review", prompt="A first turn")
                self.confirm.reset_mock()
                deadline = time.monotonic() + 10
                while True:
                    result = actions.thread_status(self.records, self.workspace, provider, request)
                    if result["state"] not in {"running", "pending"} or time.monotonic() > deadline:
                        break
                    time.sleep(.03)
                self.assertEqual(result["state"], "completed")
                self.assertEqual(result["thread_id"], "fixture-session")
                self.assertEqual(result["title"], "设计 review")
                self.assertNotIn("A first turn", json.dumps(result))
                _, task = self.records.require(result["call_id"])
                self.assertIsNone(task["native_session_id"])
                self.assertIsNone(task["previous_call"])
                self.assertEqual(task["workspace"], str(self.workspace))
                self.assertEqual(task["prompt"], "A first turn")
                self.assertFalse(task["delegate_approvals"])
                self.assertEqual(read_json(messages.agent_path(self.records, result["call_id"]) / "agent.json")["title"],
                                 "设计 review")
                with self.assertRaises(SwarmError) as caught:
                    self.thread(provider, request, prompt="A different message")
                self.assertEqual(caught.exception.code, "project_request_conflict")
                with patch.dict(os.environ, {"CLAUDE_SESSION_ID": "another-host"}):
                    with self.assertRaises(SwarmError) as caught:
                        actions.thread_status(self.records, self.workspace, provider, request)
                self.assertEqual(caught.exception.code, "project_request_not_found")
        self.assertEqual(len(list(self.records.calls())), len(BINARIES))

    def codex_trace(self, *args):
        path = self.records.home / "config.json"
        config = read_json(path)
        trace = self.root / "wire.jsonl"
        config["providers"]["codex"]["command"] += [f"--selection-trace={trace}", *args]
        write_json(path, config)
        return trace

    def finished(self, request_id="thread-1"):
        deadline = time.monotonic() + 10
        while True:
            result = actions.thread_status(self.records, self.workspace, "codex", request_id)
            if result["state"] not in {"pending", "running"} or time.monotonic() >= deadline:
                return result
            time.sleep(.03)

    def test_project_checked_before_launch_and_id_sent_to_codex(self):
        trace = self.codex_trace()
        snapshots = []
        def check(_records, workspace, project_id):
            snapshots.append((self.confirm.called, workspace, project_id))
        with patch("autoswarm.codex_projects.require_project", side_effect=check):
            self.thread(project_id="selected")
        result = self.finished()
        self.assertEqual(snapshots, [(True, str(self.workspace), "selected")])
        self.confirm.assert_called_once_with("create_thread", project=str(self.workspace), provider="codex",
                                             project_id="selected", title="设计 review", prompt="A first turn")
        self.assertEqual((result["state"], result["project_id"]), ("completed", "selected"))
        wire = [json.loads(line) for line in trace.read_text().splitlines()]
        calls = [event for event in wire if "method" in event]
        self.assertEqual([event["method"] for event in calls],
                         ["initialize", "initialized", "thread/start", "thread/name/set", "turn/start"])
        self.assertTrue(calls[0]["params"]["capabilities"]["experimentalApi"])
        self.assertEqual(calls[2]["params"]["projectId"], "selected")
        self.assertEqual(calls[3]["params"], {"name": "设计 review", "threadId": result["thread_id"]})
        with self.assertRaises(SwarmError) as caught:
            self.thread(project_id="other")
        self.assertEqual(caught.exception.code, "project_request_conflict")

    def test_unverified_project_cannot_receive_a_first_message(self):
        with patch("autoswarm.codex_projects.require_project", side_effect=SwarmError("project_unavailable", "gone")):
            with self.assertRaises(SwarmError) as caught:
                self.thread(project_id="missing")
        self.assertEqual(caught.exception.code, "project_unavailable")
        self.assertEqual(list(self.records.calls()), [])
        self.confirm.assert_called_once()
        self.confirm.reset_mock()
        with self.assertRaises(SwarmError) as caught:
            self.thread("dsh", project_id="unused")
        self.assertEqual(caught.exception.code, "invalid_input")
        self.confirm.assert_not_called()

    def test_codex_mismatched_project_rejects_first_message_and_title(self):
        trace = self.codex_trace("wrong-project")
        with patch("autoswarm.codex_projects.require_project"):
            self.thread(project_id="selected")
        result = self.finished()
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error_code"], "native_project_mismatch")
        self.assertIsNone(result["thread_id"])
        methods = [json.loads(line).get("method") for line in trace.read_text().splitlines()]
        self.assertNotIn("thread/name/set", methods)
        self.assertNotIn("turn/start", methods)

    def test_codex_title_failure_preserves_thread_id_without_sending_or_replaying(self):
        trace = self.codex_trace("reject-title")
        self.thread()
        result = self.finished()
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error_code"], "native_title_failed")
        self.assertEqual(result["thread_id"], "fixture-session")
        self.assertNotIn("private native diagnostic", json.dumps(result))
        self.assertEqual(self.thread(), result)
        methods = [json.loads(line).get("method") for line in trace.read_text().splitlines()]
        self.assertEqual(methods.count("thread/start"), 1)
        self.assertEqual(methods.count("thread/name/set"), 1)
        self.assertNotIn("turn/start", methods)

    def test_interrupted_acknowledgement_recovers_reserved_call_without_restarting(self):
        original = engine.start_call
        def lost_ack(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("lost acknowledgement")
        with patch.object(engine, "start_call", side_effect=lost_ack) as start:
            with self.assertRaises(OSError):
                self.thread()
            retried = self.thread()
            start.assert_called_once()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = actions.thread_status(self.records, self.workspace, "codex", "thread-1")
            if result["state"] == "completed":
                break
            time.sleep(.03)
        self.assertEqual(result["call_id"], retried["call_id"])
        self.assertEqual(result["thread_id"], "fixture-session")
        self.assertEqual(result["state"], "completed")
        self.confirm.assert_called_once()

    def test_uncertain_launch_is_never_retried(self):
        with patch.object(engine, "start_call", side_effect=OSError("interrupted")) as start:
            with self.assertRaises(OSError):
                self.thread()
            result = self.thread()
            start.assert_called_once()
        self.assertEqual(result["state"], "unknown")
        self.assertIsNone(result["thread_id"])
