"""Exercise the Claude stdio connection with isolated records and synthetic tool responses."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autoswarm import claude_handoff as mcp
from autoswarm.records import Records, SwarmError, write_json


class ClaudeHandoffTests(unittest.TestCase):
    def setUp(self):
        consent = patch("autoswarm.project_consent.confirm")
        self.consent = consent.start()
        self.addCleanup(consent.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.one, self.other = root / "first" / "same", root / "second" / "same"
        for directory in (self.one, self.other):
            directory.mkdir(parents=True)
        env = patch.dict(os.environ, {"AUTOSWARM_CALL_ID": "", "AUTOSWARM_PARENT": "", "CODEX_THREAD_ID": "", "CLAUDE_SESSION_ID": ""})
        env.start()
        self.addCleanup(env.stop)
        self.records = Records(root / "isolated-records")
        self.client = mcp.Connection(self.records, [self.one, self.other, self.one])
        self.initialize()

    def request(self, method, params=None):
        return self.client.reply({"jsonrpc": "2.0", "id": "request", "method": method, "params": params or {}})

    def initialize(self, version="2025-11-25"):
        reply = self.request("initialize", {"protocolVersion": version, "capabilities": {},
                                           "clientInfo": {"name": "fixture", "version": "1"}})
        self.assertEqual(reply["result"]["protocolVersion"], version)
        self.assertIsNone(self.client.reply({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def call(self, name, args, *, error=False):
        result = self.request("tools/call", {"name": name, "arguments": args})["result"]
        self.assertEqual(result["isError"], error, result)
        data = json.loads(result["content"][0]["text"])
        if self.client.version == "2025-11-25":
            self.assertEqual(data, result["structuredContent"])
        return data

    def find(self, title="summary", **fields):
        return self.call("find_codex_threads", {"project": str(self.one), "title": title, **fields})

    def send(self, *, error=False, **fields):
        return self.call("continue_codex_thread", {"project": str(self.one), "prompt": "please continue",
                                                   "request_id": "unique-request", **fields}, error=error)

    def page(self, *ids, cursor=None):
        return {"threads": [{"id": tid, "title": "summary", "workspace": str(self.one), "updated_at": 11,
                             "preview": "private first message", "turns": ["private history"]} for tid in ids], "next_cursor": cursor}

    def test_stdio_negotiation_bad_line_notifications_and_no_default_project(self):
        env = dict(os.environ, PYTHONPATH=str(Path(mcp.__file__).resolve().parents[1]), AUTOSWARM_HOME=str(self.records.home))
        run = [sys.executable, "-m", "autoswarm.claude_handoff"]
        bad = subprocess.run(run, input=b"", capture_output=True, env=env, timeout=10)
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual(bad.stdout, b"")
        lines = [b"{bad json\n", b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n',
                 b'{"jsonrpc":"2.0","id":2,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"fixture","version":"1"}}}\n',
                 b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n',
                 b'{"jsonrpc":"2.0","id":3,"method":"tools/list"}\n', b'{"jsonrpc":"2.0","id":4,"method":"ping"}\n']
        done = subprocess.run([*run, "--project", str(self.one)], input=b"".join(lines), capture_output=True, env=env, timeout=10, check=True)
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [None, 1, 2, 3, 4])
        self.assertEqual([r["error"]["code"] for r in replies[:2]], [-32700, -32002])
        self.assertEqual(replies[2]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual({t["name"] for t in replies[3]["result"]["tools"]}, set(mcp.TOOLS))
        self.assertEqual(replies[4]["result"], {})
        self.assertFalse(self.records.home.exists())

    def test_limits_and_project_names_never_select_an_unconfigured_directory(self):
        rows = self.call("list_projects", {})["projects"]
        self.assertEqual([r["path"] for r in rows], list(map(str, (self.one, self.other))))
        with patch.object(mcp.codex_threads, "find") as find:
            for selector in ("same", str(self.one.parent), "/not-configured", "../same"):
                self.call("find_codex_threads", {"project": selector, "title": "summary"}, error=True)
            find.assert_not_called()
        with self.assertRaises(ValueError):
            mcp.Connection(self.records, ["relative"])
        wire = io.BytesIO(b"x" * (mcp.MAX_LINE + 40) + b'\n{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        out = io.BytesIO()
        mcp.serve(self.client, wire, out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(replies[0]["error"]["code"], -32600)
        self.assertEqual(replies[1]["result"], {})

    def test_managed_caller_keeps_its_own_project_for_discovery(self):
        call_id = "call_" + "1" * 32
        with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": call_id}):
            with self.assertRaises(ValueError):
                mcp.Connection(self.records, [self.one])
            write_json(self.records.call(call_id) / "task.json", {"workspace": str(self.one)})
            scoped = mcp.Connection(self.records, [self.one, self.other])
            self.assertEqual(scoped.projects, [self.one])
            with self.assertRaises(mcp.ToolError):
                scoped.project(str(self.other))
            self.assertEqual(os.environ["AUTOSWARM_CALL_ID"], call_id)
        with patch.dict(os.environ, {"AUTOSWARM_PARENT": json.dumps({"workspace": str(self.other), "host": "claude-code"})}):
            self.assertEqual(mcp.Connection(self.records, [self.one, self.other]).projects, [self.other])
        self.assertFalse((self.records.home / "agents").exists())

    def test_pagination_requires_an_explicit_returned_thread_and_metadata_is_projected(self):
        with patch.object(mcp.codex_threads, "find", side_effect=[self.page("a", cursor="more"), self.page("b")]), \
                patch.object(mcp.handoff, "send") as send:
            self.send(thread_id="a", error=True)
            first = self.find()
            self.assertEqual(set(first["threads"][0]), {"id", "title", "workspace", "updated_at"})
            self.send(error=True)  # The first page alone does not establish uniqueness.
            self.call("find_codex_threads", {"project": str(self.one), "title": "other", "cursor": "more"}, error=True)
            self.find(cursor="more")
            self.send(error=True)
            self.send(thread_id="missing", error=True)
            self.send(project=str(self.other), thread_id="a", error=True)
            self.send(thread_id="a", sender="desk-controller", error=True)
            send.assert_not_called()
            send.return_value = {"receipt_id": "handoff-one", "call_id": "private-runner-id",
                                 "delivery": {"state": "pending", "debug": "private"}}
            result = self.send(thread_id="b")
            self.assertEqual(result, {"receipt_id": "handoff-one", "delivery": {"state": "pending"}})
            send.assert_called_once_with(self.records, str(self.one), "b", "please continue", user_approved=True, request_id="unique-request")

    def test_single_result_receipt_is_scoped_to_its_connection_and_request_id_is_reused(self):
        with patch.object(mcp.codex_threads, "find", return_value=self.page("a")), \
                patch.object(mcp.handoff, "send", return_value={"receipt_id": "only", "delivery": {"state": "pending"}}) as send:
            self.find()
            self.assertEqual(self.send(), self.send())
            self.assertEqual([c.kwargs["request_id"] for c in send.call_args_list], ["unique-request"] * 2)
        with patch.object(mcp.handoff, "status", return_value={"receipt_id": "only", "delivery": {"state": "submitted", "continued": True}}) as status:
            self.assertTrue(self.call("handoff_status", {"receipt_id": "only"})["delivery"]["continued"])
            status.assert_called_once_with(self.records, "only", workspace=str(self.one))
            self.client = mcp.Connection(self.records, [self.one])
            self.initialize()
            self.call("handoff_status", {"receipt_id": "only"}, error=True)
            self.assertEqual(status.call_count, 1)

    def test_failed_new_search_invalidates_selection_and_keeps_provider_errors_private(self):
        with patch.object(mcp.codex_threads, "find", side_effect=[self.page("a"), SwarmError("secret-value", "private token value")]):
            self.find()
            error = self.call("find_codex_threads", {"project": str(self.one), "title": "changed"}, error=True)
            self.assertNotIn("secret", str(error))
            self.assertNotIn("token", str(error))
            self.send(thread_id="a", error=True)

    def test_managed_provider_search_selection_and_receipt_are_scoped_by_provider(self):
        project = str(self.one)
        with patch.object(mcp.managed_handoff, "find", return_value=self.page("native-id")) as find, \
                patch.object(mcp.managed_handoff, "send", return_value={"receipt_id": "managed", "delivery": {"state": "queued"}}) as send, \
                patch.object(mcp.managed_handoff, "status", return_value={"receipt_id": "managed", "delivery": {"state": "completed", "continued": True}}) as status:
            self.call("find_threads", {"project": project, "provider": "dsh"})
            find.assert_called_once_with(self.records, project, "", cursor=None, provider="dsh")
            args = {"project": project, "prompt": "continue", "request_id": "same-key", "thread_id": "native-id"}
            self.call("continue_thread", {**args, "provider": "claude-code"}, error=True)
            self.call("continue_thread", {**args, "provider": "dsh"})
            send.assert_called_once_with(self.records, project, "native-id", "continue", user_approved=True, request_id="same-key", provider="dsh")
            self.assertTrue(self.call("handoff_status", {"receipt_id": "managed"})["delivery"]["continued"])
            status.assert_called_once_with(self.records, "managed", workspace=project, provider="dsh")

    def test_reconnect_reads_original_scoped_receipt_without_resending(self):
        query = {"receipt_id": "saved", "project": str(self.one), "provider": "dsh"}
        receipt = {"receipt_id": "saved", "delivery": {"state": "completed", "continued": True}}
        with patch.object(mcp.managed_handoff, "status", return_value=receipt) as lookup:
            self.call("handoff_status", {**query, "project": str(self.one.parent)}, error=True)
            lookup.assert_not_called()
            self.assertEqual(self.call("handoff_status", query), receipt)
            lookup.assert_called_once_with(self.records, "saved", workspace=str(self.one), provider="dsh")
