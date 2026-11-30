from __future__ import annotations

import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

from core.testing.safe_temp import test_directory


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/checks/controller_tests.py"
spec = importlib.util.spec_from_file_location("controller_tests", SCRIPT)
controller_tests = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(controller_tests)


class ControllerSuiteGateTests(unittest.TestCase):
    def run_gate(self, *cases):
        suite = unittest.TestSuite(cases)
        return controller_tests.run_suite(suite, io.StringIO())

    def test_nonempty_passing_suite_passes(self):
        self.assertTrue(self.run_gate(unittest.FunctionTestCase(lambda: None)))

    def test_empty_suite_fails(self):
        self.assertFalse(self.run_gate())

    def test_skipped_test_fails(self):
        @unittest.skip("synthetic skip")
        def skipped():
            pass
        self.assertFalse(self.run_gate(unittest.FunctionTestCase(skipped)))

    def test_failing_test_fails(self):
        def failed():
            raise AssertionError("synthetic failure")
        self.assertFalse(self.run_gate(unittest.FunctionTestCase(failed)))

    def test_expected_failure_does_not_count_as_green(self):
        class ExpectedFailure(unittest.TestCase):
            @unittest.expectedFailure
            def test_known_failure(self):
                self.fail("synthetic failure")
        self.assertFalse(self.run_gate(ExpectedFailure("test_known_failure")))

    def test_fixture_must_be_explicit_and_absolute(self):
        self.assertIsNotNone(controller_tests.fixture_error(None))
        self.assertIsNotNone(controller_tests.fixture_error("relative"))

    def test_fixture_requires_graph_and_no_symlinks(self):
        temporary_root = test_directory("/private/tmp" if Path("/private/tmp").is_dir() else "/tmp")
        with tempfile.TemporaryDirectory(dir=temporary_root) as directory:
            project = Path(directory) / "project"
            project.mkdir()
            self.assertIsNotNone(controller_tests.fixture_error(str(project)))
            (project / "work-graph.yaml").write_text("nodes: []\n", encoding="utf-8")
            self.assertIsNone(controller_tests.fixture_error(str(project)))
            (project / "link").symlink_to(project / "work-graph.yaml")
            self.assertIsNotNone(controller_tests.fixture_error(str(project)))

    def test_non_temporary_fixture_is_refused(self):
        self.assertIn("must be inside /tmp", controller_tests.fixture_error("/"))

    def test_macos_user_temporary_directory_is_refused(self):
        root = Path("/private/var/folders")
        if root.is_dir():
            self.assertIn("must be inside /tmp", controller_tests.fixture_error(str(root)))

    def test_symlink_to_outside_temporary_roots_is_refused(self):
        temporary_root = test_directory("/private/tmp" if Path("/private/tmp").is_dir() else "/tmp")
        with tempfile.TemporaryDirectory(dir=temporary_root) as directory:
            link = Path(directory) / "outside"
            link.symlink_to("/", target_is_directory=True)
            self.assertIn("must be inside /tmp", controller_tests.fixture_error(str(link)))


if __name__ == "__main__":
    unittest.main()
