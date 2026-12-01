#!/usr/bin/env python3
"""Run every controller test; reject missing fixtures, skips and empty suites."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from runpy import run_path
from typing import TextIO

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "project-control" / "tests"
alternate_root = run_path(str(ROOT / "core/testing/safe_temp.py"))["alternate_root"]


def fixture_error(value: str | None) -> str | None:
    """Require an explicit isolated copy; never fall back to the live project."""
    if not value or not Path(value).is_absolute():
        return "PROJECTCTL_REAL_PROJECT must name an absolute isolated project copy"
    try:
        project = Path(value).resolve(strict=True)
        selected = alternate_root()
        temporary_roots = (selected,) if selected is not None else (Path("/tmp").resolve(), Path("/private/tmp").resolve())
        if not project.is_dir() or not any(root in project.parents for root in temporary_roots):
            return "PROJECTCTL_REAL_PROJECT must be inside /tmp or /private/tmp"
        if selected is not None and Path(value) != project:
            return "isolated project copy path must not contain symlinks"
        if not (project / "work-graph.yaml").is_file():
            return "isolated project copy has no work-graph.yaml"
        if any(path.is_symlink() for path in project.rglob("*")):
            return "isolated project copy must not contain symlinks"
    except (OSError, RuntimeError, ValueError):
        return "cannot inspect the isolated project copy"
    return None


def run_suite(suite: unittest.TestSuite, stream: TextIO) -> bool:
    expected = suite.countTestCases()
    if expected == 0:
        print("controller tests: no tests collected", file=stream)
        return False
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    if (result.testsRun != expected or result.skipped or result.expectedFailures
            or result.unexpectedSuccesses or not result.wasSuccessful()):
        print("controller tests: incomplete, skipped or failed", file=stream)
        return False
    return True


def main() -> int:
    args = sys.argv[1:]
    if not args:
        project = os.environ.get("PROJECTCTL_REAL_PROJECT")
    elif len(args) == 2 and args[0] == "--check-fixture":
        project = args[1]
    else:
        print("usage: controller_tests.py [--check-fixture <isolated project copy>]", file=sys.stderr)
        return 2
    error = fixture_error(project)
    if error:
        print("controller tests: " + error, file=sys.stderr)
        return 1
    if args:
        return 0
    try:
        suite = unittest.TestLoader().discover(str(TESTS))
    except (ImportError, OSError) as exc:
        print("controller tests: discovery failed: " + str(exc), file=sys.stderr)
        return 1
    return 0 if run_suite(suite, sys.stderr) else 1


if __name__ == "__main__":
    raise SystemExit(main())
