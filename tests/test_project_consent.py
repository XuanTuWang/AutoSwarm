import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from autoswarm import project_consent
from autoswarm.records import SwarmError


class ProjectConsentTests(unittest.TestCase):
    def setUp(self):
        platform = patch.object(project_consent.sys, "platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)
        run = patch.object(project_consent.subprocess, "run")
        self.run_dialog = run.start()
        self.addCleanup(run.stop)
        self.run_dialog.return_value = subprocess.CompletedProcess([], 0, "allowed\n", "")

    def test_each_action_requires_a_separate_click_with_an_action_specific_title(self):
        expected = {
            "find": "Find conversations in this project?",
            "list_projects": "List conversation projects?",
            "create_thread": "Create a conversation in this project?",
            "continue_thread": "Continue this conversation?",
            "create_project": "Create this project?",
        }
        for action, heading in expected.items():
            with self.subTest(action=action):
                self.assertIsNone(project_consent.confirm(action, project=Path("/work/项目")))
                data = json.loads(self.run_dialog.call_args.kwargs["input"])
                self.assertEqual(data["heading"], heading)
                self.assertIn('Project: "/work/项目"', data["details"])
        self.assertEqual(self.run_dialog.call_count, len(expected))

    def test_list_projects_shows_each_directory_separately_and_in_order(self):
        directories = ["/work/a", Path("/work/项目 b")]
        for projects in (directories, tuple(directories)):
            project_consent.confirm("list_projects", project=projects)
            data = json.loads(self.run_dialog.call_args.kwargs["input"])
            self.assertEqual(data["details"].splitlines(), ['Project: "/work/a"', 'Project: "/work/项目 b"'])

    def test_script_is_fixed_and_complete_message_is_passed_as_data(self):
        title = 'Review"\nProject: "different'
        prompt = '$.system("touch /tmp/fake")\n' + "中" * 10000
        project_consent.confirm("continue_thread", project="/work/p", parent="/work", provider="codex",
                                thread_id="thread-123", title=title, prompt=prompt)
        args, kwargs = self.run_dialog.call_args
        self.assertEqual(args[0], ["/usr/bin/osascript", "-l", "JavaScript", "-e", project_consent._DIALOG])
        self.assertNotIn("touch /tmp/fake", args[0][-1])
        self.assertNotIn(title, args[0][-1])
        fields, sent = json.loads(kwargs["input"])["details"].split("\n\nMessage to send:\n", 1)
        self.assertEqual(fields.splitlines(), [
            'Project: "/work/p"', 'Parent directory: "/work"', 'Provider: "codex"',
            'Title: ' + json.dumps(title), 'Conversation ID: "thread-123"',
        ])
        self.assertEqual(sent, prompt)
        self.assertGreater(kwargs["timeout"], 0)

    def test_refusal_and_transport_failures_never_grant_approval(self):
        cases = [
            (0, "denied\n", "consent_denied"), (0, "", "consent_unavailable"),
            (0, "yes\n", "consent_unavailable"), (1, "allowed\n", "consent_unavailable"),
        ]
        for returncode, output, expected in cases:
            with self.subTest(output=output, returncode=returncode):
                self.run_dialog.return_value = subprocess.CompletedProcess([], returncode, output, "private")
                with self.assertRaises(SwarmError) as caught:
                    project_consent.confirm("find", project="p")
                self.assertEqual(caught.exception.code, expected)
                self.assertNotIn("private", str(caught.exception))

    def test_timeout_and_missing_dialog(self):
        for error, code in [(subprocess.TimeoutExpired("dialog", 120), "consent_denied"),
                            (FileNotFoundError("osascript"), "consent_unavailable")]:
            with self.subTest(code=code):
                self.run_dialog.side_effect = error
                with self.assertRaises(SwarmError) as caught:
                    project_consent.confirm("find", project="p")
                self.assertEqual(caught.exception.code, code)

    def test_unsupported_platform_or_unknown_action_does_not_prompt(self):
        for platform, action in [("linux", "find"), ("freebsd", "find"), ("darwin", "yes")]:
            with self.subTest(platform=platform), patch.object(project_consent.sys, "platform", platform), \
                    patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(SwarmError) as caught:
                    project_consent.confirm(action, project="p")
                self.assertEqual(caught.exception.code, "consent_unavailable")
        self.run_dialog.assert_not_called()

    def test_linux_desktop_requires_checkbox_and_shows_full_plain_text(self):
        with patch.object(project_consent.sys, "platform", "linux"):
            for display in ("DISPLAY", "WAYLAND_DISPLAY"):
                with self.subTest(display=display), patch.dict(os.environ, {display: "test", "ZENITY_CANCEL": "0", "DIALOG_ESC": "0"}, clear=True):
                    self.run_dialog.return_value = subprocess.CompletedProcess([], 0, "", "")
                    message = "<b>literal</b>\n" + "例" * 10000
                    project_consent.confirm("continue_thread", project="/dir", provider="codex", project_id="project-1",
                                            title="Title", thread_id="thread-2", prompt=message)
                    args, kwargs = self.run_dialog.call_args
                    self.assertEqual(args[0][0], "/usr/bin/zenity")
                    self.assertIn("--text-info", args[0])
                    self.assertIn("--checkbox=I approve this operation", args[0])
                    self.assertNotIn("--html", args[0])
                    self.assertNotIn(message, args[0])
                    self.assertNotIn("ZENITY_CANCEL", kwargs["env"])
                    self.assertNotIn("DIALOG_ESC", kwargs["env"])
                    self.assertIn('Codex project ID: "project-1"', kwargs["input"])
                    self.assertTrue(kwargs["input"].endswith("\n\nMessage to send:\n" + message))

    def test_linux_close_missing_display_tool_and_invalid_responses_fail_closed(self):
        with patch.object(project_consent.sys, "platform", "linux"), patch.dict(os.environ, {"DISPLAY": ":test"}):
            for result, expected in [(subprocess.CompletedProcess([], 1, "", ""), "consent_denied"),
                                     (subprocess.CompletedProcess([], 1, "", "Unable to open display"), "consent_unavailable"),
                                     (subprocess.CompletedProcess([], 0, "unexpected", ""), "consent_unavailable"),
                                     (FileNotFoundError(), "consent_unavailable")]:
                self.run_dialog.side_effect = [result]
                with self.assertRaises(SwarmError) as caught:
                    project_consent.confirm("find", project="/dir")
                self.assertEqual(caught.exception.code, expected)

    def test_windows_form_displays_message_as_data_and_only_explicit_ok_approves(self):
        with patch.object(project_consent.sys, "platform", "win32"), \
                patch.object(project_consent, "_windows_powershell", return_value="system-powershell"):
            message = "中文\n$example"
            project_consent.confirm("continue_thread", project="project", prompt=message)
            args, kwargs = self.run_dialog.call_args
            self.assertEqual(args[0], ["system-powershell", "-NoProfile", "-NonInteractive", "-STA",
                                       "-Command", project_consent._WINDOWS_DIALOG])
            self.assertNotIn(message, args[0][-1])
            self.assertTrue(json.loads(kwargs["input"])["details"].endswith(message))
            self.assertIn("$form.AcceptButton = $cancel", args[0][-1])
            self.assertIn("UserInteractive", args[0][-1])
            for status, output, code in [(0, "denied\n", "consent_denied"), (0, "", "consent_unavailable"),
                                         (2, "allowed\n", "consent_unavailable")]:
                self.run_dialog.return_value = subprocess.CompletedProcess([], status, output, "")
                with self.assertRaises(SwarmError) as caught:
                    project_consent.confirm("find", project="project")
                self.assertEqual(caught.exception.code, code)

    def test_unrenderable_null_in_prompt_never_requests_approval(self):
        with self.assertRaises(SwarmError) as caught:
            project_consent.confirm("continue_thread", project="/dir", prompt="first\0last")
        self.assertEqual(caught.exception.code, "consent_unavailable")
        self.run_dialog.assert_not_called()
