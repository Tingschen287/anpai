import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "test_groups_script", ROOT / "scripts" / "checks" / "test_groups.py"
)
tg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tg)


def touch(root, rel):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("")


class TestGroups(unittest.TestCase):
    def test_repo_has_no_missed_test_files(self):
        self.assertEqual(tg.missed(ROOT), [])

    def test_every_core_dir_is_a_group(self):
        groups = tg.groups(ROOT)
        for d in (ROOT / "tests" / "core").iterdir():
            if d.is_dir() and d.name != "__pycache__":
                self.assertIn("tests/core/" + d.name, groups)

    def test_acceptance_is_never_a_group(self):
        self.assertFalse([g for g in tg.groups(ROOT) if "acceptance" in g])

    def test_detects_uncovered_test_file(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            touch(root, "tests/test_a.py")
            touch(root, "tests/core/store/test_s.py")
            touch(root, "tests/extra/test_x.py")  # 非包子目录，discover 看不到
            touch(root, "tests/acceptance/m1/test_m1.py")  # 排除
            missed = [p.relative_to(root).as_posix() for p in tg.missed(root)]
            self.assertEqual(missed, ["tests/extra/test_x.py"])

    def test_package_subdir_is_covered(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            touch(root, "tests/checks/__init__.py")
            touch(root, "tests/checks/test_c.py")
            self.assertEqual(tg.missed(root), [])


if __name__ == "__main__":
    unittest.main()
