"""Project-scoped, explicitly addressed collaboration with an existing Codex thread."""
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

from . import engine, hosts, messages, platform
from .records import SwarmError, read_json, write_json


def thread_lease(records, thread_id):
    key = uuid.uuid5(uuid.NAMESPACE_URL, "autoswarm-desk:codex:" + thread_id).hex
    return platform.bookkeeping_lease(records.home / "desk-input" / (key + ".lock"))


def recipient(records, controller, workspace, thread_id):
    """Locate the retained owner before creating a runner for a discovered thread."""
    matches, retained = [], set()
    for path in (records.home / "agents").glob("*/agent.json"):
        try:
            agent = read_json(path)
        except (OSError, ValueError):
            continue
        if not isinstance(agent, dict):
            continue
        retained.add(path.parent.name)
        binding = agent.get("parent") if isinstance(agent.get("parent"), dict) else {}
        bound = binding.get("host") == "codex" and binding.get("session_id") == thread_id
        if agent.get("call_id"):
            try:
                directory, task = records.require(agent["call_id"])
                if task.get("provider") != "codex":
                    if bound:
                        raise SwarmError("codex_binding_mismatch", "The selected Codex binding now belongs to another provider")
                    continue
                session = ((read_json(directory / "result.json") or {}).get("native_session_id") or
                           (read_json(directory / "handle.json") or {}).get("native_session_id") or task.get("native_session_id"))
            except (OSError, ValueError, TypeError, AttributeError, SwarmError) as error:
                if bound:
                    raise SwarmError("codex_binding_mismatch", "The selected Codex binding cannot be verified") from error
                continue  # An unrelated retained agent may point at an old or unreadable call.
            if session != thread_id:
                if bound:
                    raise SwarmError("codex_binding_mismatch", "The retained agent no longer owns the selected Codex thread")
                continue
            if task.get("agent_id", task["call_id"]) != path.parent.name or task.get("controller_id") != agent.get("owner_id"):
                raise SwarmError("codex_binding_mismatch", "The retained call and agent disagree about ownership")
            recorded_workspace = task["workspace"]
        elif bound:
            recorded_workspace = binding.get("workspace")
        else:
            continue
        if (agent.get("agent_id") != path.parent.name or (recorded_workspace and
                Path(recorded_workspace).expanduser().resolve() != Path(workspace))):
            raise SwarmError("codex_binding_mismatch", "The retained Codex binding does not match the selected workspace")
        if agent.get("owner_id") != controller and not (bound and agent.get("owner_id") is None):
            raise SwarmError("codex_thread_owned", "Address this managed conversation through its existing owner")
        matches.append(agent)
    # Older calls can predate agent.json. Their native threads are still managed;
    # a project search cannot take ownership of them just because that index is absent.
    for directory, task in records.calls(skip_unreadable=True):
        if task.get("provider") != "codex" or task.get("agent_id", directory.name) in retained:
            continue
        native = task.get("native_session_id")
        if not native:
            try:
                native = ((read_json(directory / "result.json") or {}).get("native_session_id") or
                          (read_json(directory / "handle.json") or {}).get("native_session_id"))
            except (OSError, ValueError, AttributeError):
                continue
        if native == thread_id:
            raise SwarmError("codex_thread_owned", "Resume this retained call through its original controller")
    if len(matches) > 1:
        raise SwarmError("ambiguous_codex_binding", "More than one retained agent refers to this Codex thread")
    return matches[0] if matches else None


def _scope(workspace):
    if not workspace:
        raise SwarmError("invalid_workspace", "Select the authorized project directory")
    path = Path(workspace).expanduser().resolve()
    if not path.is_dir():
        raise SwarmError("workspace_not_found", "The authorized project directory does not exist")
    return str(path)


