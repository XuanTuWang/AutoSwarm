import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autoswarm.providers import command_for, discover, invocation
from autoswarm.records import SwarmError


@unittest.skipIf(os.name == "nt", "macOS executable fixtures use POSIX scripts")
class MacDesktopRuntimes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.apps = Path(tmp.name) / "Applications"
        self.bin = Path(tmp.name) / "bin"
        self.bin.mkdir()
        for setting in (patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.bin)}),
                        patch("autoswarm.providers.sys.platform", "darwin"),
                        patch("autoswarm.macos_runtimes.APPLICATIONS", self.apps)):
            setting.start()
            self.addCleanup(setting.stop)

    def script(self, path, body="echo version"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)
        return str(path)

    def bundle(self, path, bundle_id, executable):
        contents = path / "Contents"
        contents.mkdir(parents=True)
        (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle_id}))
        return self.script(contents / executable)

    def codex(self):
        return self.bundle(self.apps / "ChatGPT.app", "com.openai.codex",
                           "Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")

    def test_gui_only_discovery_and_task_launch_use_same_bundled_codex(self):
        command = self.codex()
        self.assertEqual(command_for("codex", {}), [command])
        agent, = discover({}, ["codex"])
        self.assertTrue(agent["available"])
        self.assertEqual(agent["command"], [command])
        self.assertEqual(invocation({"provider": "codex"}, {})[:2], [command, "app-server"])

    def test_newest_complete_desktop_managed_claude(self):
        root = self.home / "Library/Application Support/Claude/claude-code"
        for name in ("2.1.9", "2.1.10", "2.1.11"):
            binary = self.bundle(root / name / "hash/claude.app", "com.anthropic.claude-code", "MacOS/claude")
            if name == "2.1.10":
                expected = binary
            if name == "2.1.11":
                Path(binary).chmod(0o644)
        self.assertEqual(command_for("claude", {}), [expected])

    def test_valid_path_wins_and_version_is_checked_once(self):
        self.codex()
        log = self.bin / "probes"
        command = self.script(self.bin / "codex", f'echo "$1" >> "{log}"')
        with patch("autoswarm.macos_runtimes.time.monotonic", return_value=100):
            self.assertEqual(command_for("codex", {}), [command])
            self.assertEqual(invocation({"provider": "codex"}, {})[0], command)
        self.assertEqual(log.read_text().splitlines(), ["--version"])

    def test_broken_path_only_receives_version_check_and_falls_back_before_launch(self):
        desktop = self.codex()
        log = self.bin / "broken-probes"
        self.script(self.bin / "codex", f'echo "$1" >> "{log}"\nexit 1')
        self.assertEqual(invocation({"provider": "codex"}, {})[:2], [desktop, "app-server"])
        self.assertEqual(log.read_text().splitlines(), ["--version"])
        healthy = self.script(self.home / "bin/codex")
        with patch.dict(os.environ, {"PATH": os.pathsep.join([str(self.bin), str(Path(healthy).parent)])}):
            self.assertEqual(command_for("codex", {}), [healthy])

    def test_explicit_override_and_disabled_path_never_trigger_fallback(self):
        self.codex()
        with self.assertRaises(SwarmError) as caught:
            command_for("codex", {"providers": {"codex": {"command": [str(self.bin / "missing")]}}})
        self.assertEqual(caught.exception.code, "provider_unavailable")
        custom = self.script(self.bin / "custom", "exit 1")
        self.assertEqual(command_for("codex", {"providers": {"codex": {"command": [custom, "extra"]}}}),
                         [custom, "extra"])

    def test_unrelated_app_is_not_a_codex_runtime(self):
        self.bundle(self.apps / "ChatGPT.app", "com.openai.chat", "Resources/codex")
        with self.assertRaises(SwarmError) as caught:
            command_for("codex", {})
        self.assertEqual(caught.exception.code, "provider_unavailable")
