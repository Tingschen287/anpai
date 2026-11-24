"""The compatibility entry point must preserve CLI streams and fail closed."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


CONTROLLER = Path(__file__).resolve().parents[1]
WRAPPER = CONTROLLER / "compat/projectctl.py"


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name)
        self.entry = self.workspace / "01.assets/project-control/projectctl.py"
        self.entry.parent.mkdir(parents=True)
        shutil.copy2(WRAPPER, self.entry)
        self.checkout = self.workspace / "05.code/github/Tingschen287/terminal-deck"
        implementation = self.checkout / "project-control"
        implementation.mkdir(parents=True)
        (implementation / "schemas").mkdir()
        (implementation / "schemas/work-graph.schema.json").write_text("{}\n")
        self.target = implementation / "projectctl.py"
        # A synthetic executable makes argv, cwd, environment, streams and exit
        # propagation observable without depending on controller internals.
        self.target.write_text(
            "import os,sys,json\n"
            "print(json.dumps({'argv':sys.argv[1:],'cwd':os.getcwd(),'value':os.environ.get('COMPAT_TEST_VALUE')}))\n"
            "print('controlled stderr',file=sys.stderr)\n"
            "raise SystemExit(23)\n"
        )
        self.env = dict(os.environ)
        self.env.pop("ANPAI_HOME", None)
        self.env["COMPAT_TEST_VALUE"] = "inherited"

    def run_entry(self, *args):
        return subprocess.run([sys.executable, str(self.entry), *args],
                              cwd=self.workspace, env=self.env, capture_output=True)

    def test_default_is_independent_of_cwd_and_preserves_process_contract(self):
        expected = subprocess.run([sys.executable, str(self.target), "--project", "space in path", "--format", "json"],
                                  cwd=self.workspace, env=self.env, capture_output=True)
        actual = self.run_entry("--project", "space in path", "--format", "json")
        self.assertEqual((actual.returncode, actual.stdout, actual.stderr),
                         (expected.returncode, expected.stdout, expected.stderr))

    def test_explicit_checkout_with_spaces(self):
        relocated = self.workspace / "another checkout"
        self.checkout.rename(relocated)
        self.env["ANPAI_HOME"] = str(relocated)
        actual = self.run_entry("read-node", "n001")
        self.assertEqual(actual.returncode, 23)
        self.assertIn(b'"read-node", "n001"', actual.stdout)

    def test_invalid_override_does_not_fall_back_to_default(self):
        self.env["ANPAI_HOME"] = str(self.workspace / "missing")
        actual = self.run_entry("--help")
        self.assertEqual(actual.returncode, 127)
        self.assertEqual(actual.stdout, b"")
        self.assertIn(b"Anpai controller unavailable", actual.stderr)

    def test_inaccessible_target_or_schema_fails_without_traceback(self):
        # Inject EACCES at each filesystem boundary, even when tests run as root.
        bootstrap = """
import pathlib, runpy, sys
entry, denied, operation = sys.argv[1:]
method = 'open' if operation == 'read' else operation
original = getattr(pathlib.Path, method)
class FailsRead:
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self, *args): raise PermissionError(13, 'permission denied', denied)
def checked(path, *args, **kwargs):
    if path == pathlib.Path(denied):
        if operation == 'read':
            return FailsRead()
        raise PermissionError(13, 'permission denied', str(path))
    return original(path, *args, **kwargs)
setattr(pathlib.Path, method, checked)
sys.argv = [entry]
runpy.run_path(entry, run_name='__main__')
"""
        schema = self.target.parent / "schemas/work-graph.schema.json"
        self.env["ANPAI_HOME"] = str(self.checkout)
        for path, operation in ((self.target, "stat"), (self.target, "resolve"), (schema, "stat"),
                                (self.target, "open"), (schema, "open"),
                                (self.target, "read"), (schema, "read")):
            with self.subTest(path=path, operation=operation):
                actual = subprocess.run([sys.executable, "-c", bootstrap, str(self.entry), str(path), operation],
                                        cwd=self.workspace, env=self.env, capture_output=True)
                self.assertEqual(actual.returncode, 127)
                self.assertEqual(actual.stdout, b"")
                self.assertIn(b"Anpai controller unavailable", actual.stderr)
                self.assertNotIn(b"Traceback", actual.stderr)

    def test_relative_and_empty_overrides_are_rejected(self):
        for value in ("relative/path", ""):
            with self.subTest(value=value):
                self.env["ANPAI_HOME"] = value
                actual = self.run_entry()
                self.assertEqual(actual.returncode, 127)
                self.assertIn(b"must be an absolute checkout path", actual.stderr)

    def test_missing_default_is_clear(self):
        self.target.unlink()
        actual = self.run_entry("validate")
        self.assertEqual(actual.returncode, 127)
        self.assertIn(b"Anpai controller unavailable", actual.stderr)

    def test_self_reference_is_rejected(self):
        self.target.unlink()
        self.target.symlink_to(self.entry)
        actual = self.run_entry()
        self.assertEqual(actual.returncode, 127)

    def test_a_second_forwarder_without_schemas_is_rejected(self):
        shutil.copy2(self.entry, self.target)
        (self.target.parent / "schemas/work-graph.schema.json").unlink()
        actual = self.run_entry()
        self.assertEqual(actual.returncode, 127)

    def test_real_controller_help_and_error_are_byte_identical(self):
        self.env["ANPAI_HOME"] = str(CONTROLLER.parent)
        for args in (("--help",), ("validate", "--help"), ("invalid-command",)):
            with self.subTest(args=args):
                expected = subprocess.run([sys.executable, str(CONTROLLER / "projectctl.py"), *args],
                                          cwd=self.workspace, env=self.env, capture_output=True)
                actual = self.run_entry(*args)
                self.assertEqual((actual.returncode, actual.stdout, actual.stderr),
                                 (expected.returncode, expected.stdout, expected.stderr))