def _source(records, workspace, *, create=True):
    """Use the actual caller, or the project handoff service when the client exposes no session ID."""
    binding = hosts.detect_parent()
    if not binding and os.environ.get("CLAUDE_SESSION_ID"):
        binding = {"host": "claude-code", "session_id": os.environ["CLAUDE_SESSION_ID"]}
    if binding or os.environ.get("AUTOSWARM_CALL_ID"):
        if not create and not os.environ.get("AUTOSWARM_CALL_ID"):
            agent_id = messages.running_agent(records, binding) or messages.parent_id(binding)
            agent = read_json(messages.agent_path(records, agent_id) / "agent.json", {"agent_id": agent_id, "parent": binding})
        else:
            agent = messages.agent(records, messages.identity(records, parent=binding))
        if agent.get("desk_controller"):
            raise SwarmError("handoff_sender_invalid", "This action requires an agent or project handoff identity")
        original = agent.get("parent") or {}
        if agent.get("call_id"):
            _, task = records.require(agent["call_id"])
            original = {"workspace": task["workspace"], "host": task["provider"]}
        if original.get("workspace") and str(Path(original["workspace"]).resolve()) != workspace:
            raise SwarmError("handoff_workspace_mismatch", "The sender belongs to another workspace")
        return agent, original.get("host") or "AutoSwarm agent"
    agent_id = "main_" + uuid.uuid5(uuid.NAMESPACE_URL, "autoswarm:project-mcp:" + workspace).hex
    path = messages.agent_path(records, agent_id) / "agent.json"
    agent = read_json(path)
    if agent is None:
        agent = {"agent_id": agent_id, "owner_id": None, "call_id": None, "parent": None,
                 "source": "project_mcp", "workspace": workspace}
        if create:
            write_json(path, agent)
    if agent.get("source") != "project_mcp" or agent.get("workspace") != workspace:
        raise SwarmError("handoff_sender_invalid", "The project handoff identity could not be verified")
    return agent, "project handoff service"


QUEUE_LIFETIME = 24 * 60 * 60
BUSY = {"native_turn_active", "native_session_busy", "session_busy", "handoff_waiting"}


def _call_state(records, entry):
    """A native acknowledgement is evidence of delivery even if its turn later fails."""
    try:
        info = engine.inspect_call(records, entry["call_id"])
    except (SwarmError, OSError, ValueError):
        return {"state": "unknown", "error_code": "native_delivery_uncertain"}
    result = info.get("result") or {}
    if info["native_session_id"] != entry["thread_id"]:
        return {"state": "unknown", "error_code": "native_session_mismatch"}
    if result.get("outcome") == "completed":
        return {"state": "completed", "error_code": None}
    turn = (info.get("handle") or {}).get("native_turn_id")
    if turn:
        return {"state": "submitted", "turn_id": turn, "error_code": None}
    code = result.get("error_code")
    if code in BUSY:
        return {"state": "queued", "error_code": code}
    if code == "native_session_mismatch":
        return {"state": "not_sent", "error_code": code}
    if result or info["state"] == "interrupted":
        return {"state": "unknown", "error_code": "native_delivery_uncertain"}
    return {"state": "pending", "error_code": None}


def _view(records, entry):
    value = {key: entry[key] for key in ("receipt_id", "thread_id", "call_id", "turn_id", "state") if key in entry}
    reason = entry.get("error_code")
    if entry["state"] in {"pending", "submitted"} and entry.get("call_id"):
        live = _call_state(records, entry)
        value["state"], reason = live["state"], live.get("error_code")
        if live.get("turn_id"):
            value["turn_id"] = live["turn_id"]
    value["delivery"] = {"state": value["state"]}
    if reason:
        value["delivery"]["error_code"] = reason
    if value["state"] == "queued":
        value["expires_at"] = entry["expires_at"]
    if value["state"] in {"submitted", "completed", "not_sent", "queued", "expired"}:
        value["delivery"]["continued"] = value["state"] in {"submitted", "completed"}
    return value


def status(records, receipt_id, *, workspace):
    """Inspect an existing receipt without dispatching or displaying conversation content."""
    if not isinstance(receipt_id, str) or not re.fullmatch(r"handoff_[a-f0-9]{32}", receipt_id):
        raise SwarmError("handoff_not_found", "Unknown handoff receipt")
    scope = _scope(workspace)
    sender, _ = _source(records, scope, create=False)
    entry = read_json(records.home / "handoffs" / sender["agent_id"] / (receipt_id + ".json"))
    if not entry or entry.get("workspace") != scope:
        raise SwarmError("handoff_not_found", "Unknown handoff receipt")
    return _view(records, entry)


