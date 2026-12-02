"""Project topic metadata and receipts from the watcher's existing read-only snapshot."""
import re

from autoswarm import conversation_topics, handoff, managed_handoff, project_actions, topic_routes
from autoswarm.records import Records, SwarmError


def _call_view(receipt, calls, call_id, *, entry=None):
    call = calls.get(call_id)
    if not call:
        return {"state": "unknown"}
    task, result, handle = call["task"], call.get("result") or {}, call.get("handle") or {}
    if (task.get("controller_id") != receipt["sender"] or task.get("workspace") != receipt["workspace"]
            or task.get("provider") != receipt["provider"]
            or (receipt.get("project_id") and task.get("project_id") != receipt["project_id"])):
        return {"state": "unknown"}
    ids = {record["native_session_id"] for record in (task, handle, result) if record.get("native_session_id")}
    if len(ids) > 1 or (receipt.get("thread_id") and ids != {receipt["thread_id"]}):
        return {"state": "unknown"}
    native = next(iter(ids), None)
    meta = {"thread_id": native, "call_id": call_id}
    if entry is None:
        if result.get("error_code") in {"native_project_mismatch", "native_title_failed"}:
            return {"state": "failed", "error_code": result["error_code"]}
        state = call["state"]
        if state == "interrupted":
            state = "unknown"
        elif state == "running" and (not native or
                                     (receipt["provider"] == "codex" and not handle.get("native_turn_id"))):
            state = "pending"
        return {**meta, "state": state}
    if receipt["provider"] == "codex":
        live = handoff.native_turn_state(entry, {**call, "native_session_id": native})
    elif task.get("agent_id") != entry.get("agent_id") or task.get("native_session_id") != entry.get("thread_id"):
        live = {"state": "unknown", "error_code": "native_session_mismatch"}
    elif result:
        state, code = managed_handoff.native_result_state(entry, result)
        live = {"state": state, "error_code": code}
    elif call["state"] == "running":
        live = {"state": "pending"}
    else:
        live = {"state": "unknown", "error_code": "native_delivery_uncertain"}
    return {**meta, **live}


def _delivery_view(home, load, calls, messages, receipt):
    delivery_id = receipt.get("delivery_id")
    if not delivery_id:
        return {}
    if receipt.get("transport") == "mailbox":
        item = messages.get(delivery_id, {})
        message, ack = item.get("message", {}), item.get("delivery") or {}
        if (message.get("from") != receipt["sender"] or message.get("to") != receipt.get("target_agent") or
                message.get("native_target") != {"provider": receipt["provider"], "id": receipt["thread_id"]}):
            return {"state": "unknown"}
        if message.get("kind") == "agent_message":
            state = {"delivered": "received", "submitted": "submitted", "needs_attention": "unknown"}.get(ack.get("state"), "queued")
        else:
            state = managed_handoff.mailbox_receipt_state(ack)
            if state == "pending" and ack.get("call_id") and calls.get(ack["call_id"], {}).get("state") != "running":
                state = "unknown"
        return {"state": state, "error_code": ack.get("error_code")}
    if not re.fullmatch(r"handoff_[0-9a-f]{32}", delivery_id):
        return {"state": "unknown"}
    codex = receipt["provider"] == "codex"
    bucket = "handoffs" if codex else "managed-handoffs"
    entry = load(home / bucket / receipt["sender"] / (delivery_id + ".json")) or {}
    if (entry.get("receipt_id") != delivery_id or entry.get("workspace") != receipt["workspace"]
            or entry.get("thread_id") != receipt["thread_id"] or (not codex and entry.get("provider") != receipt["provider"])):
        return {"state": "unknown"}
    state = entry.get("state", "unknown")
    if (state == "pending" or (codex and state == "submitted")) and entry.get("call_id"):
        return _call_view(receipt, calls, entry["call_id"], entry=entry)
    return {"state": state, "error_code": entry.get("error_code")}


def snapshot(home, calls, messages, load, warnings):
    records = Records(home)
    try:
        topics = conversation_topics.desk_topics(records)
    except (OSError, ValueError, SwarmError, KeyError, TypeError):
        warnings.append({"path": str(home / "conversation-topics"), "message": "Could not read project topics"})
        return {}
    projected = {}
    for topic in topics:
        topic_id = topic["topic_id"]
        if not re.fullmatch(r"topic_[0-9a-f]{32}", topic_id):
            continue
        endpoints = {(b["provider"], b["thread_id"]) for b in topic["bindings"]}
        try:
            identity = list(project_actions._directory_id(topic["workspace"]))
        except OSError:
            continue
        routes = []
        for path in sorted((home / "topic-routes" / topic_id).glob("*.json")):
            r = load(path)
            if (not r or r.get("topic_id") != topic_id or r.get("workspace") != topic["workspace"]
                    or r.get("workspace_identity") != identity or
                    (r.get("source_provider"), r.get("source_thread_id")) not in endpoints):
                continue
            try:
                if not re.fullmatch(r"(?:main|call)_[0-9a-f]{32}", r["sender"]) or path != topic_routes._path(
                        records, topic_id, r["sender"], r["request_id"]):
                    continue
                view = {key: r[key] for key in ("request_id", "action", "provider", "source_provider",
                                                "state", "created_at", "error_code") if r.get(key)}
                if r["action"] == "create_topic_thread" and r.get("call_id"):
                    view.update(_call_view(r, calls, r["call_id"]))
                    if (view.get("provider"), view.get("thread_id")) in endpoints and view["state"] == "completed":
                        content = (calls[view["call_id"]].get("result") or {}).get("content")
                        if isinstance(content, str):
                            view["reply"] = content
                elif r["action"] == "send_topic" and (r["provider"], r.get("thread_id")) in endpoints:
                    view.update(_delivery_view(home, load, calls, messages, r))
                elif r["action"] != "create_topic_thread":
                    continue
                routes.append(view)
            except (SwarmError, OSError, ValueError, KeyError, TypeError):
                warnings.append({"path": str(path), "message": "Could not verify topic receipt"})
        projected[topic_id] = {**topic, "routes": sorted(routes, key=lambda r: str(r.get("created_at", "")))}
    return projected
