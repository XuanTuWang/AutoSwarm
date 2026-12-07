import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autoswarm import project_actions
from autoswarm.desk.codex_threads import find, require_thread
from autoswarm.records import Records, SwarmError, write_json


# This peer deliberately ignores all filters so the tests can also exercise
# local exact-ID, directory and title checks without consulting a real account.
PEER = """
import json, os, sys
from pathlib import Path

assert sys.argv[1:] == ["app-server", "--test-config"]
root = Path(os.environ["THREAD_TEST_DIR"])
fixture = json.loads((root / "fixture.json").read_text(encoding="utf-8"))
for line in sys.stdin:
    value = json.loads(line)
    method = value["method"]
    with (root / "requests.jsonl").open("a", encoding="utf-8") as out:
        out.write(json.dumps(value) + "\\n")
    if method == "initialize":
        result = {"userAgent": fixture.get("client", "autoswarm") + "/" + fixture["version"] + " (test)"}
    elif method == "initialized":
        continue
    elif method == "thread/list":
        result = fixture["pages"][value["params"].get("cursor", "first")]
        if "searchTerm" in value["params"]:
            result["data"] = [row for row in result["data"] if value["params"]["searchTerm"] in (row.get("name") or "")]
    else:
        raise AssertionError(method)
    print(json.dumps({"id": value["id"], "result": result}), flush=True)
"""


class CodexThreadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "demo"
        self.records = Records(self.root / "records")
        peer = self.root / "peer.py"
        peer.write_text(PEER, encoding="utf-8")
        write_json(self.records.home / "config.json",
                   {"providers": {"codex": {"command": [sys.executable, str(peer)], "args": ["--test-config"]}}})
        environment = patch.dict(os.environ, {"THREAD_TEST_DIR": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)

    def pages(self, pages, version="0.171.0", client="autoswarm"):
        write_json(self.root / "fixture.json", {"version": version, "client": client, "pages": pages})

    def row(self, id, title, workspace=None):
        return {"id": id, "name": title, "cwd": str(workspace or self.workspace), "updatedAt": 123,
                "preview": "private message", "turns": [{"text": "private message"}], "path": "native data"}

    def requests(self):
        return [json.loads(line) for line in (self.root / "requests.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_exec_requires_a_matching_creation_receipt_and_native_visible_row(self):
        self.workspace.mkdir()
        sender, call_id = "main_" + "a" * 32, "call_" + "b" * 32
        target = self.records.call(call_id)
        task = {"call_id": call_id, "controller_id": sender, "workspace": str(self.workspace), "provider": "codex"}
        write_json(target / "task.json", task)
        write_json(target / "result.json", {"native_session_id": "created", "outcome": "completed"})
        receipt = {"action": "create_thread", "workspace": str(self.workspace), "workspace_identity":
                   list(project_actions._directory_id(self.workspace)), "sender": sender, "provider": "codex",
                   "request_id": "create", "call_id": call_id, "title": "Created"}
        write_json(project_actions._receipt(self.records, sender, "create"), receipt)
        self.pages({"first": {"data": [{**self.row("created", "Created"), "source": "exec", "projectId": "project-1"},
                                     {**self.row("unrelated", "Other"), "source": "exec"}]}})
        self.assertEqual([r["id"] for r in find(self.records, self.workspace)["threads"]], ["created"])
        self.assertEqual(require_thread(self.records, self.workspace, "created")["id"], "created")
        self.assertEqual(require_thread(self.records, self.workspace, "created", project_id="project-1")["id"], "created")
        with self.assertRaises(SwarmError):
            require_thread(self.records, self.workspace, "created", project_id="project-2")
        listings = [r["params"] for r in self.requests() if r["method"] == "thread/list"]
        self.assertTrue(all("exec" in p["sourceKinds"] and p["currentAccountOnly"] for p in listings))
        write_json(target / "task.json", {**task, "controller_id": "someone-else"})
        self.assertEqual(find(self.records, self.workspace)["threads"], [])
        write_json(target / "task.json", task)
        self.pages({"first": {"data": []}})
        with self.assertRaises(SwarmError):
            require_thread(self.records, self.workspace, "created")

    def test_project_and_title_search_keeps_duplicates_and_returns_only_metadata(self):
        self.pages({"first": {"data": [self.row("other", "Billing", self.workspace / "nested"),
                                       self.row("wrong", "Archive")], "nextCursor": "offset"},
                    "offset": {"data": [self.row("a", "Billing"), self.row("b", "Billing")], "nextCursor": "last"},
                    "last": {"data": [self.row("c", "Billing follow-up"), self.row("d", None)], "nextCursor": None}})
        result = find(self.records, self.workspace, "bill")
        self.assertEqual(result, {"threads": [{"id": id, "title": "Billing", "workspace": str(self.workspace),
                                                "updated_at": 123} for id in ("a", "b")], "next_cursor": "last"})
        next_page = find(self.records, self.workspace, "bill", result["next_cursor"])
        self.assertEqual([row["id"] for row in next_page["threads"]], ["c"])
        self.assertIsNone(next_page["next_cursor"])
        queries = [r["params"] for r in self.requests() if r["method"] == "thread/list"]
        self.assertEqual([q.get("cursor") for q in queries], [None, "offset", "last"])
        self.assertTrue(all(q["currentAccountOnly"] and "useStateDbOnly" not in q and q["archived"] is False
                            and q["cwd"] == str(self.workspace) and "searchTerm" not in q
                            and q["modelProviders"] == [] for q in queries))

    def test_exact_id_is_revalidated_and_untitled_thread_never_uses_preview(self):
        self.pages({"first": {"data": [self.row("chosen", "Secret", self.workspace.parent),
                                       self.row("wrong-id", "Duplicate")], "nextCursor": "p2"},
                    "p2": {"data": [self.row("chosen", None)], "nextCursor": None}})
        self.assertEqual(require_thread(self.records, self.workspace, "chosen"),
                         {"id": "chosen", "title": "", "workspace": str(self.workspace), "updated_at": 123})
        with self.assertRaises(SwarmError) as missing:
            require_thread(self.records, self.workspace, "hidden")
        self.assertEqual(missing.exception.code, "codex_thread_not_found")
        queries = [r["params"] for r in self.requests() if r["method"] == "thread/list"]
        self.assertEqual([q["includedThreadIds"] for q in queries], [["chosen"], ["chosen"], ["hidden"], ["hidden"]])
        self.assertTrue(all(q["currentAccountOnly"] and not q["archived"] for q in queries))

    def test_directory_alias_matches_the_same_workspace_and_excludes_its_children(self):
        self.workspace.mkdir()
        alias = self.root / "alias"
        try:
            alias.symlink_to(self.workspace, target_is_directory=True)
        except OSError as error:
            self.skipTest("Directory symlinks are unavailable: " + str(error))
        self.pages({"first": {"data": [self.row("one", "First", alias), self.row("two", "Second"),
                                       self.row("three", "Third", alias / "child")], "nextCursor": None}})
        found = find(self.records, os.path.relpath(alias), "")["threads"]
        self.assertEqual([(row["id"], row["workspace"]) for row in found],
                         [("one", str(self.workspace)), ("two", str(self.workspace))])
        thread_list = next(r for r in self.requests() if r["method"] == "thread/list")
        self.assertIn(str(self.workspace), thread_list["params"]["cwd"])

    def test_older_account_scoped_server_can_revalidate_across_pages(self):
        self.pages({"first": {"data": [], "nextCursor": "p2"}, "p2": {"data": [self.row("id", "Old")]}}, "0.168.0")
        self.assertEqual(require_thread(self.records, self.workspace, "id")["title"], "Old")
        self.assertTrue(all("includedThreadIds" not in r["params"] for r in self.requests()))

    def test_desktop_user_agent_with_a_space_and_a_prerelease_version(self):
        self.pages({"first": {"data": [self.row("one", "Design")]}}, "0.171.0-alpha.13.2", "Codex Desktop")
        self.assertEqual(require_thread(self.records, self.workspace, "one")["title"], "Design")

    def test_server_without_account_scoping_is_never_asked_for_history(self):
        self.pages({}, "0.167.0")
        with self.assertRaises(SwarmError) as unsupported:
            find(self.records, self.workspace, "")
        self.assertEqual(unsupported.exception.code, "codex_threads_unsupported")
        self.assertEqual([r["method"] for r in self.requests() if "id" in r], ["initialize"])

    def test_repeated_cursor_and_unavailable_provider_report_an_error(self):
        self.pages({"first": {"data": [], "nextCursor": "loop"}, "loop": {"data": [], "nextCursor": "loop"}})
        with self.assertRaises(SwarmError) as loop:
            find(self.records, self.workspace, "absent")
        self.assertEqual(loop.exception.code, "invalid_thread_list")
        write_json(self.records.home / "config.json", {"providers": {"codex": {"command": [str(self.root / "missing")]}}})
        with self.assertRaises(SwarmError) as blocked:
            find(self.records, self.workspace, "absent")
        self.assertEqual(blocked.exception.code, "provider_unavailable")
