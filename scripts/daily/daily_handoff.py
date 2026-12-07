"""Desktop MCP adapter for the pinned AutoSwarm project-conversation server."""
import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import sys

import daily_consent
from autoswarm import claude_handoff as upstream
from autoswarm import approvals, codex_projects, platform, project_actions, project_catalog, project_consent
from autoswarm.records import Records, SwarmError, read_json, write_json


PROVIDERS = ("codex", "claude-code", "dsh")
TOOLS = {name: copy.deepcopy(upstream.TOOLS[name]) for name in (
    "list_projects", "create_project", "find_threads", "create_thread",
    "continue_thread", "new_thread_status", "handoff_status",
)}
# Keep the adapter usable during a package update or rollback.
if "withdraw_handoff" in upstream.TOOLS:
    TOOLS["withdraw_handoff"] = copy.deepcopy(upstream.TOOLS["withdraw_handoff"])
for name, tool in TOOLS.items():
    tool["inputSchema"]["properties"]["provider"] = {
        "type": "string", "enum": ["codex"] if name == "withdraw_handoff" else list(PROVIDERS),
        "description": "Target desktop agent.",
    }
TOOLS["list_projects"]["description"] = (
    "Ask permission to list configured projects and folders created through this connector."
)
TOOLS["list_projects"]["inputSchema"]["properties"]["root"]["description"] = (
    "Optional configured creation root. Only projects created through this connector are listed."
)
# An explicit project and provider keep the status approval unambiguous after reconnecting.
TOOLS["handoff_status"]["inputSchema"]["required"] = ["receipt_id", "project", "provider"]


def identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


def confirm_read(heading, fields):
    details = json.dumps(fields, indent=2, ensure_ascii=False)
    try:
        decision = project_consent._decision(heading, details)
    except subprocess.TimeoutExpired:
        raise daily_consent.DialogError("dialog_expired") from None
    except (OSError, UnicodeError):
        raise SwarmError("consent_unavailable", "Could not show confirmation.") from None
    if decision != "allowed":
        code = "consent_denied" if decision == "denied" else "consent_unavailable"
        raise SwarmError(code, "This operation needs confirmation.")


def _desktop_permission(item):
    request = item.get("native_request")
    if not isinstance(request, dict) or not item.get("call_id") or not item.get("request_id"):
        return False
    if item.get("kind") == "approval_required":
        return "once" in (item.get("scopes") or [])
    if (item.get("kind") != "interaction_required" or item.get("response_format") != "elicitation"
            or request.get("method") != "mcpServer/elicitation/request" or request.get("mode") != "form"
            or not isinstance(request.get("message"), str) or not request["message"].strip()
            or request.keys() - {"method", "mode", "message", "requestedSchema", "serverName", "threadId",
                                 "turnId", "environmentId", "_meta"}):
        return False
    # Accept only a plain object form with no values to choose, enter, or infer.
    schema = request.get("requestedSchema")
    return (isinstance(schema, dict) and schema.get("type") == "object"
            and schema.get("properties", {}) == {} and schema.get("required", []) == []
            and isinstance(schema.get("additionalProperties", True), bool)
            and not schema.keys() - {"type", "properties", "required", "additionalProperties", "$schema", "title", "description"})


