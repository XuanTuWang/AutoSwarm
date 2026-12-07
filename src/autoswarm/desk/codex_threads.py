"""Find interactive Codex threads using the native account-scoped history list."""
import re
from pathlib import Path

from autoswarm import __version__
from autoswarm.models import _Lines, _rpc
from autoswarm.providers import invocation
from autoswarm.records import SwarmError, read_json


def _workspaces(workspace):
    if not workspace or not isinstance(workspace, (str, Path)):
        raise SwarmError("invalid_workspace", "Select a workspace directory")
    try:
        path = Path(workspace).expanduser().absolute()
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise SwarmError("invalid_workspace", "Could not resolve the selected workspace directory") from error
    return resolved, str(resolved) if path == resolved else [str(path), str(resolved)]


def _release(init):
    # Older app-servers silently ignore unknown fields. 0.168.0 is the first
    # stable release with currentAccountOnly; never send a list request to an older one.
    user_agent = init.get("userAgent") if isinstance(init, dict) else None
    if isinstance(user_agent, str):
        version = re.match(r"[^/\r\n]+/(\d+)\.(\d+)\.(\d+)([^\s]*)", user_agent)
        if version:
            release = tuple(map(int, version.group(1, 2, 3)))
            if release > (0, 168, 0) or (release == (0, 168, 0) and not version[4].startswith("-")):
                return release
    raise SwarmError("codex_threads_unsupported", "Account-scoped thread discovery requires Codex 0.168.0 or newer")


def _metadata(item, workspace, title_term, thread_id):
    """Copy only the fields shown in the picker. An untitled thread has no preview fallback."""
    if not isinstance(item, dict) or not isinstance(item.get("cwd"), str):
        return None
    if item.get("parentThreadId") or (isinstance(item.get("source"), dict) and "subAgent" in item["source"]):
        return None
    path = Path(item["cwd"])
    try:
        if not path.is_absolute() or (path != workspace and path.resolve() != workspace):
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    native_id, name = item.get("id"), item.get("name") or ""
    if not isinstance(native_id, str) or not native_id or (thread_id and native_id != thread_id):
        return None
    if not isinstance(name, str) or title_term not in name.casefold():
        return None
    timestamp = item.get("updatedAt")
    return {"id": native_id, "title": name, "workspace": str(workspace),
            "updated_at": timestamp if type(timestamp) is int else None}


def _created_threads(records, workspace, project_id):
    """An exec thread is eligible only when its native ID belongs to a verified local creation."""
    from autoswarm import project_actions
    created = set()
    for path in (records.home / "project-actions").glob("*/*.json"):
        try:
            row = read_json(path)
            if (not isinstance(row, dict) or row.get("action") != "create_thread" or row.get("provider") != "codex"
                    or row.get("workspace") != str(workspace) or row.get("sender") != path.parent.name
                    or (project_id and row.get("project_id") not in (None, project_id))
                    or path != project_actions._receipt(records, row["sender"], row["request_id"])
                    or row.get("workspace_identity") != list(project_actions._directory_id(workspace))):
                continue
            # The creation view checks controller, provider and workspace against the call.
            thread = project_actions._thread_view(records, row).get("thread_id")
            if isinstance(thread, str):
                created.add(thread)
        except (OSError, SwarmError, ValueError, TypeError, KeyError):
            continue
    return created


def _page(records, selected, title, cursor, thread_id=None, project_id=None):
    workspace, cwd_filter = _workspaces(selected)
    command = invocation({"provider": "codex"}, records.config())
    # An empty provider list also includes this account's threads from a previous model provider.
    params = {"currentAccountOnly": True, "archived": False, "cwd": cwd_filter, "modelProviders": [],
              "sortKey": "updated_at", "limit": 50, "sourceKinds": ["cli", "vscode", "appServer", "exec"]}
    # Native searchTerm can discard case variants before our literal casefold match.
    try:
        with _Lines(command) as lines:
            client = {"clientInfo": {"name": "autoswarm", "version": __version__}}
            if project_id:
                client["capabilities"] = {"experimentalApi": True}
                params["projectId"] = project_id
            init = _rpc(lines, 1, "initialize", client)
            lines.send({"method": "initialized", "params": {}})
            release = _release(init)
            if thread_id and release >= (0, 171, 0):
                params["includedThreadIds"] = [thread_id]
            seen = set()
            request_id = 2
            title_term = title.casefold()
            created = None
            while True:
                if cursor is not None:
                    seen.add(cursor)
                    params["cursor"] = cursor
                result = _rpc(lines, request_id, "thread/list", params)
                if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                    raise SwarmError("invalid_thread_list", "Codex returned an invalid thread list")
                cursor = result.get("nextCursor")
                if cursor is not None and (not isinstance(cursor, str) or not cursor or cursor in seen):
                    raise SwarmError("invalid_thread_list", "Codex returned an invalid pagination cursor")
                rows = []
                for item in result["data"]:
                    row = _metadata(item, workspace, title_term, thread_id)
                    if not row or (project_id and item.get("projectId") != project_id):
                        continue
                    if item.get("source") == "exec":
                        if created is None:
                            created = _created_threads(records, workspace, project_id)
                        if row["id"] not in created:
                            continue
                    rows.append(row)
                if rows or cursor is None:
                    return {"threads": rows, "next_cursor": cursor}
                request_id += 1
    except (SwarmError, OSError) as error:
        if isinstance(error, SwarmError) and error.code not in {"catalog_unavailable", "native_auth_required"}:
            raise
        # Provider stderr and arbitrary protocol errors can contain conversation text.
        raise SwarmError("codex_threads_unavailable", "Could not list the Codex threads visible to this account") from error


def find(records, workspace, title="", cursor=None):
    """Return a metadata-only page; pass its opaque cursor to get the next one."""
    if not isinstance(title, str) or (cursor is not None and (not isinstance(cursor, str) or not cursor)):
        raise SwarmError("invalid_input", "Provide a title string and a valid pagination cursor")
    return _page(records, workspace, title, cursor)


def require_thread(records, workspace, thread_id, *, project_id=None):
    """Verify an exact ID through the same visible list before using it."""
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise SwarmError("invalid_input", "Provide the exact Codex thread ID")
    page = _page(records, workspace, "", None, thread_id, project_id=project_id)
    if page["threads"]:
        return page["threads"][0]
    raise SwarmError("codex_thread_not_found", "This Codex thread is not visible in the selected workspace")


def find_for_caller(records, workspace, title, cursor=None, *, project_id=None):
    """Show a managed caller only native threads it can already address."""
    from autoswarm import handoff, managed_handoff
    source, _ = handoff._source(records, workspace, create=False)
    if project_id:
        from autoswarm import codex_projects
        codex_projects.require_project(records, workspace, project_id)
        page = _page(records, workspace, title, cursor, project_id=project_id)
    else:
        page = find(records, workspace, title, cursor)
    if source.get("call_id"):
        _, visible = managed_handoff._bindings(records, workspace, "codex", source)
        page = {**page, "threads": [row for row in page["threads"] if row["id"] in visible]}
    return page
