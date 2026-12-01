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


def _bundles(home: Path, name: str, identifier: str):
    for directory in (home / "Applications", APPLICATIONS):
        app = directory / name
        if _bundle_id(app) == identifier:
            yield app / "Contents"


def desktop_runtime(binary: str, home: Path) -> list[str] | None:
    if binary == "codex":
        for directory in (home / "Applications", APPLICATIONS):
            for name in ("Codex.app", "ChatGPT.app"):
                app = directory / name
                if _bundle_id(app) == "com.openai.codex":
                    for relative in ("Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex", "Resources/codex"):
                        executable = app / "Contents" / relative
                        if _executable(executable):
                            return [str(executable)]
    elif binary == "claude":
        root = home / "Library/Application Support/Claude/claude-code"
        versions = [path for path in root.glob("*") if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", path.name)]
        for version in sorted(versions, key=lambda path: tuple(map(int, path.name.split("."))), reverse=True):
            for app in sorted(version.glob("*/claude.app")):
                executable = app / "Contents/MacOS/claude"
                if _bundle_id(app) == "com.anthropic.claude-code" and _executable(executable):
                    return [str(executable)]
    elif binary == "cursor-agent":
        from .providers import _version_key
        root = home / "Library/Application Support/Cursor/User/globalStorage/anysphere.cursor-agent-worker/agent-cli"
        versions = root / ".local/share/cursor-agent/versions"
        # The desktop updater leaves partial .tmp-* directories next to complete releases.
        for folder in sorted(versions.glob("[0-9][0-9][0-9][0-9].*"), key=_version_key, reverse=True):
            launcher = folder / "cursor-agent"
            if _executable(launcher) and _executable(folder / "node") and (folder / "index.js").is_file():
                return [str(launcher)]
    elif binary == "opencode":
        for contents in _bundles(home, "OpenCode.app", "ai.opencode.desktop"):
            for relative in ("Resources/opencode-cli", "MacOS/opencode-cli"):
                if _executable(contents / relative):
                    return [str(contents / relative)]
    elif binary == "hermes":
        runtime = home / ".hermes/hermes-agent/venv/bin/hermes"
        if _executable(runtime) and any(_bundles(home, "Hermes.app", "com.nousresearch.hermes")):
            return [str(runtime)]
    elif binary in {"dsh", "codebuddy"}:
        if binary == "dsh":
            product, identifier = "DSH Desktop", "io.dsh.desktop"
            entry = "app.asar/node_modules/@deepseek-ai/dsh/lib/bin.js"
        else:
            product, identifier = "WorkBuddy", "com.workbuddy.workbuddy"
            entry = "app.asar.unpacked/cli/bin/codebuddy"
        for contents in _bundles(home, product + ".app", identifier):
            helper = contents / "Frameworks" / f"{product} Helper.app/Contents/MacOS/{product} Helper"
            resources = contents / "Resources"
            # DSH's entry lives inside the Electron archive; the OS sees the archive as one file.
            payload = resources / ("app.asar" if binary == "dsh" else entry)
            if _executable(helper) and payload.is_file():
                env = ["/usr/bin/env", "ELECTRON_RUN_AS_NODE=1"]
                if binary == "dsh" and not os.environ.get("DSH_HOME"):
                    env.append("DSH_HOME=" + str(home / "Library/Application Support/dsh-desktop/harness"))
                return [*env, str(helper), str(resources / entry)]
    return None


@lru_cache(maxsize=32)
def _version_works(command: tuple[str, ...], modified: int, search_path: str, interval: int) -> bool:
    # All arguments are part of the cache key. Recheck after upgrades, PATH
    # changes, or a short interval (npm may repair a dependency in place).
    try:
        result = subprocess.run([*command, "--version"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def prefer_working_command(binary: str, first: list[str] | None, desktop: list[str]) -> list[str]:
    if not first:
        return desktop
    # A stale npm launcher can exist on PATH even after its native payload has
    # gone. Check before running an agent; never retry a dispatched task.
    search_path = os.environ.get("PATH", os.defpath)
    checked = set()
    for directory in (None, *os.get_exec_path()):
        candidate = first[0] if directory is None else shutil.which(binary, path=directory)
        if not candidate:
            continue
        argv = tuple(first) if directory is None else (candidate,)
        if argv in checked:
            continue
        checked.add(argv)
        path = Path(candidate)
        try:
            if len(argv) == len(desktop) == 1 and path.samefile(desktop[0]):
                return desktop
            if _version_works(argv, path.stat().st_ctime_ns, search_path, int(time.monotonic() // 30)):
                return list(argv)
        except OSError:
            continue
    return desktop
