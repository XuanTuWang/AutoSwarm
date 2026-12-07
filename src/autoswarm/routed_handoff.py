"""One consented Codex turn. Its receipt observes the runner and never replays the message."""
from . import engine, handoff, hosts, platform
from .records import SwarmError, read_json, write_json


ACTIVE = {"pending", "submitted", "needs_approval"}
FIELDS = ("destination", "parent_thread_id", "thread_id", "title", "owner", "fallback_reason", "turn_id")


def _side_for_sender(records, path, entry):
    # Only receipts issued by this sender for this exact parent and host can nominate a child.
    if not entry["source_identity"]:
        return None
    candidates = []
    for other in path.parent.glob("handoff_*.json"):
        old = read_json(other) or {}
        if (old.get("parent_thread_id") == entry["parent_thread_id"] and old.get("planned_destination") == "side"
                and old.get("source_identity") == entry["source_identity"] and old.get("call_id")
                and old.get("workspace") == entry["workspace"] and old.get("sender") == entry["sender"]):
            candidates.append(old)
    for old in sorted(candidates, key=lambda item: item["enqueued_at"], reverse=True):
        try:
            call = engine.inspect_call(records, old["call_id"])
        except SwarmError:
            continue
        handle = call.get("handle") or {}
        if (call.get("controller_id") != entry["sender"] or call.get("workspace") != entry["workspace"]
                or call.get("provider") != "codex"):
            continue
        if not handle.get("destination") and call["state"] == "running":
            return None  # A concurrent request already reserved a turn for this sender.
        if handle.get("destination") != "side":
            continue
        child = call.get("native_session_id")
        if not child or child == entry["parent_thread_id"] or call["state"] == "running":
            return None
        if handoff.writer_status(records, child)["busy"] is not False:
            return None
        return child, handle.get("target_title")
    return None


def launch(records, path, entry, target, source, requested, approved, title, host, observed_busy=None):
    """Called with the receipt and selected parent leases held, after native visibility revalidation."""
    parent = entry["thread_id"]
    plan = ({"destination": "main", "busy": True, "owner": observed_busy}
            if observed_busy is not None else handoff.route_plan(records, parent, requested))
    route = approved or plan["destination"]
    if route not in ("main", "side", "fork") or (requested != "auto" and route != requested):
        raise SwarmError("invalid_input", "The approved route does not match the requested destination")
    host_names = {"codex": "Codex", "claude-code": "Claude", "dsh": "DSH"}
    label = host_names.get(host, entry["sender_label"])
    identity = entry["sender"] if source.get("source") != "project_mcp" else host if host in host_names else None
    prompt, parent_title = entry.pop("prompt"), title or parent
    entry.update(requested_destination=requested, planned_destination=route, parent_thread_id=parent,
                 parent_title=parent_title, source_identity=identity, owner=plan["owner"],
                 destination=None, thread_id=None, title=None)
    if route == "main" and plan["busy"] is not False:
        entry.update(state="busy", error_code="native_session_busy")
        write_json(path, entry)
        return entry

    # Pin the durable call address before launching. Recovery only inspects this address.
    call_id = "call_" + entry["receipt_id"][8:]
    summary = " ".join(prompt.split())[:60]
    child_title = f"{label} · {summary}"
    if route == "fork":
        child_title = f"{child_title}（来自 {parent_title}）"
    native = {"parent_thread_id": parent, "destination": route, "project_id": entry.get("project_id"),
              "title": parent_title if route == "main" else child_title, "parent_title": parent_title}
    agent_id = None
    if route == "main":
        if target and target.get("call_id"):
            agent_id = target["agent_id"]
        else:
            native["borrowed_parent"] = True
    if route == "side":
        side = _side_for_sender(records, path, entry)
        if side:
            native["reuse_thread_id"], native["reuse_title"] = side
    event = {"kind": "project_handoff", "from": f"{label} ({entry['sender']})", "content": prompt,
             "delivery_mode": "after_turn", "workspace": entry["workspace"], "call_id": call_id}
    entry.update(call_id=call_id, state="pending")
    write_json(path, entry)
    try:
        engine.start_call(records, "codex", hosts.result_message(event, records.home), entry["workspace"],
                          controller=entry["sender"], agent_id=agent_id, codex_route=native,
                          _reserved_call_id=call_id, return_mode="wait", delegate_approvals=False,
                          include_mentioned_attachments=False)
    except (OSError, ValueError, SwarmError) as error:
        # If the runner already exists, its own acknowledgement is authoritative.
        if not (records.call(call_id) / "handle.json").exists():
            code = getattr(error, "code", "runner_start_failed")
            entry.update(state="busy" if code == "session_busy" else "failed", error_code=code)
            write_json(path, entry)
    return entry


