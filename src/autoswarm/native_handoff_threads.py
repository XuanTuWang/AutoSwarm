"""Project-scoped session metadata from the agents' public local interfaces."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from . import __version__, engine, hosts
from .models import _Lines, _rpc
from .providers import command_for, invocation
from .records import SwarmError


def _same_cwd(value, workspace):
    if not isinstance(value, str) or not Path(value).is_absolute():
        return False
    try:
        return Path(value).resolve() == Path(workspace)
    except (OSError, ValueError, RuntimeError):
        return False


def _row(session, title, updated, workspace):
    return {"id": session, "title": title if isinstance(title, str) else "",
            "workspace": workspace, "updated_at": updated}


def _dsh(records, workspace, cursor):
    command = invocation({"provider": "dsh", "workspace": workspace, "prompt": ""}, records.config())
    with _Lines(command, cwd=workspace, timeout=25) as peer:
        init = _rpc(peer, 1, "initialize", {"protocolVersion": 1, "clientCapabilities": {},
                    "clientInfo": {"name": "autoswarm", "version": __version__}}, reply_to_requests=True)
        capabilities = init.get("agentCapabilities", {}).get("sessionCapabilities", {})
        if init.get("protocolVersion") != 1 or "list" not in capabilities:
            raise SwarmError("native_history_unsupported", "This DSH does not advertise ACP session/list")
        params = {"cwd": workspace}
        if cursor is not None:
            params["cursor"] = cursor
        page = _rpc(peer, 2, "session/list", params, reply_to_requests=True)
    rows = [_row(s["sessionId"], s.get("title"), s.get("updatedAt"), workspace)
            for s in page.get("sessions", []) if isinstance(s, dict) and isinstance(s.get("sessionId"), str)
            and s["sessionId"] and _same_cwd(s.get("cwd"), workspace)]
    return rows, page.get("nextCursor")


def _claude_agents(records, workspace):
    command = command_for("claude-code", records.config())
    try:
        result = subprocess.run([*command, "agents", "--json", "--all", "--cwd", workspace],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                                timeout=12, cwd=workspace)
        rows = json.loads(result.stdout) if result.returncode == 0 else None
        # Some Claude versions use "agents" for agent definitions. That list
        # cannot establish that the requested session has no active writer.
        if isinstance(rows, list) and all(
            isinstance(r, dict) and r.get("kind") in ("interactive", "background")
            and isinstance(r.get("cwd"), str) and Path(r["cwd"]).is_absolute() for r in rows
        ):
            return [r for r in rows if _same_cwd(r.get("cwd"), workspace)]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None  # Old CLIs cannot establish whether another terminal owns the thread.


def _claude(records, workspace, cursor):
    agents = _claude_agents(records, workspace)
    rows = {}
    try:
        from claude_agent_sdk import list_sessions
    except ImportError:
        if agents is None:
            raise SwarmError("native_history_unavailable", "Claude Code session discovery is unavailable") from None
    else:
        for session in list_sessions(directory=workspace, include_worktrees=False):
            if _same_cwd(session.cwd, workspace) and session.session_id:
                # SDK summary may fall back to the first prompt of an untitled thread.
                rows[session.session_id] = _row(session.session_id, session.custom_title, session.last_modified, workspace)
    for session in agents or []:
        sid = session.get("sessionId")
        if isinstance(sid, str) and sid:
            saved = rows.get(sid)
            if not saved or not saved["title"]:
                rows[sid] = _row(sid, session.get("name"), session.get("startedAt"), workspace)
    ids = sorted(s for s in rows if cursor is None or s > cursor)
    return [rows[s] for s in ids[:50]], ids[49] if len(ids) > 50 else None


def find(records, workspace, title="", cursor=None, *, provider):
    try:
        if provider == "dsh":
            rows, following = _dsh(records, workspace, cursor)
        elif provider == "claude-code":
            rows, following = _claude(records, workspace, cursor)
        else:
            raise SwarmError("invalid_provider", "Select Claude Code or DSH")
    except SwarmError as error:
        if error.code != "catalog_unavailable":
            raise
        raise SwarmError("native_history_unavailable", "The agent did not return its project sessions") from error
    if following is not None and (not isinstance(following, str) or not following or following == cursor):
        raise SwarmError("invalid_thread_list", "Invalid native session list cursor")
    return {"threads": [row for row in rows if title.casefold() in row["title"].casefold()], "next_cursor": following}


def require_thread(records, workspace, thread_id, *, provider):
    cursor, seen = None, set()
    while True:
        page = find(records, workspace, "", cursor, provider=provider)
        for row in page["threads"]:
            if row["id"] == thread_id:
                return row
        cursor = page["next_cursor"]
        if cursor is None or cursor in seen:
            raise SwarmError("thread_not_found", "The chosen thread is not visible in this project")
        seen.add(cursor)


def dispatch(records, workspace, thread_id, prompt, *, provider, source, receipt_id, agent_id=None):
    if provider == "claude-code":
        # Claude documents transcript loss when two independent terminals resume one session.
        # A running foreground process (even one marked idle) still owns its terminal.
        active = _claude_agents(records, workspace)
        if active is None:
            raise SwarmError("native_history_unsupported", "This Claude Code cannot check for an existing writer")
        if any((not s.get("sessionId") or s["sessionId"] == thread_id) and
               (s.get("pid") or s.get("status") in {"busy", "waiting", "idle"} or
                s.get("state") in {"working", "blocked"}) for s in active):
            raise SwarmError("native_session_busy", "The original Claude Code client still owns this conversation")
    message = hosts.result_message({"kind": "project_handoff", "from": "AutoSwarm agent " + source["agent_id"],
                                    "content": prompt}, records.home)
    call = engine.start_call(records, provider, message, workspace, controller=source["agent_id"], agent_id=agent_id,
                             native_session_id=thread_id, return_mode="wait", delegate_approvals=False,
                             include_mentioned_attachments=False)
    return {"call_id": call["call_id"], "agent_id": call["agent_id"], "state": "pending"}
