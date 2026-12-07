"""Discover and continue an explicitly addressed provider conversation."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import uuid
from pathlib import Path

from . import handoff, messages, platform
from .native_handoff_threads import NATIVE_CONTINUATION_PROVIDERS, NATIVE_HISTORY_PROVIDERS
from .providers import BINARIES
from .records import SwarmError, read_json, write_json

PROVIDERS = BINARIES.keys() - {"codex"}
PAGE_SIZE = 50
# DSH reports a generic internal error for some concurrent resumes. It may also
# have other causes, so only the explicit pre-prompt rejection has a retry budget.
MAX_RESUME_REJECTIONS = 8


def _context(records, workspace, provider, *, create=True):
    if provider not in PROVIDERS:
        raise SwarmError("invalid_provider", "Select a registered conversation provider")
    scope = handoff._scope(workspace)
    source, _ = handoff._source(records, scope, create=create)
    return scope, source


def _bindings(records, scope, provider, source):
    # Older calls also reserve their native IDs. Losing access to a retained
    # address cannot turn it back into an unowned native conversation.
    claimed = {}
    visible = {}
    for path in (records.home / "agents").glob("*/agent.json"):
        agent = read_json(path, {}) or {}
        parent = agent.get("parent") or {}
        if (parent.get("host") == provider and isinstance(parent.get("session_id"), str)
                and (agent.get("call_id") or agent.get("owner_id") or path.parent.name == source["agent_id"])):
            claimed.setdefault(parent["session_id"], set()).add(path.parent.name)
    for directory, task in records.calls(skip_unreadable=True):
        if task.get("provider") != provider:
            continue
        call_id = task["call_id"]
        agent_id = task.get("agent_id") or call_id
        result = read_json(directory / "result.json", {}) or {}
        handle = read_json(directory / "handle.json", {}) or {}
        ids = {s for record in (task, handle, result)
               if isinstance(s := record.get("native_session_id"), str) and s and not messages.borrows_thread(task, s)}
        for native_id in ids:
            claimed.setdefault(native_id, set()).add(agent_id)
        if len(ids) != 1 or not task.get("workspace") or str(Path(task["workspace"]).resolve()) != scope:
            continue
        if not re.fullmatch(r"(?:call|main)_[a-f0-9]{32}", agent_id):
            continue
        target = read_json(messages.agent_path(records, agent_id) / "agent.json", {}) or {}
        if (target.get("agent_id") != agent_id or target.get("call_id") != call_id
                or target.get("owner_id") != task.get("controller_id") or not messages.can_send(source, target)):
            continue
        native_id = next(iter(ids))
        title = target.get("title") or target.get("name") or ""
        visible[native_id] = {"id": native_id, "agent_id": agent_id, "provider": provider,
                              "workspace": scope, "title": title if isinstance(title, str) else "",
                              "updated_at": result.get("finished_at") or task.get("created_at")}
    return claimed, {k: v for k, v in visible.items() if len(claimed[k]) == 1}


def _encode(scope, provider, title, position):
    return base64.urlsafe_b64encode(json.dumps([scope, provider, title, position]).encode()).decode()


def _position(cursor, scope, provider, title):
    if cursor is None:
        return ["managed", ""]
    try:
        if not isinstance(cursor, str) or not 0 < len(cursor) < 32768:
            raise ValueError
        project, backend, query, position = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if ([project, backend, query] != [scope, provider, title] or not isinstance(position, list)
                or len(position) != 2 or position[0] not in {"managed", "native"} or not isinstance(position[1], str)):
            raise ValueError
        return position
    except (ValueError, TypeError):
        raise SwarmError("invalid_input", "Use the next cursor from the same project and title search") from None


def find(records, workspace, title="", cursor=None, *, provider):
    if not isinstance(title, str):
        raise SwarmError("invalid_input", "Provide a literal title substring")
    scope, source = _context(records, workspace, provider, create=False)
    phase, position = _position(cursor, scope, provider, title)
    claimed, eligible = _bindings(records, scope, provider, source)
    found = []
    if phase == "managed":
        matches = sorted(k for k, row in eligible.items() if k > position and title.casefold() in row["title"].casefold())
        found = [eligible[k] for k in matches[:PAGE_SIZE]]
        if len(matches) > PAGE_SIZE:
            return {"threads": found, "next_cursor": _encode(scope, provider, title, ["managed", found[-1]["id"]])}
        position = ""
    from . import native_handoff_threads
    if source.get("call_id") or provider not in NATIVE_HISTORY_PROVIDERS:
        return {"threads": found, "next_cursor": None, "history_coverage": "managed_only"}
    seen = set()
    while position not in seen:
        seen.add(position)
        try:
            page = native_handoff_threads.find(records, scope, title, position or None, provider=provider)
        except SwarmError as error:
            if error.code == "native_history_unsupported":
                return {"threads": found, "next_cursor": None, "history_coverage": "managed_only"}
            if found and error.code in {"native_history_unavailable", "native_auth_required", "provider_unavailable"}:
                return {"threads": found, "next_cursor": None, "history_coverage": "native_history_unavailable"}
            raise
        native = []
        for row in page["threads"]:
            native_id, label = row.get("id"), row.get("title") or ""
            if (row.get("workspace") != scope or not isinstance(native_id, str) or not native_id
                    or not isinstance(label, str) or title.casefold() not in label.casefold()):
                continue
            if native_id not in claimed:
                item = {"id": native_id, "title": label, "workspace": scope, "provider": provider,
                        "updated_at": row.get("updated_at")}
                if provider not in NATIVE_CONTINUATION_PROVIDERS:
                    item["can_continue"] = False
                native.append(item)
            elif title and native_id in eligible and not eligible[native_id]["title"]:
                # An adopted native thread may have a native title and no local label.
                # Its owner still authorizes this address, and the runner still owns delivery.
                native.append({**eligible[native_id], "title": label})
        cursor = page["next_cursor"]
        if cursor is not None and (not isinstance(cursor, str) or not cursor or cursor in seen):
            raise SwarmError("invalid_thread_list", "The native session list returned an invalid cursor")
        if native or cursor is None:
            return {"threads": found + native, "history_coverage": "managed_and_native",
                    "next_cursor": _encode(scope, provider, title, ["native", cursor]) if cursor else None}
        position = cursor
    raise SwarmError("invalid_thread_list", "The native session list repeated a cursor")


def _native_state(records, entry):
    directory, task = records.require(entry["call_id"])
    if (task.get("provider"), task.get("native_session_id"), task.get("agent_id")) != (
            entry["provider"], entry["thread_id"], entry["agent_id"]):
        return "unknown", "native_session_mismatch"
    result = read_json(directory / "result.json")
    if result is None and not platform.running(read_json(directory / "handle.json")):
        result = read_json(directory / "result.json")
        if result is None:
            return "unknown", "native_delivery_uncertain"
    if result is None:
        return "pending", None
    return native_result_state(entry, result)


def native_result_state(entry, result):
    """Interpret an existing native result without probing or writing a lease."""
    if result.get("outcome") == "completed" and result.get("native_session_id") == entry["thread_id"]:
        return "completed", None
    code = result.get("error_code")
    if entry.get("native_queue"):
        phase = (result.get("diagnostics") or {}).get("phase")
        if code == "native_resume_rejected_before_prompt" and phase == "session" and entry["provider"] == "dsh":
            if entry.get("resume_rejections", 0) + 1 >= MAX_RESUME_REJECTIONS:
                return "not_sent", "native_resume_retry_limit"
            return "queued", code
        if code == "session_busy" and phase == "startup":
            return "queued", code  # The runner could not acquire its own pre-launch session lock.
        if code == "native_session_mismatch" and phase == "session" and entry["provider"] == "dsh":
            return "not_sent", code
        return "unknown", code or "native_delivery_uncertain"
    if code in {"native_session_mismatch", "native_session_busy", "session_busy"}:
        return "not_sent", code
    return "unknown", code or "native_delivery_uncertain"


def mailbox_receipt_state(receipt):
    """A completed native turn is stronger evidence than a write to stdin."""
    raw = receipt.get("state", "queued")
    if raw == "delivered" and receipt.get("mechanism") == "native_turn_completed":
        return "completed"
    if raw == "needs_attention":
        return "not_sent" if receipt.get("error_code") in {
            "native_session_busy", "native_session_mismatch", "recipient_unavailable", "stopped"} else "unknown"
    return "queued" if raw == "queued" else "pending"


def _view(records, entry):
    state, code = entry["state"], entry.get("error_code")
    if entry.get("message_id"):
        path = messages.agent_path(records, entry["agent_id"]) / "messages" / entry["message_id"]
        receipt = read_json(path / "delivery.json", {}) or {}
        code = receipt.get("error_code")
        state = mailbox_receipt_state(receipt)
        if state == "pending" and receipt.get("call_id"):
            directory = records.call(receipt["call_id"])
            if (directory / "result.json").exists() or not platform.running(read_json(directory / "handle.json")):
                # A cancellation or process loss can leave a write without a turn receipt.
                latest = read_json(path / "delivery.json", {}) or {}
                state = "completed" if latest.get("mechanism") == "native_turn_completed" else "unknown"
    elif state == "pending" and entry.get("call_id"):
        try:
            state, code = _native_state(records, entry)
        except (SwarmError, OSError, ValueError):
            state, code = "unknown", "native_delivery_uncertain"
    response = {k: entry[k] for k in ("receipt_id", "thread_id", "provider", "agent_id", "message_id", "call_id", "turn_id") if k in entry}
    delivery = {"state": state}
    if code:
        delivery["error_code"] = code
    if state in {"submitted", "completed", "not_sent", "expired"} or (entry.get("native_queue") and state == "queued"):
        delivery["continued"] = state in {"submitted", "completed"}
    if state == "queued" and entry.get("native_queue"):
        response["expires_at"] = entry["expires_at"]
    return {**response, "state": state, "delivery": delivery}


def status(records, receipt_id, *, workspace, provider):
    scope, source = _context(records, workspace, provider, create=False)
    if not isinstance(receipt_id, str) or not re.fullmatch(r"handoff_[0-9a-f]{32}", receipt_id):
        raise SwarmError("handoff_not_found", "Unknown handoff receipt")
    entry = read_json(records.home / "managed-handoffs" / source["agent_id"] / (receipt_id + ".json"))
    if not entry or (entry.get("provider"), entry.get("workspace")) != (provider, scope):
        raise SwarmError("handoff_not_found", "Unknown handoff receipt")
    return _view(records, entry)


def _session_lock(records, provider, thread_id):
    key = uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([provider, thread_id])).hex
    return platform.bookkeeping_lease(records.home / "managed-handoffs" / "sessions" / (key + ".lock"))


def _prior_native_receipts(path, entry):
    """Only this sender's explicit handoffs can establish a previous native adoption."""
    adopted, waiting = set(), False
    for sibling in path.parent.glob("handoff_*.json"):
        if sibling == path:
            continue
        saved = read_json(sibling)
        if (not saved or saved.get("message_id") or
                any(saved.get(k) != entry[k] for k in ("workspace", "provider", "thread_id"))):
            continue
        if saved.get("agent_id") and (saved.get("call_id") or saved.get("native_queue")):
            adopted.add(saved["agent_id"])
        if (saved.get("native_queue") and saved["state"] in {"queued", "pending"}
                and saved.get("enqueued_at", 0) < entry.get("enqueued_at", 0) and saved["expires_at"] > time.time()):
            waiting = True
    return adopted, waiting