def begin_turn(records, call_id):
    """Order withdrawal against the one native turn/start; an ambiguous send is never repeated."""
    directory = records.call(call_id)
    with platform.bookkeeping_lease(directory / "route-turn.lock"):
        marker = directory / "route-turn.json"
        state = read_json(marker)
        if state:
            code = "withdrawn" if state["state"] == "withdrawn" else "native_delivery_uncertain"
            raise SwarmError(code, "This handoff is no longer available for sending")
        write_json(marker, {"state": "starting"})


def withdraw_pending(records, entry):
    if entry["state"] != "pending" or not entry.get("call_id"):
        raise SwarmError("handoff_not_withdrawable", "This handoff is no longer waiting to send")
    directory, task = records.require(entry["call_id"])
    if (not task.get("codex_route") or task.get("controller_id") != entry["sender"]
            or task.get("workspace") != entry["workspace"]):
        raise SwarmError("handoff_not_found", "The handoff call does not match this receipt")
    with platform.bookkeeping_lease(directory / "route-turn.lock"):
        marker = directory / "route-turn.json"
        if read_json(marker) or (directory / "result.json").exists():
            raise SwarmError("handoff_not_withdrawable", "The native send has started or already finished")
        write_json(marker, {"state": "withdrawn"})


def _live(records, entry, call):
    if (call.get("provider") != "codex" or call.get("workspace") != entry["workspace"]
            or call.get("controller_id") != entry["sender"]):
        return {"state": "failed", "error_code": "native_session_mismatch"}
    handle = call.get("handle") or {}
    native_id, route = call.get("native_session_id"), handle.get("destination")
    fields = {}
    if route:
        if (route not in {"main", "side", "fork"} or not native_id
                or ((route == "main") != (native_id == entry["parent_thread_id"]))
                or route not in (entry["planned_destination"], "fork" if entry["planned_destination"] == "side" else None)
                or (entry.get("thread_id") and entry["thread_id"] != native_id)):
            return {"state": "failed", "error_code": "native_session_mismatch"}
        fields.update(destination=route, thread_id=native_id, title=handle.get("target_title"),
                      fallback_reason=handle.get("fallback_reason"))
    turn = handle.get("native_turn_id")
    if turn:
        fields["turn_id"] = turn
    result = call.get("result") or {}
    if result:
        code = result.get("error_code")
        if result.get("outcome") == "completed" and route and turn:
            return {**fields, "state": "completed"}
        if code in {"native_session_busy", "session_busy"} and not turn:
            writer = handoff.writer_status(records, entry["parent_thread_id"])
            return {**fields, "state": "busy", "owner": writer["owner"], "error_code": code}
        if code == "withdrawn":
            return {**fields, "state": "not_sent", "error_code": code}
        return {**fields, "state": "failed", "error_code": code or "native_turn_failed"}
    if call["state"] == "interrupted":
        return {**fields, "state": "unknown", "error_code": "native_delivery_uncertain"}
    approvals = call.get("approvals") or []
    if approvals:
        public = ("call_id", "request_id", "kind", "native_request", "scopes", "response_format", "user_required")
        return {**fields, "state": "needs_approval", "approvals": [
            {key: approval[key] for key in public if key in approval} for approval in approvals]}
    return {**fields, "state": "submitted" if turn else "pending"}


def view(records, entry):
    value = {key: entry[key] for key in ("receipt_id", "call_id", "state", *FIELDS) if key in entry}
    code = entry.get("error_code")
    if entry["state"] in ACTIVE:
        try:
            call = engine.inspect_call(records, entry["call_id"])
            latest = _live(records, entry, call)
        except (SwarmError, OSError, ValueError):
            latest = {"state": "unknown", "error_code": "native_delivery_uncertain"}
        value.update(latest)
        code = latest.get("error_code")
    value["delivery"] = {"state": value["state"]}
    if code:
        value["delivery"]["error_code"] = code
    if value.get("turn_id") or value["state"] in {"busy", "not_sent", "completed"}:
        value["delivery"]["continued"] = bool(value.get("turn_id"))
    return value


def refresh(records, path, entry):
    live = view(records, entry)
    if live["state"] == "unknown" and live["delivery"].get("error_code") == "native_delivery_uncertain":
        # A temporarily unreadable runner must be inspectable again; never redeliver it.
        # Stop the observer when the runner cannot be recovered within the original lifetime.
        import time
        return time.time() < entry["expires_at"]
    updated = {**entry, "state": live["state"], "error_code": live["delivery"].get("error_code"),
               **{key: live[key] for key in FIELDS if key in live}}
    # Pending approval contents stay in the scoped native approval record.
    if updated != entry:
        write_json(path, updated)
    return updated["state"] in ACTIVE
