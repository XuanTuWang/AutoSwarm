"""User-approved associations between exact native conversations in one project."""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

from . import handoff, hosts, managed_handoff, messages, native_handoff_threads, platform, project_actions, project_consent
from .desk import codex_threads
from .providers import canonical
from .records import SwarmError, read_json, write_json


def _registry(records):
    return records.home / "conversation-topics" / "registry.json"


def _valid_topic(key, topic):
    if (not isinstance(key, str) or not re.fullmatch(r"topic_[0-9a-f]{32}", key)
            or not isinstance(topic, dict) or topic.get("topic_id") != key
            or not all(isinstance(topic.get(field), str) and topic[field] for field in ("topic_id", "title", "workspace"))
            or not isinstance(topic.get("workspace_identity"), list) or len(topic["workspace_identity"]) != 2
            or not all(type(value) is int for value in topic["workspace_identity"])
            or not isinstance(topic.get("bindings"), dict) or not topic["bindings"]
            or not isinstance(topic.get("pending", {}), dict)):
        return False
    return (all(isinstance(entry, dict) and entry.get("provider") == provider and isinstance(provider, str)
                and isinstance(entry.get("thread_id"), str) and entry["thread_id"]
                and isinstance(entry.get("title"), str) for provider, entry in topic["bindings"].items())
            and all(isinstance(slot, dict) and all(isinstance(slot.get(k), str) and slot[k]
                    for k in ("sender", "request_id", "call_id")) for slot in topic.get("pending", {}).values()))


def _read(records):
    try:
        state = read_json(_registry(records), {"version": 1, "topics": {}, "requests": {}})
    except ValueError as error:
        raise SwarmError("topic_registry_invalid", "Cannot read this conversation topic registry") from error
    if not isinstance(state, dict) or state.get("version") != 1 or not all(
            isinstance(state.get(key), dict) for key in ("topics", "requests")):
        raise SwarmError("topic_registry_invalid", "Cannot read this conversation topic registry")
    if (not all(_valid_topic(key, topic) for key, topic in state["topics"].items())
            or not all(isinstance(item, dict) and isinstance(item.get("fingerprint"), str)
                       and isinstance(item.get("topic_id"), str) and item["topic_id"] in state["topics"] for item in state["requests"].values())):
        raise SwarmError("topic_registry_invalid", "The retained conversation topic records are incomplete")
    return state


def _edit(records, update):
    path = _registry(records)
    with platform.bookkeeping_lease(path.with_suffix(".lock")):
        state = _read(records)
        result = update(state)
        write_json(path, state)
        return result


def _identity_error():
    return SwarmError("topic_identity_unavailable", "This client has no verified native conversation ID. "
                      "Use this topic from its native conversation or select a conversation in Desk.")


def _call_endpoint(records, source, scope):
    directory, task = records.require(source["call_id"])
    if ((task.get("agent_id") or directory.name) != source["agent_id"] or task.get("controller_id") != source["owner_id"]
            or not task.get("workspace") or str(Path(task["workspace"]).resolve()) != scope):
        raise _identity_error()
    ids = {item.get("native_session_id") for item in
           (task, read_json(directory / "handle.json", {}) or {}, read_json(directory / "result.json", {}) or {})
           if item.get("native_session_id")}
    if len(ids) != 1:
        raise _identity_error()
    provider, thread = canonical(task["provider"]), ids.pop()
    if handoff._native_sender(records, {"host": provider, "session_id": thread}) != source["agent_id"]:
        raise _identity_error()
    return {"provider": provider, "thread_id": thread, "title": source.get("title") or ""}


def _actor(records, workspace):
    scope, source = project_actions.project_scope(records, workspace)
    if source.get("call_id"):
        caller = os.environ.get("AUTOSWARM_CALL_ID")
        if caller and caller != source["call_id"]:
            raise _identity_error()
        endpoint = _call_endpoint(records, source, scope)
    else:
        parent = source.get("parent") or {}
        if not parent.get("host") or not isinstance(parent.get("session_id"), str) or not parent["session_id"].strip():
            raise _identity_error()
        endpoint = {"provider": canonical(parent["host"]), "thread_id": parent["session_id"], "title": ""}
    return scope, source, endpoint


