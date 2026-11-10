import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPS = ROOT / "scripts" / "checks" / "deps.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load_deps():
    spec = importlib.util.spec_from_file_location("anpai_deps", DEPS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DepsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.deps = load_deps()

    def test_ok_fixture_is_clean(self):
        self.assertEqual(self.deps.check(FIXTURES / "ok"), [])

    def test_bad_fixture_reports_file_and_line(self):
        found = self.deps.check(FIXTURES / "bad")
        self.assertEqual(found, [
            "core/api/leak.py:1: core 不能 import plugins",
            "core/api/leak.py:2: 只有 core/store 可以 import sqlite3",
            "core/store/bridge.py:2: core 不能 import plugins",
            "plugins/side.py:1: 只有 core/store 可以 import sqlite3",
        ])

    def test_cli_bad_fixture_exits_nonzero(self):
        result = subprocess.run(
            [sys.executable, str(DEPS), str(FIXTURES / "bad")],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("core/api/leak.py:1:", result.stdout)
        self.assertIn("plugins/side.py:1:", result.stdout)
        self.assertNotIn("deps: ok", result.stdout)

    def test_cli_ok_fixture_exits_zero(self):
        result = subprocess.run(
            [sys.executable, str(DEPS), str(FIXTURES / "ok")],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "deps: ok")

    def test_aliases_dynamic_imports_and_store_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write(root / "core" / "api" / "late.py", "def f():\n    import sqlite3 as db\n    from plugins.graph import run\n")
            self.write(root / "core" / "store.py", "import sqlite3\nimport importlib\nimportlib.import_module('plugins')\n")
            self.write(root / "plugins" / "x.py", "__import__('sqlite3')\n")
            self.write(root / "src" / "tool.py", "import sqlite3\n")
            found = self.deps.check(root)
        self.assertEqual(found, [
            "core/api/late.py:2: 只有 core/store 可以 import sqlite3",
            "core/api/late.py:3: core 不能 import plugins",
            "core/store.py:3: core 不能 import plugins",
            "plugins/x.py:1: 只有 core/store 可以 import sqlite3",
            "src/tool.py:1: 只有 core/store 可以 import sqlite3",
        ])

    def test_names_that_only_look_similar_are_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write(root / "core" / "api" / "ok.py", "import plugins_extra\nname = 'sqlite3'\nimport importlib\nimportlib.import_module(name)\nfrom .plugins import local\n")
            self.assertEqual(self.deps.check(root), [])

    def test_contracts_and_tests_are_not_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = "import sqlite3\nfrom plugins import graph\n"
            self.write(root / "contracts" / "test_contracts.py", sample)
            self.write(root / "tests" / "test_store.py", sample)
            self.write(root / ".venv-dev" / "lib" / "bad.py", sample)
            self.assertEqual(self.deps.check(root), [])

    def test_unreadable_syntax_is_a_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write(root / "core" / "api" / "bad.py", "def (\n")
            found = self.deps.check(root)
        self.assertEqual(len(found), 1)
        self.assertIn("core/api/bad.py:1:", found[0])

    def test_repo_has_no_violations(self):
        self.assertEqual(self.deps.check(ROOT), [])

    def test_requirements_pin_jsonschema_and_document_install(self):
        text = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
        self.assertIn("jsonschema==4.25.1", text)
        self.assertIn("openapi-spec-validator==0.7.2", text)
        self.assertIn("~/.local/bin/python3.12 -m venv .venv-dev", text)
        self.assertNotIn("uv/archive", text)

    def write(self, path: Path, text: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
