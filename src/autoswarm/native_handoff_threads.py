"""Project-scoped session metadata from the agents' public local interfaces."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

from . import __version__, engine, hosts
from .models import _Lines, _rpc
from .providers import ACP_PROVIDERS, command_for, invocation, opencode_environment
from .records import SwarmError


# The two AutoSwarm-owned bridges implement load but have no project history list.
ACP_HISTORY_PROVIDERS = (ACP_PROVIDERS - {"nanobot", "jiuwen"}) | {"opencode"}
NATIVE_HISTORY_PROVIDERS = ACP_HISTORY_PROVIDERS | {"claude-code"}
# Only expose external ACP titles known to come from a session name. For example,
# Hermes and Kimi can return the first user message here when no name was set.
ACP_NAMED_HISTORY = {"cursor", "dsh", "opencode"}
# Only these adapters can check or honor another native client's writer ownership.
NATIVE_CONTINUATION_PROVIDERS = {"claude-code", "dsh"}


def _same_cwd(value, workspace):
    if not isinstance(value, str) or not Path(value).is_absolute():
        return False
    try:
        return Path(value).resolve() == Path(workspace)
    except (OSError, ValueError, RuntimeError):
        return False


def _row(session, title, updated, workspace):
    if isinstance(updated, str):
        try:
            datetime.fromisoformat(updated.removesuffix("Z"))
        except ValueError:
            updated = None
    elif type(updated) not in (int, float):
        updated = None
    return {"id": session, "title": title if isinstance(title, str) else "", "workspace": workspace, "updated_at": updated}


def _acp(records, workspace, cursor, provider):
    from .acp import KEEPALIVE, KEEPALIVE_LINE
    config = records.config()
    if provider == "opencode":
        # Both OpenCode generations expose the metadata-only ACP list. V1 can still
        # use its configured HTTP transport for work. Do not start a second HTTP server here.
        settings = config.get("providers", {})
        config = {**config, "providers": {**settings, provider: {**settings.get(provider, {}), "transport": "acp"}}}
    task = {"provider": provider, "workspace": workspace, "prompt": "", "project_history": True}
    command = invocation(task, config)
    keepalive = {"jsonrpc": "2.0", **KEEPALIVE_LINE} if provider in KEEPALIVE else None
    with _Lines(command, cwd=workspace, timeout=25, env=opencode_environment(task, dict(os.environ)),
                keepalive=keepalive) as peer:
        init = _rpc(peer, 1, "initialize", {"protocolVersion": 1, "clientCapabilities": {},
                    "clientInfo": {"name": "autoswarm", "version": __version__}}, reply_to_requests=True)
        agent = init.get("agentCapabilities") if isinstance(init, dict) else None
        capabilities = agent.get("sessionCapabilities") if isinstance(agent, dict) else None
        if (not isinstance(capabilities, dict) or not isinstance(capabilities.get("list"), dict)
                or init.get("protocolVersion") != 1):
            raise SwarmError("native_history_unsupported", "The agent does not advertise ACP session/list")
        params = {"cwd": workspace}
        if cursor is not None:
            params["cursor"] = cursor
        # Some providers advertise an interactive login even when credentials already work.
        # Only query the existing identity. Let the user resolve an authentication error.
        page = _rpc(peer, 2, "session/list", params, reply_to_requests=True)
    if not isinstance(page, dict) or not isinstance(page.get("sessions"), list):
        raise SwarmError("invalid_thread_list", "The agent returned an invalid project session list")
    rows = []
    for session in page["sessions"]:
        if not isinstance(session, dict) or not _same_cwd(session.get("cwd"), workspace):
            continue
        metadata = session.get("_meta") or {}
        if provider == "opencode" and isinstance(metadata, dict) and "opencode/child-session" in metadata:
            continue
        sid = session.get("sessionId")
        if isinstance(sid, str) and sid.strip():
            native_title = session.get("title") if provider in ACP_NAMED_HISTORY else None
            rows.append(_row(sid, native_title, session.get("updatedAt"), workspace))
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
        if provider in ACP_HISTORY_PROVIDERS:
            rows, following = _acp(records, workspace, cursor, provider)
        elif provider == "claude-code":
            rows, following = _claude(records, workspace, cursor)
        else:
            raise SwarmError("native_history_unsupported", "This agent does not expose a supported project session list")
    except SwarmError as error:
        if error.code == "native_auth_required":
            raise SwarmError("native_auth_required", "Sign in to the selected agent to search its conversations") from error
        if error.code != "catalog_unavailable":
            raise
        raise SwarmError("native_history_unavailable", "The agent did not return its project sessions") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SwarmError("native_history_unavailable", "The agent could not list this project's sessions") from error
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
    if provider not in NATIVE_CONTINUATION_PROVIDERS:
        raise SwarmError("native_history_unsupported", "This agent cannot verify writer ownership for external conversations")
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
