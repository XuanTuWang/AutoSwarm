"""Consent-bound creation of project directories and native conversations."""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path

from . import engine, handoff, hosts, messages, platform, project_consent
from .providers import BINARIES, canonical, command_for
from .records import SwarmError, read_json, write_json


def project_scope(records, directory):
    """Verify the directory and the current sender without registering a new agent."""
    scope = handoff._scope(directory)
    source, _ = handoff._source(records, scope, create=False)
    retained = source.get("parent") or {}
    if retained and not retained.get("workspace"):
        # A host first seen without cwd may now provide a project binding. Keep that narrower
        # scope for this request without rewriting the pre-existing host identity.
        current = hosts.detect_parent() or {}
        if current.get("workspace") and messages.parent_id(current) == source["agent_id"]:
            source = {**source, "parent": {**retained, "workspace": current["workspace"]}}
    return scope, source


def _directory_id(path):
    stat = os.stat(path)
    return stat.st_dev, stat.st_ino


def _verify(records, selected, scope, identity, sender):
    try:
        current, source = project_scope(records, selected)
        if current == scope and _directory_id(current) == identity and source["agent_id"] == sender:
            return
    except (OSError, RuntimeError) as error:
        raise SwarmError("project_changed", "The selected project is no longer available") from error
    raise SwarmError("project_changed", "The selected project or calling session changed during approval")


def _receipt(records, sender, request_id):
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise SwarmError("invalid_input", "Provide a stable request ID of at most 200 characters")
    key = hashlib.sha256(request_id.encode()).hexdigest()
    return records.home / "project-actions" / sender / (key + ".json")


def _fingerprint(*items):
    return hashlib.sha256(json.dumps(items).encode()).hexdigest()


def _previous(path, fingerprint):
    receipt = read_json(path)
    if receipt is not None and receipt["fingerprint"] != fingerprint:
        raise SwarmError("project_request_conflict", "This request ID already identifies another operation")
    return receipt


def _check_name(name):
    if (not isinstance(name, str) or not name.strip() or name in {".", ".."}
            or any(separator in name for separator in ("/", "\\", "\0")) or Path(name).drive):
        raise SwarmError("invalid_project_name", "Use one directory name directly under the selected parent")