def _attempt_native(records, path, entry, source):
    """Both the receipt and session locks are held. Never replay an uncertain write."""
    from . import native_handoff_threads
    saved = {k: v for k, v in entry.items() if k not in {"prompt", "call_id", "error_code"}}
    if entry["expires_at"] <= time.time():
        saved.update(state="expired", error_code="handoff_expired")
        write_json(path, saved)
        return saved
    saved["state"] = "unknown"
    write_json(path, {**saved, "error_code": "native_delivery_uncertain"})
    try:
        result = native_handoff_threads.dispatch(records, entry["workspace"], entry["thread_id"], entry["prompt"],
                    provider=entry["provider"], source=source, receipt_id=entry["receipt_id"], agent_id=entry.get("agent_id"))
        saved.update({k: result[k] for k in ("state", "call_id", "agent_id", "turn_id", "error_code") if k in result})
    except SwarmError as error:
        if error.code in {"native_session_busy", "session_busy"}:
            saved["state"] = "queued"  # The foreground guard or pre-launch local lock rejected the attempt.
        elif error.code in {"peer_not_allowed", "provider_unavailable", "native_history_unsupported",
                            "native_session_mismatch", "thread_not_found"}:
            saved["state"] = "not_sent"
        else:
            saved["state"] = "unknown"
        saved["error_code"] = error.code
    except (OSError, ValueError):
        saved.update(state="unknown", error_code="native_delivery_uncertain")
    if saved["state"] in {"pending", "queued"}:
        saved["prompt"] = entry["prompt"]
    write_json(path, saved)
    return saved


