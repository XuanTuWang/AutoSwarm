"""Resolve the native runtimes shipped or managed by macOS desktop apps."""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from xml.parsers.expat import ExpatError


APPLICATIONS = Path("/Applications")


def _bundle_id(app: Path) -> str | None:
    try:
        with (app / "Contents/Info.plist").open("rb") as info:
            value = plistlib.load(info)
        return value.get("CFBundleIdentifier") if isinstance(value, dict) else None
    except (OSError, plistlib.InvalidFileException, ValueError, ExpatError):
        return None


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def desktop_runtime(binary: str, home: Path) -> Path | None:
    if binary == "codex":
        for root in (home / "Applications", APPLICATIONS):
            for name in ("Codex.app", "ChatGPT.app"):
                app = root / name
                if _bundle_id(app) != "com.openai.codex":
                    continue
                resources = app / "Contents/Resources"
                for relative in ("codex-cli/CodexCLI.app/Contents/MacOS/codex", "codex"):
                    if _executable(resources / relative):
                        return resources / relative
    elif binary == "claude":
        root = home / "Library/Application Support/Claude/claude-code"
        versions = [path for path in root.glob("*") if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", path.name)]
        for version in sorted(versions, key=lambda path: tuple(map(int, path.name.split("."))), reverse=True):
            for app in sorted(version.glob("*/claude.app")):
                executable = app / "Contents/MacOS/claude"
                if _bundle_id(app) == "com.anthropic.claude-code" and _executable(executable):
                    return executable
    return None


@lru_cache(maxsize=32)
def _version_works(command: str, modified: int, search_path: str, interval: int) -> bool:
    # All arguments are part of the cache key. Recheck after upgrades, PATH
    # changes, or a short interval (npm may repair a dependency in place).
    try:
        result = subprocess.run([command, "--version"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def prefer_working_command(binary: str, first: list[str] | None, desktop: Path) -> list[str]:
    if not first:
        return [str(desktop)]
    # A stale npm launcher can exist on PATH even after its native payload has
    # gone. Check before running an agent; never retry a dispatched task.
    search_path = os.environ.get("PATH", os.defpath)
    checked = set()
    for directory in (None, *os.get_exec_path()):
        candidate = first[0] if directory is None else shutil.which(binary, path=directory)
        if not candidate or candidate in checked:
            continue
        checked.add(candidate)
        path = Path(candidate)
        try:
            if path.samefile(desktop) or _version_works(candidate, path.stat().st_ctime_ns,
                                                        search_path, int(time.monotonic() // 30)):
                return [candidate]
        except OSError:
            continue
    return [str(desktop)]