def create_project(records, parent, name, *, request_id, provider=None):
    if provider is not None:
        provider = _provider(provider)
    _check_name(name)
    if not isinstance(parent, (str, Path)) or not Path(parent).is_absolute():
        raise SwarmError("invalid_workspace", "Select an absolute parent directory for the new project")
    scope, source = project_scope(records, parent)
    if source.get("call_id") or (source.get("parent") or {}).get("workspace"):
        raise SwarmError("handoff_workspace_mismatch", "This session is scoped to its project and cannot create another project")
    sender = source["agent_id"]
    identity = _directory_id(scope)
    target = Path(scope) / name
    path = _receipt(records, sender, request_id)
    fingerprint = _fingerprint("create_project", scope, identity, name, *([provider] if provider else []))
    with platform.bookkeeping_lease(path.with_suffix(".lock")):
        old = _previous(path, fingerprint)
        if old:
            if (old["state"] not in {"created", "registering"} or target.is_symlink() or not target.is_dir()
                    or list(_directory_id(target)) != old.get("identity")):
                raise SwarmError("project_creation_unknown", "Check the approved directory before requesting another creation")
        else:
            if os.mkdir not in os.supports_dir_fd:
                raise SwarmError("project_creation_unavailable", "This system cannot create a directory relative to a verified parent")
            project_consent.confirm("create_project", project=str(target), parent=scope, **({"provider": provider} if provider else {}))
            _verify(records, parent, scope, identity, sender)
            _, approved_source = project_scope(records, parent)
            if approved_source.get("call_id") or (approved_source.get("parent") or {}).get("workspace"):
                raise SwarmError("handoff_workspace_mismatch", "The calling session is now restricted to its own project")
            if os.path.lexists(target):
                raise SwarmError("project_exists", "A file or directory already has this name")
            fd = os.open(scope, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                parent_stat = os.fstat(fd)
                if (parent_stat.st_dev, parent_stat.st_ino) != identity:
                    raise SwarmError("project_changed", "The approved parent directory changed")
                write_json(path, {"fingerprint": fingerprint, "state": "unknown"})
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError as error:
                    raise SwarmError("project_exists", "A file or directory already has this name") from error
                made = os.stat(name, dir_fd=fd, follow_symlinks=False)
                _verify(records, parent, scope, identity, sender)
                if target.is_symlink() or _directory_id(target) != (made.st_dev, made.st_ino):
                    raise SwarmError("project_changed", "The created directory changed before it could be verified")
                old = {"fingerprint": fingerprint, "state": "registering" if provider == "codex" else "created",
                       "identity": [made.st_dev, made.st_ino]}
                if provider == "codex":
                    old["native_key"] = str(uuid.uuid4())
                write_json(path, old)
            finally:
                os.close(fd)
        if old["state"] == "registering":
            from . import codex_projects
            try:
                project_id = codex_projects.register(records, target, name, old["native_key"])
            except SwarmError as error:
                raise SwarmError("project_registration_pending",
                                 "The directory exists. Retry this same request ID to finish Codex project registration") from error
            old.update(project_id=project_id, state="created")
            write_json(path, old)
    result = {"request_id": request_id, "workspace": str(target), "state": "created"}
    if provider == "codex":
        result["project_id"] = old["project_id"]
    elif provider:
        result["project_type"] = "directory"
    return result


def _provider(name):
    provider = canonical(name) if isinstance(name, str) else None
    if provider not in BINARIES:
        raise SwarmError("invalid_provider", "Select a registered conversation provider")
    return provider


def _thread_view(records, receipt):
    view = {field: receipt[field] for field in ("request_id", "workspace", "provider", "title", "call_id")}
    view.update(state="unknown", thread_id=None, project_id=receipt.get("project_id"))
    try:
        info = engine.inspect_call(records, receipt["call_id"])
    except SwarmError as error:
        if error.code == "call_not_found":
            return view
        raise
    if (info.get("controller_id") != receipt["sender"] or info.get("workspace") != receipt["workspace"]
            or info.get("provider") != receipt["provider"]):
        raise SwarmError("project_request_mismatch", "The conversation no longer matches the authorized request")
    outcome = (info.get("result") or {}).get("outcome")
    view["thread_id"] = info.get("native_session_id")
    if outcome:
        view["state"] = outcome
        code = (info.get("result") or {}).get("error_code")
        if code in {"native_project_mismatch", "native_title_failed"}:
            view["error_code"] = code
    elif info["state"] == "running":
        view["state"] = "running" if view["thread_id"] else "pending"
    return view


def create_thread(records, workspace, provider, prompt, *, request_id, title=None, project_id=None):
    provider = _provider(provider)
    if project_id is not None and (provider != "codex" or not isinstance(project_id, str) or not project_id.strip()):
        raise SwarmError("invalid_input", "Provide a Codex project ID only for a new Codex conversation")
    if (not isinstance(prompt, str) or not prompt.strip()
            or (title is not None and (not isinstance(title, str) or not title.strip()))):
        raise SwarmError("invalid_input", "Provide a first message and an optional text title")
    scope, source = project_scope(records, workspace)
    sender = source["agent_id"]
    identity = _directory_id(scope)
    path = _receipt(records, sender, request_id)
    fingerprint = _fingerprint("create_thread", scope, identity, provider, project_id, title, prompt)
    with platform.bookkeeping_lease(path.with_suffix(".lock")):
        receipt = _previous(path, fingerprint)
        if not receipt:
            # Validate availability first. The user's single approval covers the fresh session and its first turn.
            command_for(provider, records.config())
            project = {"project_id": project_id} if project_id is not None else {}
            project_consent.confirm("create_thread", project=scope, provider=provider, title=title, prompt=prompt, **project)
            _verify(records, workspace, scope, identity, sender)
            if project_id is not None:
                from .codex_projects import require_project
                require_project(records, scope, project_id)
                _verify(records, workspace, scope, identity, sender)
            registered, _ = handoff._source(records, scope)
            if registered["agent_id"] != sender:
                raise SwarmError("handoff_sender_invalid", "The calling session changed after approval")
            # Persist the address before launch. A lost acknowledgement can be recovered by reading that
            # one call; an uncertain launch is never retried automatically.
            call_id = "call_" + uuid.uuid4().hex
            receipt = {"action": "create_thread", "sender": sender, "workspace": scope, "provider": provider,
                       "request_id": request_id, "title": title, "call_id": call_id, "fingerprint": fingerprint,
                       "workspace_identity": identity, "project_id": project_id}
            write_json(path, receipt)
            engine.start_call(records, provider, prompt, scope, controller=sender, title=title, project_id=project_id,
                              _reserved_call_id=call_id, return_mode="wait", delegate_approvals=False,
                              include_mentioned_attachments=False)
        return _thread_view(records, receipt)


def thread_status(records, workspace, provider, request_id):
    provider = _provider(provider)
    scope, source = project_scope(records, workspace)
    path = _receipt(records, source["agent_id"], request_id)
    receipt = read_json(path)
    if (not receipt or receipt.get("action") != "create_thread" or receipt["sender"] != source["agent_id"]
            or receipt["workspace"] != scope or receipt["provider"] != provider
            or receipt["workspace_identity"] != list(_directory_id(scope))):
        raise SwarmError("project_request_not_found", "No conversation creation request matches this caller and project")
    return _thread_view(records, receipt)
