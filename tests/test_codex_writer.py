"""Native thread ownership queries never acquire or create a writer lock."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from autoswarm import codex_writer, platform
from autoswarm.records import Records, write_json


class CodexWriterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"CODEX_HOME": str(self.root / "codex")})
        env.start()
        self.addCleanup(env.stop)
        self.records = Records(self.root / "swarm")
        self.locks = self.root / "codex" / "thread-writer-locks"

    @unittest.skipUnless(sys.platform in {"darwin", "linux"}, "native Unix lock inspection")
    def test_missing_stale_and_unsafe_locks(self):
        idle = {"busy": False, "owner": "none"}
        unknown = {"busy": None, "owner": "unknown"}
        self.assertEqual(codex_writer.writer_status(self.records, "thread-9"), idle)
        self.assertFalse(self.locks.exists())
        self.locks.mkdir(parents=True)
        stale = self.locks / "thread-9.lock"
        stale.write_bytes(b"")
        stamp = stale.stat().st_mtime_ns
        self.assertEqual(codex_writer.writer_status(self.records, "thread-9"), idle)
        self.assertEqual(stale.stat().st_mtime_ns, stamp)
        (self.locks / "link.lock").symlink_to(stale)
        for value in ("../thread-9", "link", "", None):
            with self.subTest(value=value):
                self.assertEqual(codex_writer.writer_status(self.records, value), unknown)

    @unittest.skipUnless(sys.platform in {"darwin", "linux"}, "native Unix lock inspection")
    def test_real_process_lock_and_verified_managed_child(self):
        self.locks.mkdir(parents=True)
        lock = self.locks / "selected.lock"
        peer = ("import fcntl, sys\n"
                "with open(sys.argv[1], 'a+b') as lock:\n"
                "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
                "    print('ready', flush=True)\n"
                "    sys.stdin.readline()\n")
        with subprocess.Popen([sys.executable, "-c", peer, str(lock)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline(), "ready\n")
                status = lambda: codex_writer.writer_status(self.records, "selected")
                self.assertEqual(status(), {"busy": True, "owner": "other"})
                handle = self.records.home / "calls" / "call_abcd" / "handle.json"
                entry = {"pid": os.getpid(), "child_pid": child.pid, "identity": "stale"}
                write_json(handle, entry)
                self.assertEqual(status()["owner"], "other")
                write_json(handle, {**entry, "identity": platform.identity(os.getpid())})
                self.assertEqual(status(), {"busy": True, "owner": "autoswarm"})
                self.assertEqual(lock.stat().st_size, 0)
            finally:
                child.communicate("\n", timeout=5)
        self.assertEqual(codex_writer.writer_status(self.records, "selected"), {"busy": False, "owner": "none"})

    def test_app_ancestry_distinguishes_an_independently_launched_bundled_cli(self):
        app = "/Applications/ChatGPT.app/Contents/"
        server = app + "Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
        parents = {90: (80, server), 80: (70, app + "Frameworks/Codex Framework.framework/Helpers/bridge"),
                   70: (1, app + "MacOS/ChatGPT")}
        with patch.object(codex_writer, "_process", side_effect=parents.get):
            self.assertEqual(codex_writer._owner(self.records, 90), "chatgpt_app")
            parents[80] = (70, "/usr/bin/python3")
            self.assertEqual(codex_writer._owner(self.records, 90), "other")
            self.assertEqual(codex_writer._owner(self.records, 99), "unknown")

    @unittest.skipUnless(sys.platform == "darwin", "Darwin descriptor-owned flock")
    def test_ambiguous_openers_leave_busy_owner_unknown(self):
        import fcntl
        import struct
        conflict = struct.pack("=qqihh", 0, 0, -1, fcntl.F_WRLCK, os.SEEK_SET)
        output = subprocess.CompletedProcess([], 0, "p10\nf8\nau\np20\nf9\naw\n", "")
        with patch.object(fcntl, "fcntl", return_value=conflict), patch.object(subprocess, "run", return_value=output):
            self.assertEqual(codex_writer._darwin_holder(10, self.root / "file"), (True, None))