def _desk_actor(records, workspace, agent_id, controller):
    from .desk import control
    controller = control._controller_id(records, controller)
    control._human(records, controller)
    source = read_json(messages.agent_path(records, agent_id) / "agent.json") or {}
    if (source.get("agent_id") != agent_id or source.get("owner_id") != controller or not source.get("call_id")
            or control.is_assistant(source)):
        raise _identity_error()
    scope = handoff._scope(workspace)
    return scope, source, _call_endpoint(records, source, scope)


def _member(state, endpoint):
    provider, native = endpoint["provider"], endpoint["thread_id"]
    matches = [topic for topic in state["topics"].values()
               if topic["bindings"].get(provider, {}).get("thread_id") == native]
    if len(matches) > 1:
        raise SwarmError("topic_registry_invalid", "This conversation belongs to more than one topic")
    return matches[0] if matches else None


def _check_workspace(topic, scope):
    if topic["workspace"] != scope or topic["workspace_identity"] != list(project_actions._directory_id(scope)):
        raise SwarmError("topic_workspace_mismatch", "The topic belongs to a different project directory")


def _claim(source):
    return {"agent_id": source["agent_id"], "owner_id": source.get("owner_id")} if source.get("call_id") else None


def _matching_actor(records, topic, binding, source):
    claim = _claim(source)
    if binding.get("manager") == claim:
        return claim is not None or binding.get("native_actor", source["agent_id"]) == source["agent_id"]
    if binding.get("manager") is not None or not claim:
        return False
    # An external chat can become managed when a topic route explicitly resumes
    # its native ID. Require the downstream receipt of that exact approved route.
    for path in (records.home / "topic-routes" / topic["topic_id"]).glob("*.json"):
        route = read_json(path) or {}
        if ((route.get("action"), route.get("topic_id"), route.get("provider"), route.get("thread_id"),
             route.get("sender"), route.get("workspace"), route.get("transport"))
                != ("send_topic", topic["topic_id"], binding["provider"], binding["thread_id"],
                    claim["owner_id"], topic["workspace"], "handoff")):
            continue
        sender, delivery = route["sender"], route.get("delivery_id") or ""
        if not isinstance(delivery, str) or not delivery.startswith("handoff_") or not delivery[8:].isalnum():
            continue
        bucket = "handoffs" if binding["provider"] == "codex" else "managed-handoffs"
        sent = read_json(records.home / bucket / sender / (delivery + ".json")) or {}
        if (sent.get("user_approved") is not True or sent.get("receipt_id") != delivery
                or sent.get("workspace") != topic["workspace"] or sent.get("thread_id") != binding["thread_id"]
                or not sent.get("call_id")):
            continue
        _, task = records.require(sent["call_id"])
        if (task.get("controller_id") == sender and (task.get("agent_id") or sent["call_id"]) == claim["agent_id"]
                and task.get("provider") == binding["provider"]):
            return True
    return False


def _current_topic(records, state, scope, endpoint, source):
    topic = _member(state, endpoint)
    if topic is None:
        raise SwarmError("topic_not_linked", "This conversation has no topic. Ask the user before starting one.")
    _check_workspace(topic, scope)
    if not _matching_actor(records, topic, topic["bindings"][endpoint["provider"]], source):
        raise _identity_error()
    return topic


def workspace_for_actor(records):
    if call_id := os.environ.get("AUTOSWARM_CALL_ID"):
        _, task = records.require(call_id)
        scope = task.get("workspace")
        _actor(records, scope)
        return handoff._scope(scope)
    parent = hosts.detect_parent() or {}
    if not parent and os.environ.get("CLAUDE_SESSION_ID"):
        parent = {"host": "claude-code", "session_id": os.environ["CLAUDE_SESSION_ID"]}
    if not parent.get("host") or not parent.get("session_id"):
        raise _identity_error()
    scope = parent.get("workspace")
    if not scope:
        endpoint = {"provider": canonical(parent["host"]), "thread_id": parent["session_id"]}
        topic = _member(_read(records), endpoint)
        if not topic:
            raise SwarmError("topic_not_linked", "Select the project directory for the first topic operation.")
        scope = topic["workspace"]
        _, source, origin = _actor(records, scope)
        _current_topic(records, _read(records), scope, origin, source)
    else:
        _actor(records, scope)
    return handoff._scope(scope)


def _public(topic):
    return {**{key: topic[key] for key in ("topic_id", "title", "workspace")},
            "bindings": [{field: topic["bindings"][provider][field] for field in ("provider", "thread_id", "title")}
                         for provider in sorted(topic["bindings"])]}


