"""Address project conversations and inspect handoff receipts from a host Skill."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .records import SwarmError


def register(commands):
    command = commands.add_parser("handoff", help="Continue a selected project conversation and inspect its receipt")
    operations = command.add_subparsers(dest="handoff_command", required=True)
    find = operations.add_parser("find", help="Search thread titles within one exact project directory")
    query = find.add_mutually_exclusive_group(required=True)
    query.add_argument("--title", help="Literal title substring")
    query.add_argument("--list", action="store_true", help="List eligible project conversations, including untitled ones")
    find.add_argument("--cursor", help="next_cursor from the same search")
    send = operations.add_parser("send", help="Hand work to the explicitly selected native conversation")
    send.add_argument("--thread", required=True, help="Exact thread ID returned by the project search")
    send.add_argument("--request-id", required=True, help="Unique handoff ID; reuse only when retrying the same request")
    send.add_argument("--input", required=True, help="UTF-8 prompt file, or '-' for stdin")
    send.set_defaults(prompt=None)
    status = operations.add_parser("status", help="Check the retained handoff receipt")
    status.add_argument("--receipt", required=True)
    status.add_argument("--wait", action="store_true", help="Wait for the pending handoff's outcome")
    for item in (find, send, status):
        item.add_argument("--provider", required=True, choices=("codex", "claude-code", "dsh"))
        item.add_argument("--cwd", help="Exact project directory; defaults to the caller's project")


def _workspace(records, selection):
    owned = None
    if call_id := os.environ.get("AUTOSWARM_CALL_ID"):
        _, task = records.require(call_id)
        owned = task.get("workspace")
        if not owned:
            raise SwarmError("handoff_workspace_mismatch", "The calling agent has no recorded project directory")
    elif parent := os.environ.get("AUTOSWARM_PARENT"):
        binding = json.loads(parent)
        if not isinstance(binding, dict):
            raise SwarmError("handoff_sender_invalid", "Invalid calling host binding")
        owned = binding.get("workspace")
    if owned is not None and (not isinstance(owned, str) or not Path(owned).is_absolute()):
        raise SwarmError("handoff_workspace_mismatch", "Cannot verify the caller's project directory")
    project = Path(selection or owned or os.getcwd()).expanduser().resolve()
    if owned and project != Path(owned).resolve():
        raise SwarmError("handoff_workspace_mismatch", "The requested project differs from the calling agent's project")
    if not project.is_dir():
        raise SwarmError("workspace_not_found", "The requested project directory does not exist")
    return str(project)


def dispatch(args, records):
    if args.controller:
        raise SwarmError("handoff_sender_invalid", "Use the current host's identity for handoff commands")
    workspace = _workspace(records, args.cwd)
    if args.handoff_command == "find":
        if args.title is not None and not args.title.strip():
            raise SwarmError("invalid_input", "Enter some text from the conversation title")
        title = args.title or ""
        if args.provider == "codex":
            from .desk import codex_threads
            page = codex_threads.find_for_caller(records, workspace, title, args.cursor)
        else:
            from . import managed_handoff
            page = managed_handoff.find(records, workspace, title, cursor=args.cursor, provider=args.provider)
        return {"provider": args.provider, "workspace": workspace, **page}
    if args.provider == "codex":
        from . import handoff as backend
        provider = {}
    else:
        from . import managed_handoff as backend
        provider = {"provider": args.provider}
    if args.handoff_command == "send":
        from .cli import prompt_from
        return backend.send(records, workspace, args.thread, prompt_from(args), request_id=args.request_id, **provider)
    while True:
        receipt = backend.status(records, args.receipt, workspace=workspace, **provider)
        if not args.wait or receipt["delivery"]["state"] not in {"queued", "pending"}:
            return receipt
        time.sleep(.5)