def native_queue_step(records, path):
    """Retry only when the last observation proves no prompt could have been sent."""
    from . import native_handoff_threads
    with platform.bookkeeping_lease(path.with_suffix(".lock")):
        entry = read_json(path)
        if not entry or not entry.get("native_queue") or entry["state"] not in {"queued", "pending"}:
            return False
        try:
            if entry["state"] == "pending":
                state, code = _native_state(records, entry)
                if state == "pending" and entry["expires_at"] > time.time():
                    return True
                if state == "pending":
                    state, code = "unknown", "native_delivery_uncertain"
                entry.update(state=state, error_code=code)
                if state == "queued":
                    entry.pop("call_id", None)
                    if code == "native_resume_rejected_before_prompt":
                        entry["resume_rejections"] = entry.get("resume_rejections", 0) + 1
            if entry["state"] == "queued" and entry["expires_at"] <= time.time():
                entry.update(state="expired", error_code="handoff_expired")
            if entry["state"] == "queued":
                scope, provider, thread_id = entry["workspace"], entry["provider"], entry["thread_id"]
                with _session_lock(records, provider, thread_id):
                    source = handoff._sender(records, entry["sender"], scope)
                    if source.get("call_id"):
                        raise SwarmError("peer_not_allowed", "The sender cannot address this project conversation")
                    claimed, visible = _bindings(records, scope, provider, source)
                    agent_id = entry.get("agent_id")
                    adopted, waiting = _prior_native_receipts(path, entry)
                    current_id = (visible.get(thread_id) or {}).get("agent_id")
                    if not agent_id and current_id in adopted:
                        entry["agent_id"] = agent_id = current_id
                    if ((agent_id and current_id != agent_id)
                            or (not agent_id and thread_id in claimed)):
                        raise SwarmError("peer_not_allowed", "The selected native conversation has another owner")
                    if waiting:
                        entry["error_code"] = "handoff_waiting"
                        write_json(path, entry)
                        return True
                    selected = native_handoff_threads.require_thread(records, scope, thread_id, provider=provider)
                    if (selected["workspace"], selected["id"]) != (scope, thread_id):
                        raise SwarmError("native_session_mismatch", "The selected native session changed")
                    saved = _attempt_native(records, path, entry, source)
                    return saved["state"] in {"queued", "pending"}
        except (SwarmError, ValueError, OSError) as error:
            # Validation failed. A gap in the evidence for an in-flight call is never retryable.
            state = "unknown" if entry["state"] == "pending" else "not_sent"
            entry.update(state=state, error_code=getattr(error, "code", "native_delivery_uncertain"))
        entry.pop("prompt", None)
        write_json(path, entry)
        return False