def _selected(records, entry):
    from .desk.codex_threads import require_thread
    workspace, thread_id = entry["workspace"], entry["thread_id"]
    selected = require_thread(records, entry["selected_path"], thread_id)
    if selected["id"] != thread_id or selected["workspace"] != workspace:
        raise SwarmError("codex_binding_mismatch", "The selected Codex conversation changed")
    sender = entry["sender"]
    source = messages.agent(records, sender)
    target = recipient(records, sender, workspace, thread_id)
    if source.get("call_id"):
        _, task = records.require(source["call_id"])
        if str(Path(task["workspace"]).resolve()) != workspace or not target or target.get("owner_id") != sender:
            raise SwarmError("peer_not_allowed", "The managed sender cannot address this thread")
    elif source.get("source") == "project_mcp" and source.get("workspace") != workspace:
        raise SwarmError("handoff_workspace_mismatch", "The sender belongs to another project")
    elif (source.get("parent") or {}).get("workspace") and str(Path(source["parent"]["workspace"]).resolve()) != workspace:
        raise SwarmError("handoff_workspace_mismatch", "The sender belongs to another project")
    return target


def _dispatch(records, entry, target):
    """The caller holds both the receipt and native-thread locks."""
    sender, scope, thread_id = entry["sender"], entry["workspace"], entry["thread_id"]
    if entry["expires_at"] <= time.time():
        return {"state": "expired", "error_code": "handoff_expired"}
    for path in (records.home / "handoffs" / sender).glob("handoff_*.json"):
        previous = read_json(path) or {}
        if (previous.get("thread_id") == thread_id and previous.get("state") in {"queued", "pending"}
                and previous.get("enqueued_at", 0) < entry["enqueued_at"] and previous.get("expires_at", 0) > time.time()):
            raise SwarmError("handoff_waiting", "An earlier follow-up is waiting for this thread")
    event = {"kind": "project_handoff", "from": f"{entry['sender_label']} ({sender})", "content": entry["prompt"],
             "delivery_mode": "after_turn", "workspace": scope, "call_id": "call_" + entry["receipt_id"][8:]}
    binding = (target or {}).get("parent") or {}
    delivery = None
    call_id = (target or {}).get("call_id")
    previous_call = engine.inspect_call(records, call_id) if call_id else {}
    if previous_call.get("state") == "running":
        raise SwarmError("session_busy", "The managed turn is still running")
    # A failed writer acquisition leaves an AutoSwarm call record, but the original
    # desktop still owns this thread. Its control socket may have reappeared in the meantime.
    refused_writer = (previous_call.get("result") or {}).get("error_code") == "native_session_busy"
    try_original_host = not call_id or refused_writer
    if binding.get("endpoint") and try_original_host:
        delivery = hosts.deliver_codex(binding, event, records.home)
    if not delivery and try_original_host:
        endpoint = hosts.local_codex_endpoint()
        if endpoint and endpoint != binding.get("endpoint"):
            native = {"host": "codex", "session_id": thread_id, "endpoint": endpoint}
            delivery = hosts.deliver_codex(native, event, records.home, loaded_only=True)
    if delivery:
        return {"state": "submitted", "turn_id": delivery["turn_id"], "error_code": None}

    text = hosts.result_message(event, records.home)
    # Probe again only after a writer collision. A native refusal starts no turns and
    # creates no more AutoSwarm failure records as long as the original writer remains.
    if refused_writer or entry.get("error_code") == "native_session_busy":
        from .handoff_queue import check_writer
        check_writer(records, workspace=scope, thread_id=thread_id)
    if target and target.get("call_id"):
        call = engine.resume(records, target["call_id"], text, return_mode="wait", delegate_approvals=False,
                             include_mentioned_attachments=False)
    else:
        call = engine.start_call(records, "codex", text, scope, native_session_id=thread_id,
                                 controller=sender, agent_id=target["agent_id"] if target else None,
                                 return_mode="wait", delegate_approvals=False, include_mentioned_attachments=False)
    return {"state": "pending", "call_id": call["call_id"], "error_code": None}


