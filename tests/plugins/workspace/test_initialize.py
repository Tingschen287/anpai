import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import re
import stat
import tempfile
import unittest
from unittest.mock import patch


from core.api.events import APIError
from core.backend import Backend, ledger
from core.store.workspace_checks import selected_path


PLUGIN = Path(__file__).resolve().parents[3] / "plugins" / "workspace"
SPEC = spec_from_file_location("_workspace_initialize_under_test", PLUGIN / "initialize.py")
MODULE = module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

STUDIO = "studio-fixture"
BRIEF = STUDIO + "/brief.md"
WORKSPACE_DIRS = (
    "00.projects", "01.assets", "02.research", "03.knowledge", "04.share",
    "05.code", "06.team", "07.career", "08.wiki",
)
WORKSPACE_FILES = (
    "README.md", "AGENTS.md", "CLAUDE.md", ".gitignore", "00.projects/INDEX.md",
    *(directory + "/README.md" for directory in WORKSPACE_DIRS),
)


def snapshot(root):
    result = {}

    def visit(directory):
        for path in sorted(directory.iterdir()):
            info = path.lstat()
            relative = path.relative_to(root).as_posix()
            if stat.S_ISLNK(info.st_mode):
                kind, body = "link", os.readlink(path).encode()
            elif stat.S_ISDIR(info.st_mode):
                kind, body = "dir", b""
                visit(path)
            elif stat.S_ISREG(info.st_mode):
                kind, body = "file", path.read_bytes()
            else:
                kind, body = "other", b""
            result[relative] = (kind, stat.S_IMODE(info.st_mode),
                                hashlib.sha256(body).hexdigest(), info.st_mtime_ns)

    if os.path.lexists(root):
        visit(root)
    return result


class InitializeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def initialize(self, target, enabled=True, **overrides):
        arguments = dict(path=str(target), studio=STUDIO, brief=BRIEF, enabled=enabled)
        arguments.update(overrides)
        return MODULE.initialize(**arguments)

    def assert_shape(self, target, enabled):
        paths = snapshot(target)
        files = {name for name, value in paths.items() if value[0] == "file"}
        directories = {name for name, value in paths.items() if value[0] == "dir"}
        self.assertEqual(files, set(WORKSPACE_FILES if enabled else ()) | {BRIEF})
        self.assertEqual(directories, set(WORKSPACE_DIRS if enabled else ()) | {STUDIO})
        self.assertEqual(len(paths), len(files) + len(directories))

    def test_enabled_builds_exact_workspace_and_frontmatter(self):
        target = self.root / "enabled"
        target.mkdir()
        result = self.initialize(target)
        self.assertRegex(result["id"], re.compile(r"^[A-Za-z0-9_.:-]+$"))
        self.assert_shape(target, True)
        self.assertTrue((target / "README.md").read_text().startswith(
            "---\nkind: workspace\nversion: 1\n---\n"))
        self.assertTrue((target / BRIEF).read_text().strip())

    def test_disabled_builds_only_studio_and_brief(self):
        target = self.root / "disabled"
        result = self.initialize(target, enabled=False)
        self.assertRegex(result["id"], re.compile(r"^[A-Za-z0-9_.:-]+$"))
        self.assert_shape(target, False)
        for directory in WORKSPACE_DIRS:
            self.assertFalse((target / directory).exists())

    def test_same_initialization_replay_has_no_file_effects(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                target = self.root / str(enabled)
                first = self.initialize(target, enabled=enabled)
                before = snapshot(target)
                self.assertEqual(self.initialize(target, enabled=enabled), first)
                self.assertEqual(snapshot(target), before)

    def test_file_and_nonempty_directory_conflicts_are_not_modified(self):
        for kind in ("file", "directory", "brief"):
            with self.subTest(kind=kind):
                case = self.root / kind
                case.mkdir()
                target = case / "selected"
                if kind == "file":
                    target.write_text("keep")
                else:
                    target.mkdir()
                    member = target / ("keep" if kind == "directory" else BRIEF)
                    member.parent.mkdir(parents=True, exist_ok=True)
                    member.write_text("keep")
                before = snapshot(case)
                with self.assertRaises(FileExistsError):
                    self.initialize(target)
                self.assertEqual(snapshot(case), before)

    def test_only_system_junk_files_count_as_empty(self):
        target = self.root / "junk-only"
        target.mkdir()
        for name in (".DS_Store", "._synthetic", ".localized", "Icon\r"):
            (target / name).write_bytes(b"junk")
        result = self.initialize(target)
        self.assertRegex(result["id"], re.compile(r"^[A-Za-z0-9_.:-]+$"))
        self.assertTrue((target / "README.md").is_file())
        self.assertTrue((target / "00.projects").is_dir())
        self.assertTrue((target / BRIEF).is_file())
        for name in (".DS_Store", "._synthetic", ".localized", "Icon\r"):
            self.assertEqual((target / name).read_bytes(), b"junk")
        before = snapshot(target)
        self.assertEqual(self.initialize(target), result)
        self.assertEqual(snapshot(target), before)

    def test_system_junk_directory_still_conflicts(self):
        target = self.root / "junk-dir"
        target.mkdir()
        (target / ".localized").mkdir()
        (target / "._notes").mkdir()
        before = snapshot(target)
        with self.assertRaises(FileExistsError):
            self.initialize(target)
        self.assertEqual(snapshot(target), before)

    def test_junk_file_plus_other_entry_still_conflicts(self):
        target = self.root / "mixed"
        target.mkdir()
        (target / ".DS_Store").write_bytes(b"junk")
        (target / "extra.tmp").write_bytes(b"keep")
        before = snapshot(target)
        with self.assertRaises(FileExistsError):
            self.initialize(target)
        self.assertEqual(snapshot(target), before)

    def test_same_names_different_bytes_still_conflict(self):
        target = self.root / "replay"
        self.initialize(target)
        readme = target / "README.md"
        readme.write_bytes(readme.read_bytes() + b"\n")
        before = snapshot(target)
        with self.assertRaises(FileExistsError):
            self.initialize(target)
        self.assertEqual(snapshot(target), before)

    def test_create_on_nonempty_conflicts_without_reading_the_outsider(self):
        target = self.root / "selected"
        target.mkdir()
        outsider = target / "extra-dir"
        outsider.mkdir()
        secret = outsider / "secret.bin"
        secret.write_bytes(b"do-not-read")
        outsider.chmod(0)
        reads = []
        original = MODULE.Path.read_bytes

        def record(self, *args, **kwargs):
            reads.append(self)
            return original(self, *args, **kwargs)

        try:
            with patch.object(MODULE.Path, "read_bytes", record):
                with self.assertRaises(FileExistsError):
                    self.initialize(target)
        finally:
            outsider.chmod(0o700)
        self.assertFalse(any(path.is_relative_to(outsider) for path in reads))
        self.assertEqual(secret.read_bytes(), b"do-not-read")
        self.assertFalse((target / "README.md").exists())

    def test_read_only_empty_directory_is_not_modified(self):
        target = self.root / "denied"
        target.mkdir()
        target.chmod(0o500)
        try:
            self.assertFalse(os.access(target, os.W_OK))
            before = snapshot(self.root)
            with self.assertRaises(PermissionError):
                self.initialize(target)
            self.assertEqual(snapshot(self.root), before)
        finally:
            target.chmod(0o700)

    def test_invalid_paths_and_types_never_create_workspace_members(self):
        target = self.root / "selected"
        bad_arguments = (
            {"studio": "../outside"}, {"brief": "brief.md"},
            {"brief": STUDIO + "/../escape"}, {"brief": "/tmp/escape"},
            {"enabled": 1}, {"path": "relative"},
        )
        for overrides in bad_arguments:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    self.initialize(target, **overrides)
                self.assertEqual(snapshot(self.root), {})

    def test_dotdot_path_segments_are_rejected_before_writing(self):
        root = self.root.resolve()
        (root / "x").mkdir()
        for suffix in ("x/../plain", "x/../\u0301y", "terminal/x/.."):
            with self.subTest(suffix=suffix):
                before = snapshot(self.root)
                with self.assertRaisesRegex(ValueError, r"workspace path may not include '\.\.'"):
                    self.initialize(f"{root}/{suffix}")
                self.assertEqual(snapshot(self.root), before)

    def test_dotdot_is_allowed_in_ordinary_directory_names(self):
        target = self.root / "..foo" / "foo.." / "\u0301y"
        self.initialize(target)
        self.assert_shape(target, True)

    def test_initialize_inside_system_tmp(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            target = Path(directory) / "selected"
            self.initialize(target)
            self.assert_shape(target, True)

    def test_dotdot_after_symlink_conflicts_without_writes_or_selection_change(self):
        workspace = self.root / "workspaces"
        (workspace / "real" / "deep").mkdir(parents=True)
        (workspace / "real" / "target").mkdir()
        (workspace / "target").mkdir()
        (workspace / "link").symlink_to("real/deep")
        selected = str(workspace / "selected")
        rejected = f"{workspace}/link/../target"

        data = self.root / "data"
        store = ledger(data)
        self.addCleanup(store.close)
        store.register_principal("local", "human", "mac_signed")
        store.register_owner("local")
        backend = Backend(store, data)
        self.addCleanup(backend.close)
        backend.start()

        def request(path, key):
            return backend.handle(
                "post_plugins_id_actions_action", {"id": "workspace", "action": "initialize"}, {},
                {"target": {"kind": "plugin", "plugin_id": "workspace"}, "action": "initialize",
                 "arguments": {"path": path, "studio": STUDIO, "brief": BRIEF, "enabled": True}},
                {"Idempotency-Key": key},
            )

        status, action = request(selected, "select-workspace")
        self.assertEqual((status, action["status"]), (201, "succeeded"))
        self.assertEqual(selected_path(store), selected)
        before = snapshot(workspace)
        with self.assertRaises(APIError) as error:
            request(rejected, "reject-dotdot")
        self.assertEqual((error.exception.status, error.exception.code), (409, "CONFLICT"))
        self.assertEqual(snapshot(workspace), before)
        self.assertEqual(selected_path(store), selected)
        self.assertIsNone(store.m5.workspace_project(rejected))
        self.assertIsNone(store.m5.workspace_project(str(workspace / "target")))
        self.assertIsNone(store.m5.workspace_project(str(workspace / "real" / "target")))
        [attempt] = [row for row in store.list_action_invocations()["items"]
                     if row["arguments"]["path"] == rejected]
        self.assertEqual((attempt["status"], attempt["output_ref"]), ("unknown", None))


if __name__ == "__main__":
    unittest.main()