def send(records, workspace, thread_id, prompt, *, request_id, provider, user_approved=False):
    from .handoff_queue import start
    if not all(isinstance(v, str) and v.strip() for v in (thread_id, prompt, request_id)) or len(request_id) > 200:
        raise SwarmError("invalid_input", "Provide the selected thread ID, a follow-up and a stable request ID of at most 200 characters")
    scope, source = _context(records, workspace, provider)
    sender = source["agent_id"]
    receipt_id = "handoff_" + uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([scope, sender, provider, request_id])).hex
    path = records.home / "managed-handoffs" / sender / (receipt_id + ".json")
    fingerprint = hashlib.sha256(json.dumps([thread_id, prompt]).encode()).hexdigest()
    with platform.bookkeeping_lease(path.with_suffix(".lock")):
        saved = read_json(path)
        if saved:
            if saved["fingerprint"] != fingerprint:
                raise SwarmError("handoff_request_conflict", "This request ID already belongs to a different follow-up")
            if user_approved is True and saved.get("user_approved") is not True:
                saved["user_approved"] = True
                write_json(path, saved)
            if saved.get("native_queue") and saved["state"] in {"queued", "pending"}:
                start(records, sender, receipt_id, "managed-handoffs")
            return _view(records, saved)
        with _session_lock(records, provider, thread_id):
            claimed, eligible = _bindings(records, scope, provider, source)
            target = eligible.get(thread_id)
            entry = {"receipt_id": receipt_id, "fingerprint": fingerprint, "provider": provider,
                     "workspace": scope, "thread_id": thread_id, "state": "unknown", "enqueued_at": time.time_ns()}
            if user_approved is True:
                entry["user_approved"] = True
            adopted, waiting = _prior_native_receipts(path, entry)
            use_native = not target or (not source.get("call_id") and target["agent_id"] in adopted)
            if use_native:
                if (not target and thread_id in claimed) or source.get("call_id"):
                    raise SwarmError("thread_not_found", "This conversation is unavailable to this sender in the selected project")
                from . import native_handoff_threads
                if provider not in NATIVE_CONTINUATION_PROVIDERS:
                    if provider in NATIVE_HISTORY_PROVIDERS:
                        raise SwarmError("native_thread_read_only", "Open the conversation in its original app to continue it")
                    raise SwarmError("thread_not_found", "This provider can continue only an eligible AutoSwarm conversation")
                selected = native_handoff_threads.require_thread(records, scope, thread_id, provider=provider)
                if (selected["workspace"], selected["id"]) != (scope, thread_id):
                    raise SwarmError("native_session_mismatch", "The selected native session changed")
            if not use_native:
                # A managed runner owns the native session and consumes this mailbox at a turn boundary.
                write_json(path, entry)
                try:
                    mail = messages.send(records, target["agent_id"], prompt, sender=sender, kind="project_handoff",
                                         delivery_mode="after_turn", native_target={"provider": provider, "id": thread_id})
                    entry.update(agent_id=target["agent_id"], message_id=mail["message_id"], state="queued")
                except SwarmError as error:
                    if error.code in {"peer_not_allowed", "native_session_busy", "session_busy", "provider_unavailable",
                                      "native_history_unsupported", "native_session_mismatch", "thread_not_found"}:
                        entry.update(state="not_sent", error_code=error.code)
                except (OSError, ValueError):
                    pass  # An unacknowledged request may already have reached the host.
                write_json(path, entry)
            else:
                entry.update(native_queue=True, sender=sender, prompt=prompt,
                             expires_at=int(time.time()) + handoff.QUEUE_LIFETIME)
                if target:
                    entry["agent_id"] = target["agent_id"]
                if waiting:
                    entry.update(state="queued", error_code="handoff_waiting")
                    write_json(path, entry)
                else:
                    entry = _attempt_native(records, path, entry, source)
    if entry.get("native_queue") and entry["state"] in {"queued", "pending"}:
        start(records, sender, receipt_id, "managed-handoffs")
    return _view(records, entry)
