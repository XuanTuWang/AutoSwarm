"""The provider's public session list defines what an unbound handoff can address."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from autoswarm import native_handoff_threads as native
from autoswarm.acp import ACP
from autoswarm.records import Records, SwarmError, write_json


# A local ACP stdio peer. It records the JSON-RPC frames exactly as sent.
ACP_FIXTURE = """
import json
import os
import sys

trace, replies, *argv = sys.argv[1:]
with open(replies, encoding="utf-8") as f:
    scenario = json.load(f)
for line in sys.stdin:
    request = json.loads(line)
    with open(trace, "a", encoding="utf-8") as f:
        f.write(json.dumps([argv, os.getcwd(), request]) + "\\n")
    if request["method"] == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": scenario["capabilities"]}}
    elif request["method"] == "session/list":
        result = scenario["pages"][request["params"].get("cursor", "")]
    else:
        raise AssertionError(request["method"])
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


class NativeHandoffThreadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project with spaces"
        self.project.mkdir()
        self.cwd = str(self.project)
        self.trace = self.root / "frames.jsonl"
        self.records = Records(self.root / "state")
        self.claude = [sys.executable, "fixture-claude"]
        self.configure("claude-code", self.claude)

    def configure(self, provider, command):
        write_json(self.records.home / "config.json", {"providers": {provider: {"command": command}}})

    def dsh_peer(self, capabilities, pages):
        replies = self.root / "replies.json"
        write_json(replies, {"capabilities": capabilities, "pages": pages})
        self.configure("dsh", [sys.executable, "-c", ACP_FIXTURE, str(self.trace), str(replies)])

    def find(self, provider, title="", cursor=None):
        return native.find(self.records, self.cwd, title, cursor, provider=provider)

    def dispatch(self):
        return native.dispatch(self.records, self.cwd, "target", "Continue the review", provider="claude-code",
                               source={"agent_id": "local-sender"}, receipt_id="test-receipt")

    def test_dsh_negotiates_acp_and_scopes_untitled_paginated_sessions(self):
        self.dsh_peer({"list": {}}, {
            "": {"sessions": [
                {"sessionId": "untitled", "cwd": self.cwd, "_meta": {"preview": "private"}},
                {"sessionId": "foreign", "cwd": str(self.root), "title": "Other"},
                {"sessionId": "relative", "cwd": ".", "title": "Other"},
            ], "nextCursor": "page-two"},
            "page-two": {"sessions": [{"sessionId": "matching", "cwd": self.cwd, "title": "Release Review",
                                       "updatedAt": "2026-01-01T09:00:00Z"}]},
        })
        first = self.find("dsh")
        self.assertEqual(first, {"threads": [{"id": "untitled", "title": "", "workspace": self.cwd,
                                              "updated_at": None}], "next_cursor": "page-two"})
        second = self.find("dsh", "rEvIeW", first["next_cursor"])
        self.assertEqual(second, {"threads": [{"id": "matching", "title": "Release Review", "workspace": self.cwd,
                                               "updated_at": "2026-01-01T09:00:00Z"}], "next_cursor": None})
        frames = [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]
        for argv, cwd, request in frames:
            self.assertEqual(argv, ["--profile", "acp"])
            self.assertEqual(Path(cwd).resolve(), self.project)
            self.assertEqual(request["jsonrpc"], "2.0")
        self.assertEqual([request["method"] for _, _, request in frames], ["initialize", "session/list"] * 2)
        self.assertEqual(frames[0][2]["params"]["protocolVersion"], 1)
        self.assertEqual(frames[1][2]["params"], {"cwd": self.cwd})
        self.assertEqual(frames[3][2]["params"], {"cwd": self.cwd, "cursor": "page-two"})
        self.assertEqual(native.require_thread(self.records, self.cwd, "matching", provider="dsh")["id"], "matching")
        with self.assertRaises(SwarmError) as missing:
            native.require_thread(self.records, self.cwd, "foreign", provider="dsh")
        self.assertEqual(missing.exception.code, "thread_not_found")

    def test_dsh_without_list_capability_stops_after_initialize(self):
        self.dsh_peer({}, {})
        with self.assertRaises(SwarmError) as exc:
            self.find("dsh")
        self.assertEqual(exc.exception.code, "native_history_unsupported")
        methods = [json.loads(row)[2]["method"] for row in self.trace.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(methods, ["initialize"])

    def test_dsh_never_sends_prompt_if_resume_returns_a_different_id(self):
        runner = Mock()
        runner.task = {"provider": "dsh", "native_session_id": "requested"}
        with self.assertRaises(SwarmError) as exc:
            ACP(runner).started({"sessionId": "unexpected"})
        self.assertEqual(exc.exception.code, "native_session_mismatch")
        runner.session.assert_not_called()
        runner.request.assert_not_called()

    def test_claude_cli_uses_full_session_id_and_excludes_descendants(self):
        rows = [
            {"sessionId": "full-session-id", "id": "short-job", "cwd": self.cwd, "kind": "background",
             "state": "done", "startedAt": 123, "name": "Review", "waitingFor": "private"},
            {"id": "only-short-job", "cwd": self.cwd, "kind": "background", "startedAt": 134,
             "state": "done", "name": "Review"},
            {"sessionId": "nested", "cwd": str(self.project / "subdir"), "kind": "interactive",
             "startedAt": 146, "pid": 4321, "status": "idle", "name": "Review"},
        ]
        with patch.dict(sys.modules, {"claude_agent_sdk": None}), patch.object(native.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(rows))) as run:
            page = self.find("claude-code", "review")
        argv = run.call_args.args[0]
        self.assertEqual(argv, [*self.claude, "agents", "--json", "--all", "--cwd", self.cwd])
        self.assertEqual(page, {"threads": [{"id": "full-session-id", "title": "Review", "workspace": self.cwd,
                                             "updated_at": 123}], "next_cursor": None})

    def test_claude_sdk_never_uses_summary_or_first_prompt_as_title(self):
        def session(sid, cwd, title):
            return SimpleNamespace(session_id=sid, cwd=cwd, custom_title=title, last_modified=1000,
                                   summary="private-summary", first_prompt="private-first-prompt")
        sdk = SimpleNamespace(list_sessions=Mock(return_value=[
            session("a", self.cwd, None), session("b", self.cwd, "Design"),
            session("outside", str(self.root), "Design"), session("unknown", None, "Design"),
        ]))
        with patch.dict(sys.modules, {"claude_agent_sdk": sdk}), patch.object(native, "_claude_agents", return_value=None):
            page = self.find("claude-code")
            self.assertEqual([(r["id"], r["title"]) for r in page["threads"]], [("a", ""), ("b", "Design")])
            self.assertNotIn("private-summary", json.dumps(page))
            self.assertNotIn("private-first-prompt", json.dumps(page))
            self.assertEqual(self.find("claude-code", "private")["threads"], [])
        sdk.list_sessions.assert_called_with(directory=self.cwd, include_worktrees=False)

    def test_claude_refuses_unverifiable_or_active_writer_before_starting_a_runner(self):
        for rows, expected in [
            (None, "native_history_unsupported"),
            ([{"sessionId": "target", "status": "idle", "pid": 135}], "native_session_busy"),
            ([{"sessionId": "target", "kind": "background", "state": "blocked"}], "native_session_busy"),
            ([{"kind": "interactive", "status": "busy", "pid": 135}], "native_session_busy"),
        ]:
            with self.subTest(rows=rows), patch.object(native, "_claude_agents", return_value=rows), \
                    patch.object(native.engine, "start_call") as launch:
                with self.assertRaises(SwarmError) as exc:
                    self.dispatch()
                self.assertEqual(exc.exception.code, expected)
                launch.assert_not_called()

    def test_non_session_json_cannot_establish_that_claude_has_no_writer(self):
        # Older CLIs use "agents" to list agent definitions rather than running sessions.
        definitions = [{"name": "reviewer", "description": "An agent definition", "source": "user"}]
        with patch.object(native.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(definitions))), \
                patch.object(native.engine, "start_call") as launch:
            with self.assertRaises(SwarmError) as exc:
                self.dispatch()
            self.assertEqual(exc.exception.code, "native_history_unsupported")
            launch.assert_not_called()

    def test_claude_resumes_exact_inactive_target_while_another_session_is_alive(self):
        rows = [{"sessionId": "target", "kind": "background", "state": "done"},
                {"sessionId": "other", "kind": "interactive", "pid": 135, "status": "busy"}]
        with patch.object(native, "_claude_agents", return_value=rows), patch.object(native.engine, "start_call",
                return_value={"call_id": "synthetic-call", "agent_id": "synthetic-agent"}) as launch:
            receipt = self.dispatch()
        self.assertEqual(receipt["state"], "pending")
        self.assertEqual(receipt["call_id"], "synthetic-call")
        self.assertEqual(launch.call_args.kwargs["native_session_id"], "target")
        self.assertIs(launch.call_args.kwargs["delegate_approvals"], False)
        self.assertEqual(launch.call_args.kwargs["controller"], "local-sender")

    def test_explicitly_unavailable_provider_never_falls_back_to_installed_binary_or_sdk(self):
        for provider in ("dsh", "claude-code"):
            with self.subTest(provider=provider):
                self.configure(provider, [str(self.root / "disabled-provider")])
                with patch("autoswarm.providers.installed") as discover, patch.object(native, "_Lines") as peer, \
                        patch.dict(sys.modules, {"claude_agent_sdk": Mock()}) as modules:
                    with self.assertRaises(SwarmError) as exc:
                        self.find(provider)
                    self.assertEqual(exc.exception.code, "provider_unavailable")
                    discover.assert_not_called()
                    peer.assert_not_called()
                    modules["claude_agent_sdk"].list_sessions.assert_not_called()
