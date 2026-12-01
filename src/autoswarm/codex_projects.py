"""Use Codex's native project registry and expose only roots approved by the user."""
from contextlib import contextmanager
from pathlib import Path

from . import __version__
from .models import _Lines, _rpc
from .providers import invocation
from .records import SwarmError


@contextmanager
def _server(records):
    command = invocation({"provider": "codex"}, records.config())
    try:
        with _Lines(command) as lines:
            _rpc(lines, 1, "initialize", {"clientInfo": {"name": "autoswarm", "version": __version__},
                                          "capabilities": {"experimentalApi": True}})
            lines.send({"method": "initialized", "params": {}})
            yield lines
    except (SwarmError, OSError) as error:
        if isinstance(error, SwarmError) and error.code not in {"catalog_unavailable", "native_auth_required"}:
            raise
        raise SwarmError("codex_projects_unavailable", "This Codex runtime could not access its native projects") from error


def _rows(project, allowed):
    if not isinstance(project, dict) or not isinstance(project.get("id"), str) or not isinstance(project.get("name"), str):
        return []
    result = []
    roots = project.get("roots")
    if not isinstance(roots, list):
        return []
    for root in roots:
        path = root.get("path") if isinstance(root, dict) else None
        if isinstance(path, str) and Path(path) in allowed:
            result.append({"name": project["name"], "path": path, "project_id": project["id"]})
    return result


def list_projects(records, allowed, name=""):
    matches, seen = [], set()
    with _server(records) as lines:
        params = {"limit": 100}
        while True:
            page = _rpc(lines, 2 + len(seen), "project/list", params)
            if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                raise SwarmError("codex_projects_unavailable", "Invalid project listing")
            for item in page["data"]:
                matches.extend(row for row in _rows(item, allowed) if name.casefold() in row["name"].casefold())
            cursor = page.get("nextCursor")
            if cursor is None:
                return matches
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise SwarmError("codex_projects_unavailable", "Invalid project list cursor")
            seen.add(cursor)
            params["cursor"] = cursor


def require_project(records, workspace, project_id):
    with _server(records) as lines:
        value = _rpc(lines, 2, "project/read", {"projectId": project_id})
    if not any(row["project_id"] == project_id for row in _rows((value.get("project") if isinstance(value, dict) else None), {Path(workspace)})):
        raise SwarmError("project_changed", "The selected Codex project no longer includes the approved directory")


def register(records, workspace, name, key):
    with _server(records) as lines:
        value = _rpc(lines, 2, "project/create", {"name": name, "roots": [{"path": str(workspace)}], "idempotencyKey": key})
    rows = _rows((value.get("project") if isinstance(value, dict) else None), {Path(workspace)})
    if len(rows) != 1 or rows[0]["name"] != name or not rows[0]["project_id"]:
        raise SwarmError("codex_projects_unavailable", "Codex could not confirm the approved project")
    return rows[0]["project_id"]
