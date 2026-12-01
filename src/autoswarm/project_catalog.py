"""Browse direct project folders in explicitly selected roots after one user decision."""
import os
import stat
from contextlib import contextmanager

from . import project_actions, project_consent
from .records import SwarmError


@contextmanager
def _children(path, expected):
    def verify(actual):
        if not os.path.samestat(expected, actual) or path.resolve() != path:
            raise SwarmError("workspace_not_found", "The selected directory has changed")

    if os.scandir in os.supports_fd:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            verify(os.fstat(fd))
            with os.scandir(fd) as children:
                yield children
        finally:
            os.close(fd)
    else:
        verify(path.stat())
        with os.scandir(path) as children:
            yield children
    verify(path.stat())


def browse(records, projects, roots, name="", provider=None):
    directories = list(dict.fromkeys([*projects, *roots]))
    identities = {}
    senders = {}
    for path in directories:
        if not path.is_dir() or path.resolve() != path:
            raise SwarmError("workspace_not_found", "The selected directory is unavailable")
        _, source = project_actions.project_scope(records, str(path))
        if path in roots and (source.get("call_id") or (source.get("parent") or {}).get("workspace")):
            raise SwarmError("handoff_workspace_mismatch", "This session can list only its own project")
        identities[path] = path.stat()
        senders[path] = source["agent_id"]

    project_consent.confirm("list_projects", project=tuple(map(str, projects)), roots=tuple(map(str, roots)), title=name or None, provider=provider)
    found = {}
    for path in directories:
        if path.resolve() != path or not os.path.samestat(identities[path], path.stat()):
            raise SwarmError("workspace_not_found", "The selected directory has changed")
        _, source = project_actions.project_scope(records, str(path))
        if source["agent_id"] != senders[path] or (path in roots and (source.get("call_id") or (source.get("parent") or {}).get("workspace"))):
            raise SwarmError("handoff_workspace_mismatch", "The calling session changed during approval")
        if path in projects:
            found[path] = identities[path]
        if path in roots:
            with _children(path, identities[path]) as children:
                for child in sorted(children, key=lambda item: item.name.casefold()):
                    if child.name.startswith(".") or not child.is_dir(follow_symlinks=False):
                        continue
                    identity = child.stat(follow_symlinks=False)
                    if not getattr(identity, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        found[path / child.name] = identity
    if provider == "codex":
        return found  # Native display names can differ from their directory names.
    return {path: identity for path, identity in found.items() if name.casefold() in path.name.casefold()}


def rows(matches):
    return [{"name": path.name, "path": str(path)} for path in matches]
