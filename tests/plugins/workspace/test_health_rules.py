import sys
import tempfile
from pathlib import Path
import unittest


PLUGIN = Path(__file__).resolve().parents[3] / "plugins" / "workspace"
sys.path.insert(0, str(PLUGIN))
try:
    from health import check
    from health_rules import ROOT_ALLOWED
finally:
    sys.path.remove(str(PLUGIN))


JUNK = (".DS_Store", "._synthetic", ".localized", "Icon\r")
NEAR_MISS = ("Icon", "DS_Store", "foo._bar", ".DS_Store.bak")


class HealthJunkTests(unittest.TestCase):
    def directory(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name).resolve()

    def root_extras(self, root):
        return [item for item in check(str(root))["issues"] if item["code"] == "root_extra"]

    def test_allow_list_does_not_gain_system_junk(self):
        self.assertTrue(ROOT_ALLOWED.isdisjoint({".DS_Store", ".localized", "Icon\r"}))
        self.assertFalse(any(name.startswith("._") for name in ROOT_ALLOWED))

    def test_each_system_junk_name_is_not_reported(self):
        for name in JUNK:
            with self.subTest(name=name):
                root = self.directory()
                (root / name).write_bytes(b"junk")
                self.assertEqual(self.root_extras(root), [])

    def test_extra_tmp_is_still_reported(self):
        root = self.directory()
        (root / "extra.tmp").write_text("synthetic", encoding="utf-8")
        self.assertEqual(self.root_extras(root), [{"code": "root_extra", "path": "extra.tmp"}])

    def test_extra_tmp_is_still_reported_beside_system_junk(self):
        root = self.directory()
        (root / "extra.tmp").write_text("synthetic", encoding="utf-8")
        for name in JUNK:
            (root / name).write_bytes(b"junk")
        self.assertEqual(self.root_extras(root), [{"code": "root_extra", "path": "extra.tmp"}])

    def test_junk_directories_are_still_reported(self):
        for name in ("._notes", ".localized"):
            with self.subTest(name=name):
                root = self.directory()
                (root / name).mkdir()
                self.assertEqual(self.root_extras(root), [{"code": "root_extra", "path": name}])

    def test_near_miss_names_are_still_reported(self):
        for name in NEAR_MISS:
            with self.subTest(name=name):
                root = self.directory()
                (root / name).write_bytes(b"junk")
                self.assertEqual(self.root_extras(root), [{"code": "root_extra", "path": name}])


if __name__ == "__main__":
    unittest.main()
