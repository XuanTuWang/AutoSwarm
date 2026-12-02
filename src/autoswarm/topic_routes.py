"""Route one approved task from the current topic member to an exact native address."""
from __future__ import annotations

import json
import uuid

from . import conversation_topics as topics
from . import codex_projects, engine, handoff, managed_handoff, messages, platform, project_actions, project_consent
from .desk import codex_threads
from .providers import command_for
from .records import SwarmError, now, read_json, write_json


def _path(records, topic_id, sender, request_id):
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise SwarmError("invalid_input", "Provide a stable request ID of at most 200 characters")
    name = project_actions._fingerprint(sender, request_id)
    return records.home / "topic-routes" / topic_id / (name + ".json")


def _binding(topic, provider):
    return next((b for b in topic["bindings"] if b["provider"] == provider), None)


def _receipt_target(records, receipt):
    """Read only the delivery created by this approved request, even after a lost ACK."""
    delivery_id = receipt["delivery_id"]
    if receipt["transport"] == "mailbox":
        target = receipt["target_agent"]
        path = messages.agent_path(records, target) / "messages" / delivery_id
        message = read_json(path / "message.json")
        if not message:
            return {}
        if (message["from"] != receipt["sender"] or message["to"] != target or
                message.get("native_target") != {"provider": receipt["provider"], "id": receipt["thread_id"]}):
            raise SwarmError("topic_request_mismatch", "The stored message no longer matches this route")
        if message["kind"] == "agent_message":
            ack = read_json(path / "delivery.json", {}) or {}
            return {"state": {"delivered": "received", "submitted": "submitted", "needs_attention": "unknown"}
                    .get(ack.get("state"), "queued"), "error_code": ack.get("error_code")}
        return managed_handoff._view(records, {"state": "queued", "agent_id": target, "message_id": delivery_id})
    codex = receipt["provider"] == "codex"
    bucket = "handoffs" if codex else "managed-handoffs"
    downstream = read_json(records.home / bucket / receipt["sender"] / (delivery_id + ".json"))
    if not downstream:
        return {}
    if (downstream["workspace"] != receipt["workspace"] or downstream["thread_id"] != receipt["thread_id"]
            or downstream["receipt_id"] != delivery_id or (not codex and downstream["provider"] != receipt["provider"])):
        raise SwarmError("topic_request_mismatch", "The stored handoff no longer matches this route")
    return (handoff if codex else managed_handoff)._view(records, downstream)


def receipt_view(records, receipt):
    """Metadata for Desk and the caller. Reading this projection never delivers a task."""
    fields = ("request_id", "action", "topic_id", "workspace", "project_id", "source_provider", "source_thread_id",
              "provider", "thread_id", "call_id", "delivery_id", "state", "error_code", "created_at", "updated_at")
    view = {k: receipt[k] for k in fields if k in receipt}
    live = {}
    if receipt["action"] == "create_topic_thread" and receipt.get("call_id"):
        live = project_actions._thread_view(records, receipt)
        if receipt.get("project_id") and live["state"] != "unknown":
            _, task = records.require(receipt["call_id"])
            if task.get("project_id") != receipt["project_id"]:
                raise SwarmError("topic_request_mismatch", "The call no longer matches the approved Codex project")
        if receipt["provider"] == "codex" and live.get("thread_id") and live["state"] != "completed":
            # Codex publishes its native ID before it confirms the new title and
            # accepts the first turn. Only bind once the requested thread is ready.
            handle = read_json(records.call(receipt["call_id"]) / "handle.json", {}) or {}
            if not handle.get("native_turn_id"):
                live["thread_id"] = None
                view.pop("thread_id", None)
                if live["state"] == "running":
                    live["state"] = "pending"
        if live.get("error_code") in {"native_project_mismatch", "native_title_failed"}:
            live.pop("thread_id", None)
            view.pop("thread_id", None)
    elif receipt.get("delivery_id"):
        live = _receipt_target(records, receipt)
    view.update({k: live[k] for k in ("state", "thread_id", "turn_id", "call_id") if live.get(k)})
    code = live.get("error_code") or (live.get("delivery") or {}).get("error_code")
    if code:
        view["error_code"] = code
    return view