def desk_topics(records):
    result = []
    for topic in _read(records)["topics"].values():
        try:
            _check_workspace(topic, topic["workspace"])
        except (OSError, SwarmError):
            continue
        result.append(_public(topic))
    return result


def _visible(records, scope, source, entry):
    provider, native = entry["provider"], entry["thread_id"]
    claimed, allowed = managed_handoff._bindings(records, scope, provider, source)
    if native in allowed:
        return True
    # A native parent can receive messages from its workers without a retained call.
    owner = source.get("owner_id")
    if not owner or native in claimed:
        return False
    parent = read_json(messages.agent_path(records, owner) / "agent.json") or {}
    address = parent.get("parent") or {}
    return (parent.get("agent_id") == owner and not parent.get("call_id") and not parent.get("owner_id")
            and address.get("host") == provider and address.get("session_id") == native
            and messages.parent_id(address) == owner and messages.can_send(source, parent))


def _view(records, topic, source, origin):
    result = _public(topic)
    mine = next(row for row in result["bindings"] if row["provider"] == origin["provider"])
    def visible(entry):
        if entry == mine:
            return True
        binding = topic["bindings"][entry["provider"]]
        address = {"host": entry["provider"], "session_id": entry["thread_id"]}
        try:
            current_owner = handoff._native_sender(records, address)
        except SwarmError:
            return False
        if current_owner:
            if not _matching_actor(records, topic, binding, messages.agent(records, current_owner)):
                return False
        elif binding.get("manager") is not None:
            return False
        return not source.get("call_id") or _visible(records, topic["workspace"], source, entry)

    result["bindings"] = [entry for entry in result["bindings"] if visible(entry)]
    return {**result, "origin": mine, "source_provider": mine["provider"], "source_thread_id": mine["thread_id"]}


def _reserved_topic(state, scope, source, origin):
    matches = []
    for topic in state["topics"].values():
        slot = topic.get("pending", {}).get(origin["provider"]) or {}
        if (slot.get("call_id"), slot.get("sender")) == (source["call_id"], source["owner_id"]):
            _check_workspace(topic, scope)
            matches.append(topic)
    if len(matches) > 1:
        raise SwarmError("topic_binding_conflict", "More than one topic reserved this conversation")
    return matches[0] if matches else None


def _creation_ready(records, call_id, provider, slot):
    if provider != "codex":
        return
    directory, task = records.require(call_id)
    result = read_json(directory / "result.json", {}) or {}
    handle = read_json(directory / "handle.json", {}) or {}
    if (slot.get("project_id") != task.get("project_id") or
            result.get("error_code") in {"native_title_failed", "native_project_mismatch"}):
        raise SwarmError("topic_binding_conflict", "Codex did not confirm the approved native project and conversation")
    if not handle.get("native_turn_id") and result.get("outcome") != "completed":
        raise SwarmError("topic_binding_pending", "Codex has not accepted the new conversation's first turn")


def current(records, workspace):
    scope, source, origin = _actor(records, workspace)
    state = _read(records)
    if not _member(state, origin) and source.get("call_id") and _reserved_topic(state, scope, source, origin):
        # A child can call back before its creator polls. The reserved call and its
        # verified retained owner are the proof, even in the child's first turn.
        def accept(state):
            topic = _reserved_topic(state, scope, source, origin)
            if topic:
                slot = topic["pending"][origin["provider"]]
                _creation_ready(records, source["call_id"], origin["provider"], slot)
                _bind(state, topic, {**origin, "manager": _claim(source)})
                del topic["pending"][origin["provider"]]
            return _current_topic(records, state, scope, origin, source)
        topic = _edit(records, accept)
    else:
        topic = _current_topic(records, state, scope, origin, source)
    return _view(records, topic, source, origin)


def _native_row(records, scope, provider, native):
    if provider == "codex":
        row = codex_threads.require_thread(records, scope, native)
    elif provider in native_handoff_threads.NATIVE_HISTORY_PROVIDERS:
        row = native_handoff_threads.require_thread(records, scope, native, provider=provider)
    else:
        raise _identity_error()
    if row.get("id") != native or row.get("workspace") != scope:
        raise SwarmError("topic_workspace_mismatch", "The native conversation does not belong to this project")
    return row


def _target(records, scope, source, provider, native):
    claimed, allowed = managed_handoff._bindings(records, scope, provider, source)
    if native in allowed:
        return allowed[native]
    if native in claimed or source.get("call_id"):
        raise SwarmError("topic_target_unavailable", "This conversation is unavailable to this caller in this project")
    return _native_row(records, scope, provider, native)


