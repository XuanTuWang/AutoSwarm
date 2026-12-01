"""Address project conversations and inspect handoff receipts from a host Skill."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from . import project_actions, project_catalog, project_consent
from .providers import BINARIES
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
    projects = operations.add_parser("projects", help="Find direct project folders in one selected parent")
    projects.add_argument("--root", required=True, help="Absolute parent directory to browse")
    projects.add_argument("--name", default="", help="Literal substring of the project folder name")
    projects.add_argument("--provider", choices=tuple(BINARIES), help="List native Codex projects or local workspace folders for other providers")
    create = operations.add_parser("new-project", help="Create one local project directory after user approval")
    create.add_argument("--parent", required=True, help="Existing absolute parent directory")
    create.add_argument("--name", required=True, help="New directory name")
    create.add_argument("--request-id", required=True)
    create.add_argument("--provider", choices=tuple(BINARIES), help="Create a workspace folder. Codex also registers it as a native project")
    fresh = operations.add_parser("new-thread", help="Start a conversation with a first message after user approval")
    fresh.add_argument("--request-id", required=True)
    fresh.add_argument("--input", required=True, help="UTF-8 prompt file, or '-' for stdin")
    fresh.add_argument("--title", help="Optional AutoSwarm conversation label")
    fresh.set_defaults(prompt=None)
    progress = operations.add_parser("new-thread-status", help="Read the original conversation creation receipt")
    progress.add_argument("--request-id", required=True)
    for item in (find, send, fresh):
        item.add_argument("--project-id", help="Exact native Codex project ID from the project listing")
    for item in (find, send, status, fresh, progress):
        item.add_argument("--provider", required=True, choices=tuple(BINARIES))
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


def _confirm_target(action, workspace, **details):
    path = Path(workspace)
    identity = path.stat()
    project_consent.confirm(action, project=workspace, **details)
    if not path.is_dir() or path.resolve() != path or not os.path.samestat(identity, path.stat()):
        raise SwarmError("project_changed", "The selected project changed during approval")


def dispatch(args, records):
    if args.controller:
        raise SwarmError("handoff_sender_invalid", "Use the current host's identity for handoff commands")
    if args.handoff_command == "projects":
        root = Path(args.root).expanduser()
        if not root.is_absolute():
            raise SwarmError("invalid_input", "Supply an absolute project root")
        matches = project_catalog.browse(records, [], [root], args.name, provider=args.provider)
        if args.provider == "codex":
            from . import codex_projects
            return {"projects": codex_projects.list_projects(records, matches, args.name)}
        result = {"projects": project_catalog.rows(matches)}
        if args.provider:
            result["project_type"] = "directory"
        return result
    if args.handoff_command == "new-project":
        return project_actions.create_project(records, args.parent, args.name, request_id=args.request_id, provider=args.provider)
    workspace = _workspace(records, args.cwd)
    project_id = getattr(args, "project_id", None)
    if project_id and args.provider != "codex":
        raise SwarmError("invalid_provider", "Only Codex supports a native project ID")
    selection = {"project_id": project_id} if project_id else {}
    if args.handoff_command == "new-thread-status":
        return project_actions.thread_status(records, workspace, args.provider, args.request_id)
    if args.handoff_command == "new-thread":
        from .cli import prompt_from
        return project_actions.create_thread(records, workspace, args.provider, prompt_from(args),
                                             request_id=args.request_id, title=args.title, **selection)
    if args.handoff_command == "find":
        if args.title is not None and not args.title.strip():
            raise SwarmError("invalid_input", "Enter some text from the conversation title")
        title = args.title or ""
        _confirm_target("find", workspace, provider=args.provider, title=args.title, **selection)
        if args.provider == "codex":
            from .desk import codex_threads
            page = codex_threads.find_for_caller(records, workspace, title, args.cursor, **selection)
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
        prompt = prompt_from(args)
        _confirm_target("continue_thread", workspace, provider=args.provider, thread_id=args.thread, prompt=prompt, **selection)
        return backend.send(records, workspace, args.thread, prompt, request_id=args.request_id, user_approved=True, **provider, **selection)
    while True:
        receipt = backend.status(records, args.receipt, workspace=workspace, **provider)
        if not args.wait or receipt["delivery"]["state"] not in {"queued", "pending"}:
            return receipt
        time.sleep(.5)