def _settle(records, path, receipt):
    """The caller holds the topic/provider slot. Bind only the reserved native call."""
    view = receipt_view(records, receipt)
    provider, scope, topic_id = receipt["provider"], receipt["workspace"], receipt["topic_id"]
    if receipt["action"] != "create_topic_thread" or not receipt.get("call_id"):
        return view
    slot = topics.read_slot(records, topic_id, provider)
    if not slot or slot["call_id"] != receipt["call_id"]:
        return view
    failed_identity = view.get("error_code") in {"native_project_mismatch", "native_title_failed"}
    if view.get("thread_id") and not failed_identity:
        topics.bind_created(records, scope, topic_id, provider, view["thread_id"],
                            call_id=receipt["call_id"], title=receipt["title"])
    elif view["state"] not in {"failed", "cancelled", "canceled", "stopped", "error"}:
        return view
    topics.release_slot(records, topic_id, provider, sender=receipt["sender"], request_id=receipt["request_id"])
    write_json(path, {**receipt, "state": view["state"], "thread_id": view.get("thread_id"), "updated_at": now()})
    return view


def _member(records, workspace):
    scope, source = project_actions.project_scope(records, workspace)
    return scope, source, topics.current(records, scope)


def _parent(records, source, provider, thread_id):
    if source.get("call_id") and source.get("owner_id"):
        owner = messages.agent(records, source["owner_id"])
        parent = owner.get("parent") or {}
        if (not owner.get("call_id") and parent.get("host") == provider
                and parent.get("session_id") == thread_id and messages.can_send(source, owner)):
            return owner
    return None


def _send(records, path, receipt, source, text):
    scope, provider, thread = receipt["workspace"], receipt["provider"], receipt["thread_id"]
    sender, key = source["agent_id"], "topic-" + path.stem
    owner = _parent(records, source, provider, thread)
    _, visible = managed_handoff._bindings(records, scope, provider, source)
    managed = visible.get(thread)
    if managed or (owner and provider != "codex"):
        # Existing peer/parent grants, rechecked in messages.send. Exact native
        # targeting also guards against the recipient being rebound before read.
        target = managed["agent_id"] if managed else owner["agent_id"]
        message_id = "msg_" + uuid.uuid4().hex
        receipt.update(transport="mailbox", delivery_id=message_id, target_agent=target)
        write_json(path, receipt)
        messages.send(records, target, text, sender=sender, kind="project_handoff" if managed else "agent_message",
                      delivery_mode="after_turn", native_target={"provider": provider, "id": thread},
                      _message_id=message_id)
    else:
        codex = provider == "codex"
        ids = [scope, sender, key] if codex else [scope, sender, provider, key]
        receipt.update(transport="handoff", delivery_id="handoff_" + uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(ids)).hex)
        write_json(path, receipt)
        if codex:
            handoff.send(records, scope, thread, text, request_id=key, user_approved=True, project_id=receipt.get("project_id"),
                         _topic_parent=owner["agent_id"] if owner else None)
        else:
            managed_handoff.send(records, scope, thread, text, request_id=key, user_approved=True, provider=provider)


def _check_slot(records, topic, source, provider):
    slot = topics.read_slot(records, topic["topic_id"], provider)
    if slot and slot["sender"] == source["agent_id"]:
        prior = _path(records, topic["topic_id"], slot["sender"], slot["request_id"])
        saved = read_json(prior)
        if saved:
            _settle(records, prior, saved)
            slot = topics.read_slot(records, topic["topic_id"], provider)
    if slot:
        raise SwarmError("topic_target_pending", "A conversation is being created for this agent; check its route status")