class DailyConnection(upstream.Connection):
    def handoff_source_host(self):
        return daily_consent.requester_host()

    def __init__(self, records, projects, roots=()):
        explicit, creation_roots = [list(dict.fromkeys(map(Path, paths))) for paths in (projects, roots)]
        for path in [*explicit, *creation_roots]:
            if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
                raise ValueError("Choose existing absolute directories without symlinks.")
        self.creation_roots = {path: identity(path) for path in creation_roots}
        self.registry = records.home / "daily-projects"
        registered = self._registered_projects()
        super().__init__(records, [*explicit, *registered], creation_roots)
        self.fixed = {p: self.identities[p] for p in self.projects if p in explicit}
        binding = json.loads(os.environ.get("AUTOSWARM_PARENT") or "{}")
        bound = os.environ.get("AUTOSWARM_CALL_ID") or binding.get("workspace")
        self.bound_projects = {p: self.identities[p] for p in self.projects} if bound else None
        if bound:
            self.roots = []
            if not any(p in self.fixed or p in registered for p in self.projects):
                raise ValueError("The caller's workspace is outside the authorized projects.")
        self._refresh()

    def _registered_projects(self):
        found = {}
        for file in self.registry.glob("*/*.json"):
            if file.is_symlink() or file.parent.is_symlink() or self.registry.is_symlink():
                continue
            row = read_json(file)
            if row.get("state") != "created":
                continue
            path = Path(row["workspace"])
            root = path.parent
            if root not in self.creation_roots or path.name.startswith("."):
                continue
            try:
                if (root.resolve(strict=True) != root or path.resolve(strict=True) != path
                        or not path.is_dir() or identity(root) != self.creation_roots[root]
                        or identity(root) != row["parent_identity"]):
                    continue
                info = path.stat()
                action = self.registry.parent / "project-actions" / file.parent.name / file.name
                if action.resolve() != action:
                    continue
                receipt = read_json(action, {})
                if (receipt.get("state") == "created" and isinstance(row.get("fingerprint"), str)
                        and receipt.get("fingerprint") == row["fingerprint"]
                        and [info.st_dev, info.st_ino] == row["identity"] == receipt.get("identity")):
                    found[path] = info
            except (FileNotFoundError, NotADirectoryError, RuntimeError):
                continue
        return found

    def _refresh(self):
        registered = self._registered_projects()
        if self.bound_projects is not None:
            registered = {path: info for path, info in registered.items()
                          if path in self.bound_projects and os.path.samestat(info, self.bound_projects[path])}
        current = {**registered, **self.fixed}
        changed = {path for path in self.projects if path not in current
                   or not os.path.samestat(self.identities[path], current[path])}
        if changed:
            self.searches = {key: value for key, value in self.searches.items() if Path(key[0]) not in changed}
        self.projects = list(dict.fromkeys([*self.fixed, *registered]))
        self.identities.update(current)

    def reply(self, message):
        response = super().reply(message)
        if response and "result" in response and message.get("method") == "initialize":
            daily_consent.note_client(message["params"].get("clientInfo"))
        if isinstance(message, dict) and message.get("method") == "tools/list" and response and "result" in response:
            response["result"]["tools"] = list(TOOLS.values())
        return response

    def _list_projects(self, args):
        projects = self.projects
        roots = self.roots
        if "root" in args:
            selected = self.root(args["root"])
            projects = [p for p in projects if p.parent == selected and p not in self.fixed]
            roots = [selected]
        for path in projects:
            self.project(str(path))
        provider, term = args.get("provider"), args.get("name", "")
        if projects:
            found = project_catalog.browse(self.records, projects, (), term, provider)
        else:
            confirm_read("List authorized projects?", args)
            found = {}
        for path in found:
            self.project(str(path))
        if provider == "codex" and found:
            rows = codex_projects.list_projects(self.records, found, term)
        else:
            rows = project_catalog.rows(found)
        for row in rows:
            self.project(row["path"])
        result = {"projects": rows, "roots": list(map(str, roots))}
        if provider and provider != "codex":
            result["project_type"] = "directory"
        return result

    def _create(self, name, args):
        is_project = name == "create_project"
        workspace = str(self.root(args["parent"])) if is_project else self.project(args["project"])
        _, source = project_actions.project_scope(self.records, workspace)
        request = project_actions._receipt(self.records, source["agent_id"], args["request_id"])
        # Upstream silently reuses creation receipts. Serialize retries across all desktop clients.
        with platform.bookkeeping_lease(request.with_suffix(".daily.lock")):
            if request.exists():
                confirm_read("Review or complete this earlier AutoSwarm request?", args)
                _, current_source = project_actions.project_scope(self.records, workspace)
                if current_source["agent_id"] != source["agent_id"]:
                    raise SwarmError("project_changed", "The calling conversation changed during approval.")
            if not is_project:
                return super().call(name, args)
            project_actions._check_name(args["name"])
            if args["name"].startswith("."):
                raise upstream.ToolError("Choose a visible project folder name.")
            root = self.root(args["parent"])
            if source.get("call_id") or (source.get("parent") or {}).get("workspace"):
                raise upstream.ToolError("The calling conversation cannot create another project.")
            file = self.registry / source["agent_id"] / request.name
            path = root / args["name"]
            ticket = read_json(file)
            if ticket is None:
                if request.exists():
                    raise upstream.ToolError("This creation request did not originate in this connector.")
                # A pending marker grants no access. It permits recovery if a client exits after mkdir.
                ticket = {"state": "pending", "workspace": str(path), "parent_identity": identity(root)}
                write_json(file, ticket)
            elif ticket["workspace"] != str(path) or ticket["parent_identity"] != identity(root):
                raise SwarmError("project_request_conflict", "The original project request differs.")
            result = project_actions.create_project(self.records, workspace, args["name"],
                                                    request_id=args["request_id"], provider=args.get("provider"))
            receipt = read_json(request)
            if (result.get("workspace") != str(path) or result.get("state") != "created"
                    or not receipt or receipt.get("state") != "created" or path.resolve(strict=True) != path
                    or not path.is_dir() or identity(path) != receipt.get("identity")
                    or identity(self.root(workspace)) != ticket["parent_identity"]):
                raise SwarmError("project_changed", "The newly created directory could not be verified.")
            write_json(file, {**ticket, "state": "created", "identity": receipt["identity"],
                              "fingerprint": receipt["fingerprint"]})
            return result

    def call(self, name, args):
        if name not in TOOLS:
            raise upstream.ToolError("This tool is outside the enabled desktop tools.")
        fields = args if isinstance(args, dict) else {}
        provider = fields.get("provider")
        key = fields.get("request_id")
        with daily_consent.request(self.records.home, name, provider if provider in PROVIDERS else None,
                                   key if isinstance(key, str) else None):
            return self._dispatch(name, args)

    def _native_permission(self, args, receipt):
        # A receipt read never approves the child. Offer one separate, one-use decision per poll.
        if receipt.get("delivery", {}).get("state") != "needs_approval" or receipt.get("destination") not in {"side", "fork"}:
            return receipt
        pending = next((p for p in receipt.get("approvals", []) if _desktop_permission(p)), None)
        if pending is None:
            return receipt
        fields = {"project": self.project(args["project"]), "provider": "codex", "receipt_id": args["receipt_id"],
                  "thread_id": receipt["thread_id"], "title": receipt.get("title") or "原生权限请求",
                  "request_id": pending["request_id"], "prompt": json.dumps(pending["native_request"], ensure_ascii=False, indent=2)}
        try:
            decision = project_consent._decision("Allow this native permission request once?",
                                                 json.dumps(fields, ensure_ascii=False, indent=2))
        except (daily_consent.DialogError, OSError, UnicodeError, subprocess.TimeoutExpired):
            return {**receipt, "approval_dialog": "unavailable"}
        if decision not in {"allowed", "denied"}:
            return {**receipt, "approval_dialog": "unavailable"}
        current = super().call("handoff_status", args)
        if current.get("thread_id") == receipt["thread_id"] and pending in current.get("approvals", []):
            try:
                if pending["kind"] == "interaction_required":
                    response = {"action": "accept", "content": {}} if decision == "allowed" else {"action": "decline"}
                    approvals.answer(self.records, pending["call_id"], pending["request_id"], response, actor="user")
                else:
                    approvals.decide(self.records, pending["call_id"], pending["request_id"],
                                     "allow" if decision == "allowed" else "deny", actor="user", scope="once")
            except SwarmError as error:
                if error.code not in {"approval_not_pending", "interaction_not_pending"}:
                    raise
            return super().call("handoff_status", args)
        return current

    def _dispatch(self, name, args):
        schema = TOOLS[name]["inputSchema"]
        if (not isinstance(args, dict) or set(args) - schema["properties"].keys()
                or not set(schema["required"]).issubset(args)
                or any(not isinstance(v, str) or not v.strip() for v in args.values())):
            raise upstream.ToolError("Supply the required nonempty string arguments.")
        if "provider" in args and args["provider"] not in PROVIDERS:
            raise upstream.ToolError("Choose codex, claude-code, or dsh.")
        self._refresh()
        if name == "list_projects":
            return self._list_projects(args)
        if name in {"create_project", "create_thread"}:
            return self._create(name, args)
        if name in {"handoff_status", "new_thread_status"}:
            project = self.project(args["project"])
            confirm_read("Read this AutoSwarm receipt?", {**args, "project": project})
            if name == "handoff_status" and args["provider"] == "codex":
                return self._native_permission(args, super().call(name, args))
        return super().call(name, args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", action="append", default=[])
    parser.add_argument("--project-root", action="append", default=[])
    args = parser.parse_args()
    daily_consent.install()
    try:
        connection = DailyConnection(Records(), args.project, args.project_root)
    except (OSError, ValueError, RuntimeError):
        parser.error("Choose project directories authorized for this caller.")
    try:
        upstream.serve(connection, sys.stdin.buffer, sys.stdout.buffer)
    except BrokenPipeError:
        pass


if __name__ == "__main__":
    main()
