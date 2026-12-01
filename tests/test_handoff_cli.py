"""The host Skill's handoff CLI preserves target IDs, project scope and receipts."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autoswarm import cli
from autoswarm.records import Records, SwarmError, write_json


class HandoffCLITests(unittest.TestCase):
    def setUp(self):
        consent = patch("autoswarm.project_consent.confirm")
        self.consent = consent.start()
        self.addCleanup(consent.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.records = Records(self.root / "records")
        env = patch.dict(os.environ, {"AUTOSWARM_CALL_ID": "", "AUTOSWARM_PARENT": "", "CODEX_THREAD_ID": "", "CLAUDE_SESSION_ID": ""})
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, *argv):
        return cli.dispatch(cli.parse_args(["handoff", *argv]), self.records)

    def test_find_keeps_the_workspace_title_and_cursor(self):
        page = {"threads": [{"id": "first", "title": "project"}], "next_cursor": "next"}
        with patch("autoswarm.desk.codex_threads.find", return_value=page) as find:
            result = self.run_cli("find", "--cwd", str(self.root), "--provider", "codex", "--title", "project", "--cursor", "current")
        find.assert_called_once_with(self.records, str(self.root), "project", "current")
        self.assertEqual(result, {"provider": "codex", "workspace": str(self.root), **page})

    def test_worker_cannot_query_another_project_by_passing_cwd(self):
        call_id = "call_" + "a" * 32
        write_json(self.records.call(call_id) / "task.json", {"workspace": str(self.root)})
        with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": call_id}), patch("autoswarm.desk.codex_threads.find") as find:
            with self.assertRaises(SwarmError) as err:
                self.run_cli("find", "--cwd", str(self.root.parent), "--provider", "codex", "--title", "project")
            self.assertEqual(err.exception.code, "handoff_workspace_mismatch")
            find.assert_not_called()

    def test_managed_caller_does_not_receive_unrelated_codex_titles(self):
        parent = "call_" + "1" * 32
        child = "call_" + "2" * 32
        for aid, owner, session in ((parent, None, "source"), (child, parent, "authorized")):
            write_json(self.records.call(aid) / "task.json", {"agent_id": aid, "controller_id": owner, "provider": "codex",
                       "call_id": aid, "native_session_id": session, "workspace": str(self.root)})
            write_json(self.records.home / "agents" / aid / "agent.json", {"agent_id": aid, "owner_id": owner, "call_id": aid})
        page = {"threads": [{"id": "unrelated", "title": "private title"}, {"id": "authorized", "title": "work"}], "next_cursor": "next"}
        with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": parent}), patch("autoswarm.desk.codex_threads.find", return_value=page):
            result = self.run_cli("find", "--cwd", str(self.root), "--provider", "codex", "--list")
        self.assertEqual(result["threads"], [{"id": "authorized", "title": "work"}])
        self.assertEqual(result["next_cursor"], "next")

    def test_send_preserves_input_thread_and_stable_key_without_overriding_caller(self):
        payload = "继续上次的工作\n请从验收记录开始。"
        receipt = {"receipt_id": "local-fixture", "delivery": {"state": "pending"}}
        argv = ["send", "--cwd", str(self.root), "--provider", "codex", "--thread", "selected", "--input", "-", "--request-id", "stable-key"]
        with patch("sys.stdin", io.StringIO(payload)), patch("autoswarm.handoff.send", return_value=receipt) as send:
            self.assertEqual(self.run_cli(*argv), receipt)
            send.assert_called_once_with(self.records, str(self.root), "selected", payload, user_approved=True, request_id="stable-key")
            with self.assertRaises(SwarmError) as err:
                cli.dispatch(cli.parse_args(["--controller", "unrelated", "handoff", *argv]), self.records)
            self.assertEqual(err.exception.code, "handoff_sender_invalid")
            self.assertEqual(send.call_count, 1)

    def test_wait_observes_one_receipt_until_delivery_is_known(self):
        with patch("autoswarm.handoff.status", side_effect=[{"delivery": {"state": "pending"}}, {"delivery": {"state": "completed"}}]) as status, \
                patch("autoswarm.handoff_cli.time.sleep"):
            result = self.run_cli("status", "--provider", "codex", "--cwd", str(self.root), "--receipt", "handoff-test", "--wait")
        self.assertEqual(result["delivery"]["state"], "completed")
        self.assertEqual(status.call_count, 2)
        status.assert_called_with(self.records, "handoff-test", workspace=str(self.root))

    def test_claude_and_dsh_use_the_selected_native_provider_and_support_untitled_sessions(self):
        for provider in ("claude-code", "dsh"):
            common = ["--provider", provider, "--cwd", str(self.root)]
            with self.subTest(provider=provider), patch("autoswarm.managed_handoff.find", return_value={"threads": [], "next_cursor": None}) as find, \
                    patch("autoswarm.managed_handoff.send", return_value={"receipt_id": "test"}) as send, \
                    patch("autoswarm.managed_handoff.status", return_value={"delivery": {"state": "completed"}}) as status:
                self.run_cli("find", *common, "--list")
                find.assert_called_once_with(self.records, str(self.root), "", cursor=None, provider=provider)
                with patch("sys.stdin", io.StringIO("resume this task")):
                    self.run_cli("send", *common, "--thread", "native-id", "--input", "-", "--request-id", "stable")
                send.assert_called_once_with(self.records, str(self.root), "native-id", "resume this task", provider=provider, user_approved=True, request_id="stable")
                self.run_cli("status", *common, "--receipt", "test")
                status.assert_called_once_with(self.records, "test", workspace=str(self.root), provider=provider)

    def test_cli_process_lists_scoped_managed_claude_and_dsh_sessions(self):
        parent = "call_" + "1" * 32
        entries = [(parent, None, "codex", "main"), ("call_" + "2" * 32, parent, "dsh", "existing-dsh"),
                   ("call_" + "3" * 32, parent, "claude-code", "existing-claude")]
        for aid, owner, provider, session in entries:
            write_json(self.records.call(aid) / "task.json", {"agent_id": aid, "controller_id": owner, "provider": provider,
                       "call_id": aid, "native_session_id": session, "workspace": str(self.root)})
            write_json(self.records.home / "agents" / aid / "agent.json", {"agent_id": aid, "owner_id": owner,
                       "call_id": aid, "title": "a project title"})
        env = dict(os.environ, AUTOSWARM_CALL_ID=parent, AUTOSWARM_HOME=str(self.records.home),
                   PYTHONPATH=str(Path(cli.__file__).resolve().parents[1]))
        for _, _, provider, session in entries[1:]:
            with self.subTest(provider=provider):
                driver = ("from unittest.mock import patch; from autoswarm.cli import main; "
                          "consent = patch('autoswarm.project_consent.confirm'); consent.start(); main()")
                output = subprocess.run([sys.executable, "-c", driver, "handoff", "find", "--provider", provider,
                                         "--title", "project"], env=env, cwd=self.root, capture_output=True, text=True, timeout=10, check=True)
                rows = json.loads(output.stdout)["data"]["threads"]
                self.assertEqual([r["id"] for r in rows], [session])

    def test_packaged_skill_mentions_the_lookup_and_receipt_commands(self):
        assets = Path(cli.__file__).parent / "assets"
        self.assertIn("handoff find --provider", (assets / "skill-template.md").read_text(encoding="utf-8"))
        self.assertIn("handoff send --provider", (assets / "skill-template.md").read_text(encoding="utf-8"))
        self.assertIn("handoff status --provider", (assets / "references/communication.md").read_text(encoding="utf-8"))
