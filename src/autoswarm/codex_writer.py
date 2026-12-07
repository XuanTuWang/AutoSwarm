"""Read the native writer lock for a selected local Codex thread without acquiring it."""
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys

from . import platform
from .records import read_json


def _darwin_holder(fd, path):
    import fcntl

    # Darwin struct flock: off_t start, off_t len, pid_t pid, short type, short whence.
    query = struct.pack("=qqihh", 0, 0, 0, fcntl.F_RDLCK, os.SEEK_SET)
    result = fcntl.fcntl(fd, fcntl.F_GETLK, query)
    _, _, pid, kind, _ = struct.unpack("=qqihh", result)
    if kind == fcntl.F_UNLCK:
        return False, None
    if pid > 0:
        return True, pid
    # Codex's flock is descriptor-owned: Darwin reports a conflict with PID -1.
    # lsof has no lock flag for it either. Attribute only a unique writable opener.
    try:
        listing = subprocess.run(["/usr/sbin/lsof", "-nP", "-Fpfa", str(path)],
                                 capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return True, None
    candidates = set()
    pid = None
    for line in listing.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line in {"au", "aw"} and pid:
            candidates.add(pid)
    if listing.returncode == 0 and len(candidates) == 1:
        return True, candidates.pop()
    return True, None


def _linux_holder(fd):
    info = os.fstat(fd)
    identity = os.major(info.st_dev), os.minor(info.st_dev), info.st_ino
    for row in Path("/proc/locks").read_text().splitlines():
        fields = row.split()
        if len(fields) < 8 or fields[3] != "WRITE":
            continue
        major, minor, inode = fields[5].split(":")
        if (int(major, 16), int(minor, 16), int(inode)) == identity:
            pid = int(fields[4])
            return True, pid if pid > 0 else None
    return False, None


def _process(pid):
    proc = subprocess.run(["/bin/ps", "-o", "ppid=,comm=", "-p", str(pid)],
                          capture_output=True, text=True, timeout=1)
    if proc.returncode or not proc.stdout.strip():
        return None
    parent, executable = proc.stdout.strip().split(None, 1)
    return int(parent), executable


def _owner(records, pid):
    if not pid:
        return "unknown"
    process = _process(pid)
    if process is None:
        return "unknown"
    parent, executable = process
    for path in (records.home / "calls").glob("call_*/handle.json"):
        handle = read_json(path, {})
        if (isinstance(handle, dict) and handle.get("child_pid") == pid and handle.get("pid") == parent
                and handle.get("identity") and platform.identity(parent) == handle["identity"]):
            return "autoswarm"
    # A standalone launch of the App's bundled codex under Python or a shell is
    # a different writer. Require a chain of App helpers back to the GUI process.
    for _ in range(16):
        if not any(bundle in executable for bundle in ("/ChatGPT.app/", "/Codex.app/")):
            return "other"
        if executable.endswith(("/ChatGPT.app/Contents/MacOS/ChatGPT", "/Codex.app/Contents/MacOS/Codex")):
            return "chatgpt_app"
        if parent <= 1 or parent == pid:
            return "other"
        pid = parent
        process = _process(pid)
        if process is None:
            return "unknown"
        parent, executable = process
    return "unknown"


def writer_status(records, thread_id):
    """Return the current writer observation. Unknown is distinct from an idle thread."""
    unknown = {"busy": None, "owner": "unknown"}
    if (not isinstance(thread_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", thread_id)
            or sys.platform not in {"darwin", "linux"}):
        return unknown
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    path = home / "thread-writer-locks" / (thread_id + ".lock")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"busy": False, "owner": "none"}
    except OSError:
        return unknown
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return unknown
        busy, pid = _darwin_holder(fd, path) if sys.platform == "darwin" else _linux_holder(fd)
        if not os.path.samestat(os.fstat(fd), path.stat(follow_symlinks=False)):
            return unknown
        if not busy:
            return {"busy": False, "owner": "none"}
        try:
            owner = _owner(records, pid)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            owner = "unknown"
        return {"busy": True, "owner": owner}
    except (OSError, ValueError):
        return unknown
    finally:
        os.close(fd)
