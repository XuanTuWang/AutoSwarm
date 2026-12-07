"""Permission, native project membership and retries through the public chat tools."""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autoswarm import claude_handoff as mcp, cli, codex_projects
from autoswarm.records import Records, SwarmError


class ProjectEntryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.root = self.directory / "projects"
        self.root.mkdir()
        self.site = self.root / "Website"
        self.site.mkdir()
        self.records = Records(self.directory / "state")
        self.enter(patch.dict(os.environ, {k: "" for k in ("AUTOSWARM_CALL_ID", "AUTOSWARM_PARENT", "CODEX_THREAD_ID", "CLAUDE_SESSION_ID")}))
        self.consent = self.enter(patch("autoswarm.project_consent.confirm"))
        self.client = mcp.Connection(self.records, [], [self.root])

    def enter(self, mock):
        result = mock.start()
        self.addCleanup(mock.stop)
        return result

    def command(self, *args):
        return cli.dispatch(cli.parse_args(["handoff", *map(str, args)]), self.records)

    def test_project_selection_is_limited_to_approved_visible_results(self):
        (self.root / "Secret").mkdir()
        (self.root / ".hidden").mkdir()
        try:
            (self.root / "linked").symlink_to(self.directory, target_is_directory=True)
        except OSError:
            pass
        outside = self.enter(patch.object(codex_projects, "list_projects"))
        outside.return_value = [{"name": "My Design", "project_id": "p1", "path": str(self.site)}]
        self.assertEqual(self.client.call("list_projects", {"provider": "codex", "name": "Design"})["projects"], outside.return_value)
        self.assertEqual(self.client.project(str(self.site)), str(self.site))
        with self.assertRaises(mcp.ToolError):
            self.client.project(str(self.root / "Secret"))
        self.assertEqual(sorted(p.name for p in outside.call_args.args[1]), ["Secret", "Website"])
        with self.assertRaises(mcp.ToolError):
            self.client.call("create_project", {"parent": str(self.directory), "name": "escape", "request_id": "k"})
        rows = self.command("projects", "--root", self.root, "--name", "Web")["projects"]
        self.assertEqual(rows, [{"name": "Website", "path": str(self.site)}])

    def test_denied_listing_lookup_and_legacy_send_never_call_target(self):
        self.consent.side_effect = SwarmError("consent_denied", "declined")
        with patch.object(codex_projects, "list_projects") as listing, patch.object(mcp.codex_threads, "find_for_caller") as find:
            with self.assertRaises(SwarmError):
                self.client.call("list_projects", {"provider": "codex"})
            with self.assertRaises(SwarmError):
                self.command("find", "--cwd", self.site, "--provider", "codex", "--title", "draft")
            listing.assert_not_called()
            find.assert_not_called()
        with patch.object(mcp.handoff, "send") as send, patch("sys.stdin", io.StringIO("private draft")):
            with self.assertRaises(SwarmError):
                self.command("send", "--cwd", self.site, "--provider", "codex", "--input", "-", "--thread", "a", "--request-id", "k")
            send.assert_not_called()

    @unittest.skipUnless(os.mkdir in os.supports_dir_fd, "Requires directory-relative creation")
    def test_codex_project_creation_recovers_registration_without_duplicate_directory_or_approval(self):
        request = {"parent": str(self.root), "name": "New", "request_id": "retry", "provider": "codex"}
        with patch.object(codex_projects, "register", side_effect=[SwarmError("codex_projects_unavailable", "temporary"), "new-id"]) as register:
            with self.assertRaises(SwarmError) as failure:
                self.client.call("create_project", request)
            self.assertEqual(failure.exception.code, "project_registration_pending")
            result = self.client.call("create_project", request)
            self.assertEqual(result, self.client.call("create_project", request))
            self.assertEqual(result["project_id"], "new-id")
            self.assertEqual(register.call_args_list[0], register.call_args_list[1])
        self.assertEqual(self.client.project("New"), str(self.root / "New"))
        self.consent.assert_called_once()

    def test_native_project_search_cannot_continue_through_another_project_with_the_same_folder(self):
        self.enter(patch.object(mcp.handoff, "writer_status", return_value={"busy": False, "owner": "none"}))
        args = {"project": str(self.site), "provider": "codex", "project_id": "one"}
        self.client.call("list_projects", {})
        with patch.object(mcp.codex_threads, "find_for_caller", return_value={"threads": [
                {"workspace": str(self.site), "updated_at": 1, "title": "My thread", "id": "a"}], "next_cursor": None}):
            self.client.call("find_threads", args)
        follow = {**args, "thread_id": "a", "prompt": "follow", "request_id": "r"}
        with patch.object(mcp.handoff, "send", return_value={"receipt_id": "r", "delivery": {"state": "pending"}}) as sender:
            with self.assertRaises(mcp.ToolError):
                self.client.call("continue_thread", {**follow, "project_id": "two"})
            sender.assert_not_called()
            self.client.call("continue_thread", follow)
            sender.assert_called_once_with(self.records, str(self.site), "a", "follow", request_id="r",
                                           user_approved=True, project_id="one", destination="auto",
                                           approved_destination="main", title="My thread", source_host=None)

    @unittest.skipUnless(os.mkdir in os.supports_dir_fd, "Requires directory-relative creation")
    def test_named_desktop_providers_use_directory_projects_with_separate_consent(self):
        with patch.object(codex_projects, "register") as register:
            rows = self.command("projects", "--provider", "cursor", "--name", "Web", "--root", self.root)
            self.assertEqual(rows, {"projects": [{"name": "Website", "path": str(self.site)}], "project_type": "directory"})
            args = {"provider": "hermes", "name": "layouts", "parent": str(self.root), "request_id": "project"}
            self.consent.side_effect = SwarmError("consent_denied", "denied")
            with self.assertRaises(SwarmError):
                self.client.call("create_project", args)
            self.assertFalse((self.root / "layouts").exists())
            self.consent.side_effect = None
            created = self.client.call("create_project", args)
            self.assertEqual(created["project_type"], "directory")
            self.assertEqual(self.client.project("layouts"), created["workspace"])
            register.assert_not_called()
        self.consent.assert_called_with("create_project", project=str(self.root / "layouts"), parent=str(self.root), provider="hermes")

    def test_mcp_projects_read_only_external_rows_and_stops_before_sending(self):
        self.client.call("list_projects", {"provider": "cursor"})
        selection = {"project": str(self.site), "provider": "cursor"}
        outside = {"id": "external", "title": "old", "workspace": str(self.site), "updated_at": 1, "can_continue": False}
        page = {"threads": [{**outside, "preview": "private"}], "next_cursor": None, "history_coverage": "managed_and_native"}
        with patch.object(mcp.managed_handoff, "find", return_value=page):
            result = self.client.call("find_threads", selection)
        self.assertEqual(result, {**page, "threads": [outside]})
        self.consent.reset_mock()
        with patch.object(mcp.managed_handoff, "send") as send, self.assertRaises(SwarmError) as caught:
            self.client.call("continue_thread", {**selection, "thread_id": "external", "prompt": "review", "request_id": "follow"})
        self.assertEqual(caught.exception.code, "native_thread_read_only")
        self.consent.assert_not_called()
        send.assert_not_called()

    def test_native_project_filter_paginates_and_hides_other_roots_and_metadata(self):
        pages = [{"data": [{"id": "p", "name": "Design", "metadata": {"secret": "redacted"},
                             "roots": [{"path": str(self.site)}, {"path": str(self.directory)}]}], "nextCursor": "next"},
                 {"data": [{"id": "q", "name": "Other", "roots": [{"path": str(self.site)}]}], "nextCursor": None}]
        with patch.object(codex_projects, "_server"), patch.object(codex_projects, "_rpc", side_effect=pages):
            self.assertEqual(codex_projects.list_projects(self.records, {self.site}, "sign"),
                             [{"project_id": "p", "name": "Design", "path": str(self.site)}])

    def test_invalid_registration_confirmations_are_safe_and_retryable(self):
        for result in (["response"], {"project": {"id": "p", "name": "new", "roots": 23}}):
            with self.subTest(result=result), patch.object(codex_projects, "_server"), patch.object(codex_projects, "_rpc", return_value=result):
                with self.assertRaises(SwarmError) as err:
                    codex_projects.register(self.records, self.site, "new", "key")
                self.assertEqual(err.exception.code, "codex_projects_unavailable")