def route(records, workspace, provider, prompt, *, request_id, context=None, project_id=None):
    provider = project_actions._provider(provider)
    if project_id is not None and (provider != "codex" or not isinstance(project_id, str) or not project_id.strip()):
        raise SwarmError("invalid_input", "Select a native project ID only for a Codex conversation")
    if (not isinstance(prompt, str) or not prompt.strip()
            or (context is not None and (not isinstance(context, str) or not context.strip()))):
        raise SwarmError("invalid_input", "Provide a task and optionally the context to pass with it")
    text = prompt if context is None else f"Context:\n{context}\n\nTask:\n{prompt}"
    scope, source, topic = _member(records, workspace)
    sender, topic_id = source["agent_id"], topic["topic_id"]
    identity = project_actions._directory_id(scope)
    path = _path(records, topic_id, sender, request_id)
    fingerprint = project_actions._fingerprint(identity, provider, context, prompt, *([project_id] if project_id else []))
    with platform.bookkeeping_lease(path.with_suffix(".lock")), topics.slot_lease(records, topic_id, provider):
        old = project_actions._previous(path, fingerprint)
        if old:
            if old["state"] == "denied":
                raise SwarmError("consent_denied", "The user declined this route")
            return _settle(records, path, old)
        _check_slot(records, topic, source, provider)
        topic = topics.current(records, scope)
        if topic["topic_id"] != topic_id:
            raise SwarmError("topic_changed", "The conversation topic changed before approval")
        binding = _binding(topic, provider)
        thread = binding["thread_id"] if binding else None
        action = "send_topic" if binding else "create_topic_thread"
        if not binding:
            if topics.provider_occupied(records, topic_id, provider):
                raise SwarmError("topic_target_unavailable", "This agent cannot address the selected topic member")
            command_for(provider, records.config())
        receipt = {"action": action, "request_id": request_id, "workspace": scope, "workspace_identity": list(identity),
                   "topic_id": topic_id, "title": topic["title"], "sender": sender, "provider": provider,
                   "source_provider": topic["origin"]["provider"], "source_thread_id": topic["origin"]["thread_id"],
                   "thread_id": thread, "fingerprint": fingerprint, "state": "unknown", "created_at": now()}
        receipt["updated_at"] = receipt["created_at"]
        details = {"project": scope, "provider": provider, "title": topic["title"], "topic_id": topic_id,
                   "source_provider": receipt["source_provider"], "source_thread_id": receipt["source_thread_id"], "prompt": text}
        if binding:
            details.update(thread_id=thread, conversation_title=binding.get("title"))
        if project_id:
            details["project_id"] = receipt["project_id"] = project_id
        try:
            project_consent.confirm(action, **details)
        except SwarmError as error:
            if error.code == "consent_denied":
                write_json(path, {**receipt, "state": "denied", "error_code": error.code})
            raise
        project_actions._verify(records, workspace, scope, identity, sender)
        if project_id:
            codex_projects.require_project(records, scope, project_id)
            if binding:
                selected = codex_threads.require_thread(records, scope, thread, project_id=project_id)
                if (selected.get("id"), selected.get("workspace")) != (thread, scope):
                    raise SwarmError("native_project_mismatch", "The conversation no longer matches the approved project")
            project_actions._verify(records, workspace, scope, identity, sender)
        current = topics.current(records, scope)
        if current["topic_id"] != topic_id or current["origin"] != topic["origin"] or _binding(current, provider) != binding:
            raise SwarmError("topic_changed", "The approved topic or native address changed")
        registered, _ = handoff._source(records, scope)
        if registered["agent_id"] != sender:
            raise SwarmError("handoff_sender_invalid", "The calling session changed after approval")
        if binding:
            try:
                _send(records, path, receipt, registered, text)
            except SwarmError as error:
                # The transports persist an attempted write before touching a native
                # provider. Preserve an uncertain acknowledgement if one exists.
                if not receipt.get("delivery_id") or not _receipt_target(records, receipt):
                    write_json(path, {**receipt, "state": "not_sent", "error_code": error.code})
                raise
        else:
            call_id = "call_" + uuid.uuid4().hex
            receipt["call_id"] = call_id
            write_json(path, receipt)
            topics.reserve_slot(records, topic_id, provider, sender=sender, request_id=request_id,
                                call_id=call_id, project_id=project_id)
            try:
                engine.start_call(records, provider, text, scope, controller=sender, title=topic["title"], project_id=project_id,
                                  _reserved_call_id=call_id, return_mode="wait", delegate_approvals=False,
                                  include_mentioned_attachments=False)
            except SwarmError as error:
                if not (records.call(call_id) / "task.json").exists():
                    topics.release_slot(records, topic_id, provider, sender=sender, request_id=request_id)
                    receipt.pop("call_id")
                    write_json(path, {**receipt, "state": "not_sent", "error_code": error.code})
                raise
        return _settle(records, path, receipt)


def status(records, workspace, request_id):
    scope, source, topic = _member(records, workspace)
    path = _path(records, topic["topic_id"], source["agent_id"], request_id)
    with platform.bookkeeping_lease(path.with_suffix(".lock")):
        receipt = read_json(path)
        if (not receipt or receipt["workspace"] != scope or receipt["sender"] != source["agent_id"]
                or receipt["workspace_identity"] != list(project_actions._directory_id(scope))):
            raise SwarmError("topic_request_not_found", "No route matches this caller and project")
        with topics.slot_lease(records, topic["topic_id"], receipt["provider"]):
            return _settle(records, path, receipt)
