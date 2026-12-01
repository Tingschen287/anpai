"""Per-CLI formats. `adapters/<cli>.py` exports ADAPTERS = {kind: adapter}; a CLI
supports nothing until its module lands, so an unknown cell is `unsupported`.

An adapter names the file it owns, relative to the CLI root, and renders the bytes
that file must hold from the source content and its current bytes (None when
absent). `render` must be pure and idempotent: rendering an already rendered file
returns it unchanged, which is what `check` relies on to report drift.
"""
from contextlib import contextmanager
import importlib
import pkgutil

from core.distribute.rules import render as render_rule


class RuleAdapter:
    """A managed block inside an instruction file; everything else stays the user's."""

    def __init__(self, path):
        self.path = path

    def relative_path(self, content):
        return self.path

    def render(self, existing, content):
        return render_rule(existing, content)


_table = None


def find(cli, kind):
    """The adapter for a cell, or None."""
    global _table
    if _table is None:
        _table = {}
        for info in pkgutil.iter_modules(__path__):
            if not info.name.startswith('_'):
                exported = vars(importlib.import_module(f'{__name__}.{info.name}')).get('ADAPTERS', {})
                _table.update({(info.name, kind): adapter for kind, adapter in exported.items()})
    return _table.get((cli, kind))


@contextmanager
def override(table):
    """Replace the registry for the duration; tests inject synthetic adapters here."""
    global _table
    saved, _table = _table, dict(table)
    try:
        yield
    finally:
        _table = saved
