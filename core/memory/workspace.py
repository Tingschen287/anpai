"""Resolve shared memory in the selected workspace, falling back to the session default."""
from pathlib import Path

from core.backend.briefs import workspace as session_workspace
from core.store.workspace_checks import selected_path


def root(backend):
    selected = selected_path(backend.store)
    return Path(selected).resolve() if selected is not None else session_workspace(backend)
