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

    def test_desktop_selection_keeps_a_project_on_the_desktop_runtime(self):
        self.script(self.bin / "codex")
        config = {"providers": {"codex": {"runtime": "desktop"}}}
        with self.assertRaises(SwarmError) as error:
            command_for("codex", config)
        self.assertEqual(error.exception.code, "provider_unavailable")
        desktop = self.codex()
        self.assertEqual(command_for("codex", config), [desktop])
        config["providers"]["codex"]["command"] = ["/nonexistent/disabled"]
        with self.assertRaises(SwarmError) as error:
            command_for("codex", config)
        self.assertEqual(error.exception.code, "invalid_config")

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

    def electron(self, name, bundle_id, payload):
        contents = self.apps / (name + ".app") / "Contents"
        helper = self.bundle(contents.parent, bundle_id, f"Frameworks/{name} Helper.app/Contents/MacOS/{name} Helper")
        entry = contents / "Resources" / payload
        entry.parent.mkdir(parents=True)
        entry.write_text("fixture", encoding="utf-8")
        return helper, entry

    def test_dsh_runs_the_desktop_helper_and_archived_entry_with_the_appropriate_home(self):
        helper, archive = self.electron("DSH Desktop", "io.dsh.desktop", "app.asar")
        entry = str(archive / "node_modules/@deepseek-ai/dsh/lib/bin.js")
        expected = ["/usr/bin/env", "ELECTRON_RUN_AS_NODE=1"]
        with patch.dict(os.environ, {"DSH_HOME": ""}):
            routed = [*expected, "DSH_HOME=" + str(self.home / "Library/Application Support/dsh-desktop/harness")]
            self.assertEqual(invocation({"provider": "dsh"}, {}), [*routed, helper, entry, "--profile", "acp"])
        with patch.dict(os.environ, {"DSH_HOME": str(self.home / "isolated-dsh")}):
            self.assertEqual(command_for("dsh", {}), [*expected, helper, entry])
        archive.unlink()
        with self.assertRaises(SwarmError):
            command_for("dsh", {})

    def test_workbuddy_uses_the_bundled_node_runtime_without_node_on_path(self):
        helper, script = self.electron("WorkBuddy", "com.workbuddy.workbuddy", "app.asar.unpacked/cli/bin/codebuddy")
        expected = ["/usr/bin/env", "ELECTRON_RUN_AS_NODE=1", helper, str(script), "--acp"]
        self.assertEqual(invocation({"provider": "codebuddy"}, {}), expected)
        with self.assertRaises(SwarmError):
            command_for("codebuddy", {"providers": {"codebuddy": {"command": ["/disabled/no-codebuddy"]}}})

    def test_hermes_requires_its_managed_backend_with_an_identified_app(self):
        self.bundle(self.apps / "Hermes.app", "com.nousresearch.hermes", "MacOS/Hermes")
        with self.assertRaises(SwarmError):
            command_for("hermes", {})
        backend = self.script(self.home / ".hermes/hermes-agent/venv/bin/hermes")
        self.assertEqual(invocation({"provider": "hermes"}, {}), [backend, "acp"])

    def test_opencode_accepts_the_sidecar_only_in_the_correct_bundle(self):
        self.bundle(self.apps / "OpenCode.app", "unrelated", "Resources/opencode-cli")
        with self.assertRaises(SwarmError):
            command_for("opencode", {})
        expected = self.bundle(self.home / "Applications/OpenCode.app", "ai.opencode.desktop", "MacOS/opencode-cli")
        self.assertEqual(command_for("opencode", {}), [expected])
        current = self.script(self.home / "Applications/OpenCode.app/Contents/Resources/opencode-cli")
        self.assertEqual(command_for("opencode", {}), [current])

    def test_cursor_skips_incomplete_and_staging_directories_and_a_broken_path_launcher(self):
        root = self.home / "Library/Application Support/Cursor/User/globalStorage/anysphere.cursor-agent-worker"
        versions = root / "agent-cli/.local/share/cursor-agent/versions"
        self.script(self.bin / "cursor-agent", "exit 1")
        for name in (".tmp-2026.09.12-partial", "2026.09.10-partial", "2026.09.08-ok", "2026.8.31-old"):
            version = versions / name
            self.script(version / "cursor-agent", "exit 1" if name.endswith("partial") else "echo version")
            if not name.endswith("partial"):
                self.script(version / "node")
                (version / "index.js").write_text("// fixture", encoding="utf-8")
        self.assertEqual(invocation({"provider": "cursor"}, {}), [str(versions / "2026.09.08-ok/cursor-agent"), "acp"])

    def test_version_probe_validates_the_entire_launcher_prefix(self):
        from autoswarm.macos_runtimes import prefer_working_command
        runner = self.script(self.home / "bin/node", 'test "$1" = "--version"')
        valid = [self.script(self.home / "app/bundled")]
        self.assertEqual(prefer_working_command("dsh", [runner, "missing-entry.js"], valid), valid)
