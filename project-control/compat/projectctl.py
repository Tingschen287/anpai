#!/usr/bin/env python3
"""Legacy workspace entry point; the controller lives in the Anpai checkout."""

import os
from pathlib import Path
import sys


def main():
    configured = os.environ.get("ANPAI_HOME")
    if configured is not None:
        home = Path(configured)
        if not configured or not home.is_absolute():
            print("projectctl compatibility error: ANPAI_HOME must be an absolute checkout path", file=sys.stderr)
            return 127
    try:
        if configured is None:
            # Installed at <workspace>/01.assets/project-control/projectctl.py.
            # Resolve relative to this entry point, never to the caller's cwd.
            home = Path(__file__).resolve().parents[2] / "05.code/github/Tingschen287/terminal-deck"
        target = home / "project-control/projectctl.py"
        schema = home / "project-control/schemas/work-graph.schema.json"
        available = (target.is_file()
                     and target.resolve() != Path(__file__).resolve()
                     and schema.is_file())
        if available:
            for path in (target, schema):
                with path.open("rb") as file:
                    file.read(1)
    except (OSError, RuntimeError):
        available = False
    if not available:
        print("projectctl compatibility error: Anpai controller unavailable; set ANPAI_HOME to an Anpai checkout", file=sys.stderr)
        return 127
    try:
        os.execv(sys.executable, [sys.executable, str(target), *sys.argv[1:]])
    except OSError:
        print("projectctl compatibility error: could not execute Anpai controller", file=sys.stderr)
        return 127


if __name__ == "__main__":
    raise SystemExit(main())
