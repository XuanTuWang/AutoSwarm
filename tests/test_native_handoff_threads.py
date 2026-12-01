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
from autoswarm.muse import Muse
from autoswarm.native import Native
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
        result = {"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": scenario["capabilities"]},
                  "authMethods": scenario.get("authMethods", [])}
    elif request["method"] == "session/list":
        if "error" in scenario:
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "error": scenario["error"]}), flush=True)
            continue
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

    def acp_peer(self, capabilities, pages, provider="dsh", **scenario):
        replies = self.root / "replies.json"
        write_json(replies, {"capabilities": capabilities, "pages": pages, **scenario})
        self.configure(provider, [sys.executable, "-c", ACP_FIXTURE, str(self.trace), str(replies)])

    def find(self, provider, title="", cursor=None):
        return native.find(self.records, self.cwd, title, cursor, provider=provider)

    def dispatch(self):
        return native.dispatch(self.records, self.cwd, "target", "Continue the review", provider="claude-code",
                               source={"agent_id": "local-sender"}, receipt_id="test-receipt")

    def test_dsh_negotiates_acp_and_scopes_untitled_paginated_sessions(self):
        self.acp_peer({"list": {}}, {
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

    def test_other_acp_runtimes_negotiate_native_history_and_project_only_safe_fields(self):
        for provider, flags in {"cursor": ["acp"], "opencode": ["acp"], "copilot": ["--acp"],
                                "codebuddy": ["--acp"], "hermes": ["acp"], "grok": ["agent", "--no-leader", "stdio"],
                                "kimi": ["acp"]}.items():
            with self.subTest(provider=provider):
                page = {"sessions": [{"sessionId": "wanted", "cwd": self.cwd, "title": "Design", "updatedAt": "2026-01-01T08:05:00Z",
                                      "_meta": {"preview": "private"}},
                                     {"sessionId": "other", "cwd": str(self.root), "title": "Design"}]}
                self.acp_peer({"list": {}}, {"": page}, provider)
                result = self.find(provider, "")
                expected = "Design" if provider in {"cursor", "opencode"} else ""
                self.assertEqual(result["threads"], [{"id": "wanted", "title": expected, "workspace": self.cwd,
                                                      "updated_at": "2026-01-01T08:05:00Z"}])
                self.assertEqual(result["next_cursor"], None)
                frames = [json.loads(line) for line in self.trace.read_text().splitlines()][-2:]
                self.assertEqual([frame[2]["method"] for frame in frames], ["initialize", "session/list"])
                self.assertEqual(frames[1][2]["params"], {"cwd": self.cwd})
                self.assertEqual(frames[1][0], flags)

    def test_opencode_http_execution_uses_its_read_only_acp_list_and_excludes_children(self):
        self.acp_peer({"list": {}}, {"": {"sessions": [
            {"sessionId": "child", "cwd": self.cwd, "title": "private",
             "_meta": {"opencode/child-session": {"parentID": "parent"}}},
            {"sessionId": "parent", "cwd": self.cwd, "title": "Design", "updatedAt": {"preview": "private"}}
        ]}}, "opencode")
        config = self.records.config()
        config["providers"]["opencode"].update(transport="http", args=["--title", "Made by a different workflow"])
        write_json(self.records.home / "config.json", config)
        self.assertEqual(self.find("opencode")["threads"], [{"id": "parent", "title": "Design", "workspace": self.cwd,
                                                            "updated_at": None}])
        self.assertEqual(self.records.config()["providers"]["opencode"]["transport"], "http")

    def test_transcript_backed_native_titles_are_neither_searchable_nor_returned(self):
        marker = "私人发言•不要作为会话标题🌙"
        for provider in ("kimi", "hermes", "copilot", "codebuddy", "grok"):
            with self.subTest(provider=provider):
                self.acp_peer({"list": {}}, {"": {"sessions": [
                    {"sessionId": "eligible", "cwd": self.cwd, "title": marker}
                ]}}, provider)
                self.assertEqual(self.find(provider, "私人发言")["threads"], [])
                rows = self.find(provider)["threads"]
                self.assertEqual(rows[0]["id"], "eligible")
                self.assertEqual(rows[0]["title"], "")
                self.assertNotIn(marker, json.dumps(rows, ensure_ascii=False))

    def test_cursor_advertised_login_is_never_invoked_even_when_a_login_is_required(self):
        methods = [{"id": "cursor_login", "name": "Cursor Login"}]
        self.acp_peer({"list": {}}, {"": {"sessions": []}}, "cursor", authMethods=methods)
        self.assertEqual(self.find("cursor")["threads"], [])
        self.acp_peer({"list": {}}, {}, "cursor", authMethods=methods,
                      error={"code": -32000, "message": "private", "data": {"details": "do not disclose"}})
        with self.assertRaises(SwarmError) as missing:
            self.find("cursor")
        self.assertEqual(missing.exception.code, "native_auth_required")
        self.assertNotIn("private", str(missing.exception))
        methods = [json.loads(row)[2]["method"] for row in self.trace.read_text().splitlines()]
        self.assertEqual(methods, ["initialize", "session/list"] * 2)
        for sid in (None, "selected"):
            runner = Mock()
            runner.task = {"provider": "cursor", "workspace": self.cwd, "native_session_id": sid}
            ACP(runner).initialized({"protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                                     "authMethods": [{"id": "cursor_login"}]})
            self.assertEqual(runner.request.call_args.args[0], "session/load" if sid else "session/new")
            runner.callbacks = {1: Mock()}
            runner.rpc_errors = {}
            with self.assertRaises(SwarmError) as denied:
                Native.rpc_response(runner, {"id": 1, "error": {"code": -32000, "message": "private"}})
            self.assertEqual(denied.exception.code, "native_auth_required")
            self.assertNotIn("private", str(denied.exception))
            runner.request.assert_called_once()
            runner.continue_turn.assert_not_called()

    def test_unmanaged_external_writers_are_not_resumed_by_an_independent_process(self):
        for provider in native.ACP_HISTORY_PROVIDERS - {"dsh"}:
            with self.subTest(provider=provider), patch.object(native.engine, "start_call") as launch:
                with self.assertRaises(SwarmError) as exc:
                    native.dispatch(self.records, self.cwd, "target", "message", provider=provider,
                                    source={"agent_id": "sender"}, receipt_id="receipt")
                self.assertEqual(exc.exception.code, "native_history_unsupported")
                launch.assert_not_called()

    def test_acp_and_muse_refuse_a_mismatched_native_identity_before_the_first_prompt(self):
        for provider in sorted(native.ACP_HISTORY_PROVIDERS) + ["muse"]:
            runner = Mock()
            runner.task = {"provider": provider, "native_session_id": "chosen"}
            adapter = Muse(runner) if provider == "muse" else ACP(runner)
            response = {"session": {"sessionId": "other"}} if provider == "muse" else {"sessionId": "other"}
            with self.subTest(provider=provider), self.assertRaises(SwarmError) as exc:
                adapter.started(response)
            self.assertEqual(exc.exception.code, "native_session_mismatch")
            runner.session.assert_not_called()
            runner.request.assert_not_called()
            runner.continue_turn.assert_not_called()

    def test_legacy_opencode_validates_its_session_metadata_before_sending(self):
        for response in ({"id": "another"}, {}, ["invalid"]):
            with self.subTest(response=response):
                runner = Mock()
                runner.task = {"native_session_id": "selected"}
                runner.http.return_value = response
                Native.opencode(runner)
                self.assertEqual(runner.output.error_code, "native_session_mismatch")
                runner.http.assert_called_once_with("GET", "/session/selected")
                runner.opencode_prompt.assert_not_called()
                runner.session.assert_not_called()

    def test_provider_errors_and_malformed_lists_are_not_exposed_as_empty_history(self):
        self.acp_peer({"list": {}}, {"": {"sessions": "private"}}, "cursor")
        with self.assertRaises(SwarmError) as invalid:
            self.find("cursor")
        self.assertEqual(invalid.exception.code, "invalid_thread_list")
        self.assertNotIn("private", str(invalid.exception))
        with patch.object(native, "_rpc", side_effect=SwarmError("native_auth_required", "private transcript")):
            with self.assertRaises(SwarmError) as auth:
                self.find("cursor")
        self.assertNotIn("private", str(auth.exception))
        self.assertEqual(auth.exception.code, "native_auth_required")

    def test_dsh_without_list_capability_stops_after_initialize(self):
        self.acp_peer({}, {})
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