def _title(value):
    if not isinstance(value, str) or not value.strip():
        raise SwarmError("invalid_input", "Provide a nonempty topic title")
    return value.strip()


def _request(records, source, request_id):
    # Same stable key conventions as project creation. Store receipts with the mutation atomically.
    project_actions._receipt(records, source["agent_id"], request_id)
    return project_actions._fingerprint(source["agent_id"], request_id)


def _check_request(state, key, fingerprint):
    previous = state["requests"].get(key)
    if previous and previous["fingerprint"] != fingerprint:
        raise SwarmError("topic_request_conflict", "This request ID already belongs to a different topic operation")
    return previous


def _begin(records, resolve, title, request_id):
    title = _title(title)
    scope, source, origin = resolve()
    identity = list(project_actions._directory_id(scope))
    key = _request(records, source, request_id)
    fingerprint = project_actions._fingerprint("begin", scope, identity, origin["provider"], origin["thread_id"], title)

    def apply(state):
        if identity != list(project_actions._directory_id(scope)):
            raise SwarmError("project_changed", "The selected directory changed during approval")
        _check_request(state, key, fingerprint)
        existing = _member(state, origin)
        if source.get("call_id") and _reserved_topic(state, scope, source, origin):
            raise SwarmError("topic_binding_pending", "This call already has an approved topic. Use topic-current.")
        if existing:
            _current_topic(records, state, scope, origin, source)
            if existing["title"] != title:
                raise SwarmError("topic_already_linked", "This conversation already belongs to a different topic")
            topic = existing
        else:
            topic_id = "topic_" + uuid.uuid4().hex
            binding = {**origin, "manager": _claim(source)}
            if not source.get("call_id"):
                binding["native_actor"] = source["agent_id"]
            topic = {"topic_id": topic_id, "title": title, "workspace": scope, "workspace_identity": identity,
                     "bindings": {origin["provider"]: binding}}
            state["topics"][topic_id] = topic
        state["requests"][key] = {"fingerprint": fingerprint, "topic_id": topic["topic_id"]}
        return topic

    with platform.bookkeeping_lease(_registry(records).parent / "requests" / (key + ".lock")):
        state = _read(records)
        if prior := _check_request(state, key, fingerprint):
            topic = _current_topic(records, state, scope, origin, source)
            if prior["topic_id"] != topic["topic_id"]:
                raise _identity_error()
        else:
            project_consent.confirm("begin_topic", project=scope, title=title, provider=origin["provider"],
                                    thread_id=origin["thread_id"])
            if not source.get("call_id") and not (source.get("parent") or {}).get("workspace"):
                row = _native_row(records, scope, origin["provider"], origin["thread_id"])
                origin["title"] = row.get("title") or ""
            _unchanged(resolve, scope, identity, source, origin)
            topic = _edit(records, apply)
        return _view(records, topic, source, origin)


def _unchanged(resolve, scope, identity, source, origin):
    directory, now, endpoint = resolve()
    if (scope != directory or identity != list(project_actions._directory_id(directory))
            or source["agent_id"] != now["agent_id"] or endpoint["provider"] != origin["provider"]
            or endpoint["thread_id"] != origin["thread_id"]):
        raise SwarmError("project_changed", "The calling conversation or project changed during approval")


def begin(records, workspace, title, *, request_id):
    return _begin(records, lambda: _actor(records, workspace), title, request_id)


def begin_desk(records, workspace, title, *, agent_id, request_id, controller=None):
    return _begin(records, lambda: _desk_actor(records, workspace, agent_id, controller), title, request_id)


def slot_lease(records, topic_id, provider):
    key = project_actions._fingerprint(topic_id, provider)
    return platform.bookkeeping_lease(_registry(records).parent / "slots" / (key + ".lock"))


