"""Watch an explicitly queued follow-up independently of its sending client."""
import re
import subprocess
import sys
import threading
import time

from . import __version__, engine, handoff, platform
from .models import _Lines, _rpc
from .providers import invocation
from .records import Records, SwarmError, read_json, write_json


def check_writer(records, *, workspace, thread_id):
    """Ask Codex for this exact writer without starting a turn or storing another failed call."""
    command = invocation({"provider": "codex"}, records.config())
    with _Lines(command) as lines:
        _rpc(lines, 1, "initialize", {"clientInfo": {"name": "autoswarm", "version": __version__}})
        lines.send({"method": "initialized", "params": {}})
        try:
            response = _rpc(lines, 2, "thread/resume", {"threadId": thread_id, "cwd": workspace, "excludeTurns": True})
        except SwarmError as error:
            if "already has an active writer" in str(error).lower():
                raise SwarmError("native_session_busy", "Codex still holds the selected thread") from error
            raise SwarmError("native_session_unavailable", "Could not verify the selected Codex writer") from error
        if (response.get("thread") or {}).get("id") != thread_id:
            raise SwarmError("native_session_mismatch", "Codex did not resume the selected thread")


def _path(records, sender, receipt, bucket):
    if (bucket not in {"handoffs", "managed-handoffs"} or not re.fullmatch(r"(?:main|call)_[a-f0-9]{32}", sender)
            or not re.fullmatch(r"handoff_[a-f0-9]{32}", receipt)):
        raise SwarmError("handoff_not_found", "Unknown handoff receipt")
    return records.home / bucket / sender / (receipt + ".json")


def start(records, sender, receipt, bucket="handoffs"):
    path = _path(records, sender, receipt, bucket)
    # Probe the worker lease so routine polls and idempotent requests avoid extra processes.
    try:
        with platform.session_lease(path.with_suffix(".worker.lock")):
            pass
    except SwarmError as error:
        if error.code == "session_busy":
            return
        raise
    env = engine.runtime_env(records)
    for key in ("AUTOSWARM_CALL_ID", "AUTOSWARM_PARENT", "CODEX_THREAD_ID", "CLAUDE_SESSION_ID", "CLAUDECODE"):
        env.pop(key, None)
    process = platform.start_detached([sys.executable, "-m", "autoswarm.handoff_queue", sender, receipt, bucket],
                                      env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    threading.Thread(target=process.wait, daemon=True).start()


def _step(records, path):
    with platform.bookkeeping_lease(path.with_suffix(".lock")):
        entry = read_json(path)
        if entry and "requested_destination" in entry:
            from . import routed_handoff
            return entry["state"] in routed_handoff.ACTIVE and routed_handoff.refresh(records, path, entry)
        if not entry or entry.get("state") not in {"queued", "pending"}:
            return False
        if entry["state"] == "pending":
            state = handoff._call_state(records, entry)
            if state["state"] == "pending":
                if entry["expires_at"] > time.time():
                    return True
                state = {"state": "unknown", "error_code": "native_delivery_uncertain"}
            entry.update(state)
            if state["state"] != "queued":
                entry.pop("prompt", None)
                write_json(path, entry)
                return False
            entry.pop("call_id", None)
            write_json(path, entry)
        if entry["expires_at"] <= time.time():
            entry.update(state="expired", error_code="handoff_expired")
        else:
            try:
                with handoff.thread_lease(records, entry["thread_id"]):
                    target = handoff._selected(records, entry)
                    saved = handoff._attempt(records, path, entry, target)
                    return saved["state"] in {"queued", "pending"}
            except (SwarmError, OSError, ValueError) as error:
                # Validation occurs before dispatch. Changed account visibility, workspace or ownership
                # requires a new human selection; it is never an invitation to select a replacement.
                entry.update(state="not_sent", error_code=getattr(error, "code", "native_session_unavailable"))
        entry.pop("prompt", None)
        write_json(path, entry)
        return False


def run(records, sender, receipt, bucket="handoffs"):
    path = _path(records, sender, receipt, bucket)
    step = _step
    if bucket == "managed-handoffs":
        from .managed_handoff import native_queue_step
        step = native_queue_step
    try:
        lease = platform.session_lease(path.with_suffix(".worker.lock"))
    except SwarmError as error:
        if error.code == "session_busy":
            return
        raise
    with lease:
        delay = 1
        while path.is_file():
            time.sleep(delay)
            if not step(records, path):
                return
            delay = min(delay * 2, 30)


if __name__ == "__main__":
    run(Records(), *sys.argv[1:])
