"""The default project of each workspace and the Decisions that belong to it.

A workspace-level Decision (the daily check) has no action to carry a project,
so its project is a ledger fact: the workspace's default project. That is the
first project the built-in Graph binds to the workspace (lowest id), else a new
project named after the workspace directory. It is assigned once, at
initialize, at mount, or when a build that knows default projects first starts
on a ledger that already selected a workspace.
"""
import logging
from pathlib import Path
import re

from core.store import StoreError
from core.store.workspace_checks import selected_path

from . import graph_read

_UNUSABLE = (ValueError, TypeError, OSError, RuntimeError, UnicodeError)


def _configured(runtime):
    """The built-in Graph's configured projects by id and root; nothing when its configuration is unusable."""
    connection = runtime.graph_builtin
    if connection is None or runtime.host.connections.get('graph') is not connection:
        return {}
    try:
        return graph_read.configured(connection, Path(connection.manifest['run'][-1]))
    except _UNUSABLE:  # A configuration nobody can read binds no project.
        return {}


def default_project(runtime, path):
    """The project the workspace at `path` belongs to.

    The first configured Graph project under the workspace, by id. Without one,
    a project named after the workspace directory; when that id is already a
    configured project, the first free numbered variant keeps the inboxes apart.
    """
    projects = _configured(runtime)
    try:
        root = Path(path).resolve()
    except _UNUSABLE:
        root = None
    bound = [project for project, project_root in projects.items()
             if root is not None and project_root.is_relative_to(root)]
    if bound:
        return min(bound)
    stem = '-'.join(part for part in re.sub(r'[^a-z0-9]+', '-', Path(path).name.lower()).split('-') if part)
    stem = (stem[:64].rstrip('-')) or 'workspace'
    project, number = stem, 1
    while project in projects:
        number += 1
        project = f"{stem[:63 - len(str(number))].rstrip('-')}-{number}"
    return project


def ensure(runtime, path):
    """The workspace's stored default project, assigned now when it has none."""
    store = runtime.backend.store
    stored = store.m5.workspace_project(path)
    return stored if stored is not None else store.m5.ensure_workspace_project(path, default_project(runtime, path))


def backfill(runtime):
    """A workspace selected before default projects existed gets its project at startup."""
    path = selected_path(runtime.backend.store)
    if path is None:
        return
    try:
        ensure(runtime, path)
    except StoreError as exc:  # Startup does not depend on it; the next check of the workspace retries.
        logging.getLogger(__name__).warning('Workspace default project not assigned: %s', exc.code)