def link(records, workspace, provider, thread_id, *, request_id):
    provider = project_actions._provider(provider)
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise SwarmError("invalid_input", "Select an exact native conversation ID")
    scope, source, origin = _actor(records, workspace)
    state = _read(records)
    topic = _current_topic(records, state, scope, origin, source)
    key = _request(records, source, request_id)
    tid, identity = topic["topic_id"], topic["workspace_identity"]
    fp = project_actions._fingerprint("link", tid, provider, thread_id)
    with platform.bookkeeping_lease(_registry(records).parent / "requests" / (key + ".lock")):
        state = _read(records)
        if _check_request(state, key, fp):
            return _view(records, _current_topic(records, state, scope, origin, source), source, origin)
        project_consent.confirm("link_topic", project=scope, title=topic["title"], topic_id=tid,
                                provider=provider, thread_id=thread_id)
        _unchanged(lambda: _actor(records, workspace), scope, identity, source, origin)
        with slot_lease(records, tid, provider):
            row = _target(records, scope, source, provider, thread_id)
            entry = {"provider": provider, "thread_id": thread_id, "title": row.get("title") or ""}
            def apply(state):
                topic = _current_topic(records, state, scope, origin, source)
                if topic["topic_id"] != tid:
                    raise _identity_error()
                if row.get("agent_id"):
                    target = messages.agent(records, row["agent_id"])
                    entry["manager"] = _claim(target)
                    if target.get("call_id") and _reserved_topic(state, scope, target, entry):
                        raise SwarmError("topic_binding_pending", "The new conversation already has an approved topic")
                if provider in topic.get("pending", {}):
                    raise SwarmError("topic_binding_pending", "Another request has reserved this provider for this topic")
                _bind(state, topic, entry)
                state["requests"][key] = {"fingerprint": fp, "topic_id": tid}
                return topic
            topic = _edit(records, apply)
        return _view(records, topic, source, origin)


def _bind(state, topic, entry):
    owner = _member(state, entry)
    previous = topic["bindings"].get(entry["provider"])
    if (owner and owner["topic_id"] != topic["topic_id"]) or (previous and previous["thread_id"] != entry["thread_id"]):
        raise SwarmError("topic_binding_conflict", "The provider or conversation is already linked")
    if not previous:
        topic["bindings"][entry["provider"]] = entry


# Routing holds the provider slot lease while reserving, launching, or fulfilling.
# The reservation survives process exit. Each edit still locks the single shared registry.
def provider_occupied(records, topic_id, provider):
    return provider in _read(records)["topics"][topic_id]["bindings"]


def read_slot(records, topic_id, provider):
    return _read(records)["topics"][topic_id].get("pending", {}).get(provider)


def reserve_slot(records, topic_id, provider, *, sender, request_id, call_id, project_id=None):
    reservation = {"sender": sender, "request_id": request_id, "call_id": call_id}
    if project_id is not None:
        reservation["project_id"] = project_id
    def apply(state):
        topic = state["topics"][topic_id]
        pending = topic.setdefault("pending", {})
        if provider in topic["bindings"] or (provider in pending and pending[provider] != reservation):
            raise SwarmError("topic_binding_conflict", "This topic already has a binding or creation request for this provider")
        pending[provider] = reservation
    _edit(records, apply)


def release_slot(records, topic_id, provider, *, sender, request_id):
    def apply(state):
        pending = state["topics"][topic_id].get("pending", {})
        reservation = pending.get(provider)
        if reservation and (reservation["sender"], reservation["request_id"]) != (sender, request_id):
            raise SwarmError("topic_binding_conflict", "The provider slot belongs to another request")
        pending.pop(provider, None)
    _edit(records, apply)


def bind_created(records, workspace, topic_id, provider, thread_id, *, title, call_id):
    scope, source, origin = _actor(records, workspace)
    _, task = records.require(call_id)
    target = messages.agent(records, task.get("agent_id") or call_id)
    endpoint = _call_endpoint(records, target, scope)
    if (target.get("owner_id") != source["agent_id"] or target.get("call_id") != call_id
            or endpoint["provider"] != provider or endpoint["thread_id"] != thread_id):
        raise SwarmError("topic_binding_conflict", "The newly created call does not match the reserved conversation")
    endpoint["title"] = title or endpoint["title"]
    def apply(state):
        topic = _current_topic(records, state, scope, origin, source)
        slot = topic.get("pending", {}).get(provider) or {}
        previous = topic["bindings"].get(provider, {})
        if (topic["topic_id"] == topic_id and previous.get("thread_id") == thread_id
                and previous.get("manager") == _claim(target) and not slot):
            return topic  # The reserved child already completed the same binding.
        if topic["topic_id"] != topic_id or slot.get("sender") != source["agent_id"] or slot.get("call_id") != call_id:
            raise SwarmError("topic_binding_conflict", "The provider slot no longer matches this approved call")
        _creation_ready(records, call_id, provider, slot)
        _bind(state, topic, {**endpoint, "manager": _claim(target)})
        return topic
    return _view(records, _edit(records, apply), source, origin)
