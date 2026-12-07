"""Native Codex delivery to an approved parent, its attachment, or an independent fork."""
import json
import mmap
import os
from pathlib import Path
import re
import stat
import time

from .records import SwarmError


def error_code(error):
    """Keep the native variant name, without exposing its message or provider data."""
    info = error.get("codexErrorInfo")
    if isinstance(info, dict) and len(info) == 1:
        info = next(iter(info))
    if isinstance(info, str) and re.fullmatch(r"[a-z][a-zA-Z0-9_]{0,63}", info):
        return re.sub(r"(?<!^)([A-Z])", r"_\1", info).lower()
    return None


def _unverified():
    return SwarmError("native_settings_unverified", "Could not preserve the selected thread's native settings")


_HEADER = rb'\s*\{\s*(?:"(?:timestamp|ordinal)"\s*:\s*(?:"[^"\\]*"|\d+)\s*,\s*)*"type"\s*:\s*'
_SETTINGS = rb'"event_msg"\s*,\s*"payload"\s*:\s*\{\s*"type"\s*:\s*'


def _rollout(thread):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    path = Path(thread["path"])
    path = path.parent.resolve() / path.name
    if not path.is_relative_to(home / "sessions") or not path.name.endswith("-" + thread["id"] + ".jsonl"):
        raise _unverified()
    return path


def _last_record(data, marker, header, thread_id, since):
    end = len(data)
    while end > since:
        at = data.rfind(marker, since, end)
        if at < 0:
            break
        begin = data.rfind(b"\n", 0, at) + 1
        if begin >= since and at - begin < 512 and re.fullmatch(header, data[begin:at]):
            stop = data.find(b"\n", at)
            if stop == -1 or stop - begin > 4 * 1024 * 1024:
                raise _unverified()
            payload = json.loads(data[begin:stop])["payload"]
            if marker == b'"turn_context"':
                return begin, payload
            if payload["thread_id"] == thread_id:
                return begin, payload["thread_settings"]
        end = at
    return -1, {}