def _attempt(records, path, entry, target):
    # If the process dies before it records the native acknowledgement, never replay blindly.
    reserved = {key: val for key, val in entry.items() if key not in {"prompt", "call_id", "turn_id"}}
    write_json(path, {**reserved, "state": "unknown", "error_code": "native_delivery_uncertain"})
    try:
        result = _dispatch(records, entry, target)
    except SwarmError as error:
        state = "unknown"
        if error.code in BUSY:
            state = "queued"
        elif error.code in {"native_session_mismatch", "provider_unavailable", "native_message_rejected",
                            "handoff_workspace_mismatch", "parent_unavailable", "native_session_unavailable"}:
            state = "not_sent"
        result = {"state": state, "error_code": error.code}
    except (OSError, ValueError, KeyError):
        result = {"state": "unknown", "error_code": "native_delivery_uncertain"}
    saved = {**reserved, **result}
    if saved["state"] in {"queued", "pending"}:
        saved["prompt"] = entry["prompt"]
    write_json(path, saved)
    return saved


def send(records, workspace, thread_id, prompt, *, request_id):
    """Send one requested follow-up. The request key identifies the same durable attempt across retries."""
    from .handoff_queue import start
    if not isinstance(prompt, str) or not prompt.strip() or not isinstance(thread_id, str) or not thread_id.strip():
        raise SwarmError("invalid_input", "Provide the selected thread ID and a nonempty follow-up")
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise SwarmError("invalid_input", "Supply a stable request ID of at most 200 characters")
    scope = _scope(workspace)
    source, label = _source(records, scope)
    sender = source["agent_id"]
    receipt_id = "handoff_" + uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([scope, sender, request_id])).hex
    path = records.home / "handoffs" / sender / (receipt_id + ".json")
    fingerprint = hashlib.sha256(json.dumps([thread_id, prompt]).encode()).hexdigest()
    with platform.bookkeeping_lease(path.with_suffix(".lock")):
        entry = read_json(path)
        if entry:
            if entry["fingerprint"] != fingerprint:
                raise SwarmError("handoff_request_conflict", "This request ID already belongs to a different follow-up")
        else:
            entry = {"receipt_id": receipt_id, "fingerprint": fingerprint, "workspace": scope,
                     "selected_path": str(Path(workspace).expanduser().absolute()), "sender": sender, "sender_label": label,
                     "thread_id": thread_id, "prompt": prompt, "enqueued_at": time.time_ns(),
                     "expires_at": int(time.time()) + QUEUE_LIFETIME}
            with thread_lease(records, thread_id):
                target = _selected(records, entry)
                entry = _attempt(records, path, entry, target)
    if entry["state"] in {"pending", "queued"}:
        start(records, sender, receipt_id)
    return _view(records, entry)


def recover(records, workspace):
    """Re-arm interrupted delivery workers for this configured project and sender."""
    from .handoff_queue import start
    scope = _scope(workspace)
    if not any((records.home / bucket).is_dir() for bucket in ("handoffs", "managed-handoffs")):
        return
    sender, _ = _source(records, scope, create=False)
    for path in (records.home / "handoffs" / sender["agent_id"]).glob("handoff_*.json"):
        entry = read_json(path)
        if entry and entry["workspace"] == scope and entry["state"] in {"pending", "queued"}:
            start(records, sender["agent_id"], entry["receipt_id"])
    for path in (records.home / "managed-handoffs" / sender["agent_id"]).glob("handoff_*.json"):
        entry = read_json(path)
        if (entry and entry.get("native_queue") and entry["workspace"] == scope
                and entry["state"] in {"pending", "queued"}):
            start(records, sender["agent_id"], entry["receipt_id"], "managed-handoffs")
