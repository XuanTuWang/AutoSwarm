"""Native macOS approval and redacted diagnostics for the daily stdio server."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import unicodedata
import uuid

from autoswarm import claude_handoff, platform, project_consent
from autoswarm.records import SwarmError


DIALOG = Path(__file__).with_name("daily_dialog.js")
TIMEOUT = 120
_current = ContextVar("daily_consent_request", default=None)
_public_errors = {
    "dialog_busy": "Another AutoSwarm confirmation is open. Finish it and retry this request.",
    "dialog_expired": f"AutoSwarm confirmation expired after {TIMEOUT} seconds.",
    "modal_interrupted": "The AutoSwarm confirmation was interrupted before a button decision was received.",
    "unexpected_modal_code": "The AutoSwarm confirmation returned an unrecognized response.",
    "invalid_dialog_output": "AutoSwarm confirmation is unavailable (invalid dialog response).",
    "dialog_process_error": "AutoSwarm confirmation is unavailable (dialog process failed).",
    "dialog_launch_error": "AutoSwarm confirmation is unavailable (dialog could not be opened).",
    "dialog_lock_error": "AutoSwarm confirmation is unavailable (could not reserve the dialog).",
}


_agent_names = {"claude-code": "Claude", "codex": "Codex", "dsh": "DSH"}
_client_name = ""


def _agent(key):
    return {"key": key, "name": _agent_names.get(key, key)} if key else None


def note_client(info):
    global _client_name
    name = info.get("name") if isinstance(info, dict) else None
    _client_name = name[:100] if isinstance(name, str) else ""


@lru_cache(maxsize=1)
def _host_agent():
    bundles = {"/Claude.app/": "claude-code", "/ChatGPT.app/": "codex",
               "/Codex.app/": "codex", "/DSH Desktop.app/": "dsh"}
    executables = {"claude": "claude-code", "codex": "codex", "dsh": "dsh"}
    try:
        pid = os.getppid()
        for _ in range(15):
            if pid <= 1:
                break
            result = subprocess.run(["/bin/ps", "-o", "ppid=,comm=", "-p", str(pid)],
                                    capture_output=True, text=True, errors="replace", timeout=1)
            if result.returncode:
                break
            parent, command = result.stdout.strip().split(None, 1)
            pid = int(parent)
            for bundle, key in bundles.items():
                if bundle in command:
                    return key
            key = executables.get(Path(command).name)
            if key:
                return key
    except Exception:
        # Host detection is optional. Keep the handshake fallback if ps is unavailable.
        return None
    return None


def requester_host():
    """Identify the host from the local launcher or process chain for scoped receipts."""
    try:
        parent = json.loads(os.environ.get("AUTOSWARM_PARENT") or "{}")
    except (ValueError, RecursionError):
        parent = None
    host = parent.get("host") if isinstance(parent, dict) else None
    if isinstance(host, str) and host in _agent_names:
        return host
    return _host_agent()


def requester():
    host = requester_host()
    if host:
        return _agent(host)
    name = _client_name.lower()
    for alias, key in (("claude", "claude-code"), ("codex", "codex"), ("chatgpt", "codex"),
                       ("dsh", "dsh"), ("deepseek", "dsh")):
        if alias in name:
            return _agent(key)
    return None


class DialogError(claude_handoff.ToolError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(_public_errors[reason])


class RequestTrace:
    def __init__(self, home, tool, provider, key):
        self.home = home
        self.started = time.monotonic()
        self.fields = {"trace": uuid.uuid4().hex, "pid": os.getpid(), "tool": tool, "provider": provider}
        if key:
            self.fields["request_hash"] = hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()

    def record(self, event, **fields):
        row = {**self.fields, "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
               "event": event, "elapsed_ms": round((time.monotonic() - self.started) * 1000), **fields}
        line = (json.dumps(row, separators=(",", ":")) + "\n").encode("ascii")
        try:
            self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.home / "consent-diagnostics.jsonl", flags, 0o600)
            try:
                os.write(fd, line)  # One append per event, shared by all connector processes.
            finally:
                os.close(fd)
        except OSError:
            # Avoid leaking paths or turning an already dispatched action into a retry.
            print("AutoSwarm consent diagnostics could not be written.", file=sys.stderr)


@contextmanager
def request(home, tool, provider, key):
    trace = RequestTrace(home, tool, provider, key)
    token = _current.set(trace)
    try:
        trace.record("request_started")
        try:
            yield
        except Exception as error:
            reason = "operation_error"
            if isinstance(error, DialogError):
                reason = error.reason
            elif isinstance(error, SwarmError):
                # Only log codes with a known, fixed MCP mapping, plus local rechecks.
                if (claude_handoff._safe_error(error.code) != claude_handoff._safe_error("")
                        or error.code in {"handoff_sender_invalid", "project_request_mismatch"}):
                    reason = error.code
            elif isinstance(error, claude_handoff.ToolError):
                reason = "tool_validation_failed"
            trace.record("request_finished", decision="failed", reason=reason)
            raise
        else:
            trace.record("request_finished", decision="completed")
    finally:
        _current.reset(token)


_actions = {
    "Find conversations in this project?": ("find", "查找会话"),
    "List conversation projects?": ("list", "列出项目"),
    "Create this project?": ("create_project", "新建项目"),
    "Create this local project folder?": ("create_project", "新建项目"),
    "Create a conversation in this project?": ("create", "新建对话并发送"),
    "Continue this conversation?": ("continue", "续接对话并发送"),
    "Use this conversation to start a project topic?": ("topic", "开启话题"),
    "Link this existing conversation to the topic?": ("topic", "关联到话题"),
    "Create a conversation for this topic and send its first message?": ("topic", "新建话题对话并发送"),
    "Send this message to the conversation linked to this topic?": ("topic", "发到话题对话"),
    "List authorized projects?": ("authorized", "列出项目"),
    "Review or complete this earlier AutoSwarm request?": ("review", "处理先前请求"),
    "Read this AutoSwarm receipt?": ("receipt", "查看回执"),
    "Withdraw this waiting handoff?": ("withdraw", "撤回待发送的交接"),
    "Allow this native permission request once?": ("permission", "本次允许原生权限请求"),
}
_labels = {
    "Project": "project", "List direct child directories of": "root", "Parent directory": "parent",
    "Provider": "provider", "Codex project ID": "project_id", "Topic": "topic", "Title": "title",
    "Topic ID": "topic_id", "Conversation ID": "thread_id", "Conversation title": "conversation_title",
    "From provider": "from_provider", "From conversation": "from_thread",
    "Destination": "destination", "Current writer": "writer", "Receipt ID": "receipt_id",
}
_daily_keys = {"project", "root", "parent", "provider", "project_id", "title", "name",
               "request_id", "thread_id", "receipt_id", "prompt", "cursor"}
_fact_order = {
    "find": ("title", "project_id"), "create_project": ("parent",), "create": ("project_id",),
    "continue": ("thread_id", "project_id"), "topic": ("topic_id", "thread_id", "from_thread"),
    "review": ("request_id", "thread_id", "project_id"), "receipt": ("receipt_id", "request_id"),
}


def _visible(text, multiline=False):
    result = []
    for char in text:
        if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} and not (multiline and char in "\n\t"):
            char = f"⟨U+{ord(char):04X}⟩"
        result.append(char)
    return "".join(result)


def _path(value):
    home = str(Path.home())
    if value == home or value.startswith(home + "/"):
        return "~" + value[len(home):]
    return value


def _place_name(path):
    return Path(path).name or _path(path)


def _fact(key, value):
    if key == "destination":
        names = {"Main conversation": "主对话", "New independent fork": "新的独立对话",
                 "Attached conversation; independent fork if attachment is unavailable": "附属对话（无法附属时新建独立对话）"}
        return "写入：" + names.get(value, value)
    if key == "writer":
        names = {"ChatGPT App": "ChatGPT App", "AutoSwarm": "AutoSwarm", "Another process": "其他进程",
                 "Unknown": "未知", "No writer": "空闲"}
        return "当前占用：" + names.get(value, value)
    if key in {"project", "parent", "root"}:
        value = _path(value)
        if key == "root" and not value.endswith("/"):
            value += "/"
    elif key in {"name", "title", "topic", "conversation_title"}:
        value = f"「{value}」"
    return value


def _daily_object(pairs):
    fields = dict(pairs)
    if (len(fields) != len(pairs) or fields.keys() - _daily_keys
            or any(not isinstance(value, str) for value in fields.values())):
        raise ValueError("Unrecognized daily consent fields")
    return fields


def _read_fields(kind, details):
    if kind in {"authorized", "review", "receipt", "permission"}:
        fields = json.loads(details, object_pairs_hook=_daily_object)
        if not isinstance(fields, dict):
            raise ValueError("Expected a daily consent object")
        prompt = fields.pop("prompt", None)
        return list(fields.items()), prompt

    body, separator, prompt = details.partition("\n\nMessage to send:\n")
    pairs, seen = [], set()
    for line in body.split("\n"):
        label, delimiter, encoded = line.partition(": ")
        key = _labels[label]
        if not delimiter or not encoded.startswith('"') or not encoded.endswith('"'):
            raise ValueError("Expected a quoted consent field")
        value = json.loads(encoded)
        if key in seen and key != "root" and not (kind == "list" and key == "project"):
            raise ValueError("Ambiguous repeated consent field")
        seen.add(key)
        pairs.append((key, value))
    return pairs, prompt if separator else None


def _describe(heading, details):
    kind, verb = _actions[heading]
    pairs, message = _read_fields(kind, details)
    fields = dict(pairs)
    target = _agent(fields.pop("provider", None))
    if target:
        target["name"] = _visible(target["name"])

    facts = []
    if kind == "list":
        places = [(key, value) for key, value in pairs if key in {"project", "root"}]
        fields.pop("project", None)
        fields.pop("root", None)
        headline = _place_name(places[0][1]) if len(places) == 1 else f"{len(places)} 个项目"
        locations = [_fact(key, value) for key, value in places]
        facts.extend(locations[:3])
        if len(locations) > 3:
            # The native facts tooltip shows this entire row, even when the panel truncates it.
            facts.append("　".join([f"另 {len(locations) - 3} 个", *locations[3:]]))
        if "title" in fields:
            facts.append(_fact("title", fields.pop("title")))
    elif kind == "authorized":
        root = fields.pop("root", "")
        headline = _place_name(root) if root else "已授权的项目"
        if root:
            facts.append(_fact("root", root))
        if "name" in fields:
            facts.append(_fact("name", fields.pop("name")))
    else:
        path = fields.pop("project", "")
        if kind == "review" and not path:
            path = fields.pop("parent", "")
        if path:
            facts.append(_path(path))
        headline = _place_name(path)
        if kind in {"create", "continue", "review", "permission"}:
            title = fields.pop("title", "")
            if kind == "review" and not title:
                title = fields.pop("name", "")
            headline = title or headline
        elif kind == "topic":
            headline = fields.pop("topic", "")

    if kind == "continue" and "destination" in fields:
        route = [_fact("destination", fields.pop("destination"))]
        if "writer" in fields:
            route.append(_fact("writer", fields.pop("writer")))
        facts.insert(0, "　".join(route))
    ids = [_fact(key, fields.pop(key)) for key in _fact_order.get(kind, ()) if key in fields]
    # Every recognized field not used above still belongs to the approval, in source order.
    ids.extend(_fact(key, value) for key, value in pairs if key in fields)
    if ids:
        facts.append("　".join(ids))
    return {"verb": _visible(verb), "headline": _visible(headline), "facts": [_visible(row) for row in facts],
            "message": _visible(message, multiline=True) if message is not None else None, "to": target}


def describe(heading, details):
    try:
        return _describe(heading, details)
    except Exception:
        # Unknown formats and translation errors must leave the entire approval readable.
        return {"verb": "", "headline": _visible(heading), "facts": [],
                "message": _visible(details, multiline=True), "to": None}


def run_dialog(heading, details):
    data = {"version": 2, "heading": heading, "details": details, "timeout": TIMEOUT,
            "from": requester(), **describe(heading, details)}
    data["deadline"] = time.time() + TIMEOUT
    payload = json.dumps(data).encode("utf-8")
    return subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", str(DIALOG)],
                          input=payload, capture_output=True, timeout=TIMEOUT)


def _modal_checkpoint(stderr):
    # Private AppKit diagnostics may share stderr. Only the helper's two tags are eligible.
    lines = (stderr or b"").splitlines()
    for line in lines:
        match = re.fullmatch(rb"AUTOSWARM_AFTER_MODAL (-?[0-9]{1,6})", line)
        if match:
            return "after_modal", int(match[1])
    if b"AUTOSWARM_BEFORE_MODAL" in lines:
        return "before_modal", None
    return "no_checkpoint", None


def _mac_decision(heading, details):
    trace = _current.get()
    if trace is None:
        raise SwarmError("consent_unavailable", "Missing daily request context.")
    started = time.monotonic()
    raw = exit_code = None
    decision = "unavailable"
    reason = "dialog_error"
    stage = "not_started"
    try:
        try:
            lease = platform.session_lease(trace.home / "consent-dialog.lock")
        except SwarmError as error:
            if error.code != "session_busy":
                raise
            raise DialogError("dialog_busy") from None
        except OSError:
            raise DialogError("dialog_lock_error") from None

        with lease:
            trace.record("dialog_opening")
            stage = "no_checkpoint"
            try:
                result = run_dialog(heading, details)
            except subprocess.TimeoutExpired as error:
                stage, raw = _modal_checkpoint(error.stderr)
                raise DialogError("dialog_expired") from None
            except (OSError, UnicodeError):
                raise DialogError("dialog_launch_error") from None
            exit_code = result.returncode
            stage, raw = _modal_checkpoint(result.stderr)
            # Never log untrusted stdout/stderr. The helper emits only a decimal modal code.
            valid_stdout = re.fullmatch(rb"-?[0-9]{1,6}\n", result.stdout)
            if valid_stdout:
                stdout_code = int(result.stdout)
                if raw is not None and raw != stdout_code:
                    raise DialogError("invalid_dialog_output")
                raw = stdout_code
            if exit_code != 0:
                raise DialogError("dialog_process_error")
            if not valid_stdout:
                raise DialogError("invalid_dialog_output")
            if result.stdout == b"1001\n":
                decision, reason = "allowed", "allow_button"
            elif result.stdout == b"1000\n":
                decision, reason = "denied", "cancel_button"
            elif raw in {-1000, -1001, 0}:
                raise DialogError("modal_interrupted")
            else:
                raise DialogError("unexpected_modal_code")
    except DialogError as error:
        reason = error.reason
        raise
    finally:
        trace.record("dialog_result", raw_return=raw, exit_code=exit_code, decision=decision, reason=reason, stage=stage,
                     dialog_ms=round((time.monotonic() - started) * 1000))
    return decision


def install():
    # The pinned server resolves this single boundary for both fresh and repeated requests.
    if sys.platform == "darwin":
        project_consent._decision = _mac_decision