def _metadata(thread, *, since=None):
    # Look at structural record headers from the end. Never decode message bodies, tool
    # results, session instructions, or settings carried over from the fork's ancestor.
    try:
        fd = os.open(_rollout(thread), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _unverified()
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                at, settings = _last_record(data, b'"thread_settings_applied"', _HEADER + _SETTINGS, thread["id"], since or 0)
                if since is None:
                    later, ctx = _last_record(data, b'"turn_context"', _HEADER, thread["id"], max(0, at))
                    if later > at:
                        return ctx
                if at >= 0 and isinstance(settings, dict):
                    return settings
    except (KeyError, TypeError, ValueError, OSError):
        pass
    raise _unverified()


def _legacy_policy(ctx):
    # Prefer the absolute profile from thread_settings_applied (the UI can change it
    # after a turn). These options reproduce built-ins. Verify the complete profile
    # again on the owned target before any prompt, including its explicit deny rules.
    profile = ctx.get("permission_profile") or {}
    old = ctx.get("sandbox_policy") or {}
    if not profile:
        if ctx.get("file_system_sandbox_policy") or not old:
            raise _unverified()
        return old
    if profile.get("type") == "disabled":
        if old and old.get("type") != "danger-full-access":
            raise _unverified()
        return {"type": "danger-full-access"}
    fs = profile.get("file_system") or {}
    entries = fs.get("entries") or []
    if (profile.get("type") != "managed" or fs.get("type") != "restricted"
            or profile.get("network") not in {"enabled", "restricted"}):
        raise _unverified()
    root_read = {"type": "special", "value": {"kind": "root"}}
    if not any(e.get("path") == root_read and e.get("access") == "read" for e in entries):
        raise _unverified()
    writes = [e["path"] for e in entries if e.get("access") == "write"]
    network = profile["network"] == "enabled"
    if not writes:
        if len(entries) != 1 or (old and old.get("type") != "read-only"):
            raise _unverified()
        return {"type": "read-only", "network_access": network}
    roots = [p["path"] for p in writes if p.get("type") == "path" and p["path"] != ctx["cwd"]]
    specials = {(p.get("value") or {}).get("kind") for p in writes if p.get("type") == "special"}
    if ({"type": "path", "path": ctx["cwd"]} not in writes or (old and old.get("type") != "workspace-write")
            or not specials.issubset({"tmpdir", "slash_tmp"})):
        raise _unverified()
    allowed_roots = {ctx["cwd"], *roots}
    for entry in entries:
        path = entry["path"]
        if entry.get("access") == "write":
            if path.get("type") not in {"path", "special"}:
                raise _unverified()
        elif path != root_read:
            target = Path(path.get("path", ""))
            if (entry.get("access") != "read" or path.get("type") != "path" or str(target.parent) not in allowed_roots
                    or target.name not in {".git", ".agents", ".codex", ".aws"}):
                raise _unverified()
    return {"type": "workspace-write", "network_access": network, "writable_roots": roots,
            "exclude_tmpdir_env_var": "tmpdir" not in specials, "exclude_slash_tmp": "slash_tmp" not in specials}


def _settings(thread):
    ctx = _metadata(thread)
    try:
        model = ctx.get("model") or thread.get("model")
        provider = ctx.get("model_provider_id") or thread["modelProvider"]
        options = {"model": model, "modelProvider": provider, "approvalPolicy": ctx["approval_policy"],
                   "approvalsReviewer": ctx.get("approvals_reviewer", "user")}
        if ctx["cwd"] != thread["cwd"] or not all(options.values()):
            raise _unverified()
        if ctx.get("runtime_workspace_roots") is not None:
            options["runtimeWorkspaceRoots"] = ctx["runtime_workspace_roots"]
        profile = ctx.get("permission_profile")
        active = ctx.get("active_permission_profile") or {}
        if profile and active.get("id"):
            options["permissions"] = active["id"]
            return options, None, ctx
        policy = _legacy_policy(ctx)
        mode = policy["type"]
        sandbox = {"type": {"danger-full-access": "dangerFullAccess", "read-only": "readOnly",
                            "workspace-write": "workspaceWrite"}[mode]}
        options["sandbox"] = mode
        if mode != "danger-full-access":
            sandbox["networkAccess"] = policy.get("network_access", False)
        if mode == "workspace-write":
            writable = {"writable_roots": policy.get("writable_roots", []), "network_access": sandbox["networkAccess"],
                        "exclude_tmpdir_env_var": policy.get("exclude_tmpdir_env_var", False),
                        "exclude_slash_tmp": policy.get("exclude_slash_tmp", False)}
            options["config"] = {"sandbox_workspace_write": writable}
            sandbox.update(writableRoots=writable["writable_roots"], excludeTmpdirEnvVar=writable["exclude_tmpdir_env_var"],
                           excludeSlashTmp=writable["exclude_slash_tmp"])
        return options, sandbox, ctx
    except (KeyError, TypeError, AttributeError):
        raise _unverified() from None


def _writer_busy(error):
    return "already has an active writer" in str(error.get("message", "")).lower()


class CodexRoute:
    def __init__(self, native):
        self.native = native
        self.route = native.task["codex_route"]
        self.parent = self.route["parent_thread_id"]
        self.workspace = native.task["workspace"]
        self.destination = self.route["destination"]
        self.fallback = None

    def start(self):
        self.native.request("thread/read", {"threadId": self.parent, "includeTurns": False}, self._parent)

    def _parent(self, value):
        thread = value["thread"]
        if thread["id"] != self.parent or thread.get("cwd") != self.workspace:
            raise SwarmError("native_session_mismatch", "The selected parent no longer matches the project")
        self.project = thread.get("projectId")
        if self.route.get("project_id") is not None and self.route["project_id"] != self.project:
            raise SwarmError("native_project_mismatch", "The selected parent changed its project")
        self.options, self.sandbox, self.settings = _settings(thread)
        effort = self.settings.get("effort") or thread.get("reasoningEffort")
        self.native.route_options = {"effort": effort} if effort else {}
        self.history_mode = thread.get("historyMode")
        self.parent_title = thread.get("name") or self.route.get("parent_title") or self.parent
        if self.destination == "main":
            self._resume(self.parent)
        elif self.destination == "side" and self.route.get("reuse_thread_id"):
            self.native.request("thread/read", {"threadId": self.route["reuse_thread_id"], "includeTurns": False},
                                self._candidate, self._reuse_error)
        else:
            self._fork()

    def _candidate(self, value):
        thread = value["thread"]
        if (thread.get("id") != self.route["reuse_thread_id"] or thread.get("attachedToThreadId") != self.parent
                or thread.get("forkedFromId") != self.parent or thread.get("cwd") != self.workspace
                or thread.get("projectId") != self.project):
            raise SwarmError("native_session_mismatch", "The retained attachment no longer matches its parent")
        if (thread.get("status") or {}).get("type") == "active":
            self._fork()
        else:
            self._resume(thread["id"])

    def _reuse_error(self, error):
        message = str(error.get("message", "")).lower()
        if _writer_busy(error) or "thread not found" in message or "no rollout found" in message:
            self._fork()
        else:
            raise SwarmError("native_session_unavailable", "Could not verify the retained attachment")

    def _resume(self, target):
        self.native.request("thread/resume", {"threadId": target, "excludeTurns": True, **self.options},
                            lambda value: self._ready(value, target),
                            self._reuse_error if self.destination == "side" else None)

    def _fork(self):
        if self.destination == "side" and self.history_mode == "legacy":
            self.destination, self.fallback = "fork", "attachment_requires_paginated_history"
        params = {"threadId": self.parent, "excludeTurns": True, **self.options}
        if self.destination == "side":
            params["attachToSource"] = True
        else:
            params["deferGoalContinuation"] = True
        self.native.request("thread/fork", params, self._ready,
                            self._attach_error if self.destination == "side" else None)

    def _attach_error(self, error):
        message = str(error.get("message", "")).lower()
        if _writer_busy(error):
            reason = "parent_writer_busy"
        elif "paginated" in message and ("requires" in message or "only" in message):
            reason = "attachment_requires_paginated_history"
        elif (error.get("code") == -32602 and ("attachtosource" in message or "attached thread" in message)
              and any(term in message for term in ("unknown field", "unsupported", "not supported"))):
            reason = "attachment_unsupported"
        else:
            raise SwarmError("native_attachment_failed", "Codex did not confirm creation of an attachment")
        self.destination, self.fallback = "fork", reason
        self._fork()

    def _ready(self, value, resumed=None):
        thread = value["thread"]
        target = thread["id"]
        if not target or (resumed and target != resumed) or (self.destination != "main" and (
                target == self.parent or thread.get("forkedFromId") != self.parent)):
            raise SwarmError("native_session_mismatch", "Codex returned an unexpected target thread")
        if thread.get("cwd") != self.workspace or thread.get("projectId") != self.project:
            raise SwarmError("native_project_mismatch", "The target has a different workspace or project")
        if self.destination != "main":
            if "attachedToThreadId" not in thread:
                raise SwarmError("native_session_mismatch", "Codex did not expose the attachment relationship")
            attached = thread["attachedToThreadId"]
            if attached is None and self.destination == "side" and resumed is None:
                # Some servers ignore the experimental attach flag but already created an ordinary fork.
                self.destination, self.fallback = "fork", "attachment_unsupported"
            if (self.destination == "side" and attached != self.parent) or (self.destination == "fork" and attached is not None):
                raise SwarmError("native_session_mismatch", "The target has an unexpected attachment relationship")
        if ((self.sandbox is not None and value.get("sandbox") != self.sandbox) or value.get("cwd") != self.workspace or
                ("permissions" in self.options and (value.get("activePermissionProfile") or {}).get("id") != self.options["permissions"]) or
                any(value.get(key) != self.options[key] for key in ("model", "modelProvider", "approvalPolicy", "approvalsReviewer"))):
            raise _unverified()
        self.native.session(target)
        title = self.route["title"]
        if self.destination == "main":
            title = self.parent_title
        elif resumed:
            title = thread.get("name") or self.route.get("reuse_title") or title
        elif self.fallback:
            title += f"（来自 {self.parent_title}）"
        self.native.progress("startup", destination=self.destination, target_title=thread.get("name") or "",
                             fallback_reason=self.fallback, native_session_id=target)
        def send(_=None):
            self.native.progress("startup", target_title=title)
            self.native.continue_turn(self.native.task["prompt"])
        def verified():
            if resumed:
                send()
            else:
                def title_failed(_):
                    raise SwarmError("native_title_failed", "Could not set the target thread's title")
                self.native.request("thread/name/set", {"threadId": target, "name": title}, send, title_failed)

        if not self.settings.get("permission_profile"):
            if self.settings.get("file_system_sandbox_policy"):
                raise _unverified()
            verified()
            return
        # The fork/resume reply exposes only a legacy sandbox projection. Ask the
        # native writer to publish its effective settings before authorizing a turn.
        try:
            start = _rollout(thread).stat().st_size
        except (OSError, TypeError, KeyError):
            raise _unverified() from None

        def published(_):
            deadline = time.monotonic() + 1
            while True:
                try:
                    current = _metadata(thread, since=start)
                    break
                except SwarmError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.02)
            keys = ["permission_profile", "approval_policy", "approvals_reviewer", "cwd", "model"]
            keys += [key for key in ("runtime_workspace_roots", "active_permission_profile", "model_provider_id")
                     if key in self.settings]
            if any(current.get(k) != self.settings.get(k) for k in keys):
                raise _unverified()
            verified()

        self.native.request("thread/settings/update", {"threadId": target, "model": self.options["model"]}, published)
