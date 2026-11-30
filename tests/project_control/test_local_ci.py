"""Exercise the local CI entry point without contacting GitHub or running smoke."""

from __future__ import annotations

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from core.testing.safe_temp import test_directory


ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40


class LocalCIFixtureTests(unittest.TestCase):
    def setUp(self):
        temp_root = test_directory("/private/tmp" if Path("/private/tmp").is_dir() else "/tmp")
        self.temporary = tempfile.TemporaryDirectory(prefix="anpai-local-ci-test-", dir=temp_root)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        checks = self.root / "repo/scripts/checks"
        checks.mkdir(parents=True)
        for name in ("local-ci.sh", "controller_tests.py"):
            shutil.copy2(ROOT / "scripts/checks" / name, checks / name)
        helper = self.root / "repo/core/testing/safe_temp.py"
        helper.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "core/testing/safe_temp.py", helper)
        self.entry = checks / "local-ci.sh"
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls"
        self.capture = self.root / "smoke-fixture"
        self.fixture = self.project("project")
        previous = self.project("previous-project")

        venv_python = self.write_executable("venv-python", """\
#!/bin/sh
if [ "$1" = -m ] && [ "$2" = pip ]; then exit 0; fi
if [ "$1" = - ]; then cat >/dev/null; exit 0; fi
exit 96
""")
        python = self.home / ".local/bin/python3.12"
        python.parent.mkdir(parents=True)
        python.write_text("""\
#!/bin/sh
if [ "$1" = -m ] && [ "$2" = venv ]; then
    mkdir -p "$3/bin"
    cp "$FAKE_VENV_PYTHON" "$3/bin/python"
    exit 0
fi
exec "$FAKE_REAL_PYTHON" "$@"
""", encoding="utf-8")
        python.chmod(0o755)
        self.write_executable("python3.12", python.read_text(encoding="utf-8"))
        smoke = self.write_executable("smoke", """\
#!/bin/sh
printf '%s' "$PROJECTCTL_REAL_PROJECT" > "$FAKE_SMOKE_CAPTURE"
printf '%s\\n' 'smoke: ok'
""")
        self.write_executable("git", """\
#!/bin/sh
printf 'git %s\\n' "$*" >> "$FAKE_CALLS"
if [ "$1" = -C ]; then shift 2; fi
case "$1:$2" in
    rev-parse:*) printf '%s\\n' "$FAKE_SHA" ;;
    worktree:add)
        mkdir -p "$4/scripts/checks"
        cp "$FAKE_SMOKE" "$4/scripts/checks/smoke.sh"
        touch "$4/.git"
        if [ -n "${FAKE_LOG_LINK:-}" ]; then
            for d in "$ANPAI_TEST_TMP_ROOT"/anpai-local-ci-log.*; do
                /bin/ln -s "$FAKE_LOG_LINK" "$d/$FAKE_SHA.log"
            done
        fi
        ;;
    worktree:remove)
        if [ "${FAKE_REMOVE_FAIL:-0}" = 1 ]; then exit 1; fi
        case "$4" in
            /private/tmp/anpai-local-ci.*/tree|/tmp/anpai-local-ci.*/tree|"${ANPAI_TEST_TMP_ROOT:-__unset__}"/anpai-local-ci.*/tree) rm -rf -- "$4" ;;
            *) exit 97 ;;
        esac
        ;;
    *) exit 98 ;;
esac
""")
        self.write_executable("gh", """\
#!/bin/sh
printf 'gh %s\\n' "$*" >> "$FAKE_CALLS"
[ "$1" = api ] || exit 99
printf '%s\\n' '{"context":"local/smoke","state":"success"}'
""")
        # The fake worker is finished before cleanup; no system process inspection
        # is needed (and sandboxed environments may not permit ps).
        self.write_executable("ps", "#!/bin/sh\nexit 0\n")
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "LC_ALL": "C",
            "PROJECTCTL_REAL_PROJECT": str(previous),
            "FAKE_CALLS": str(self.calls),
            "FAKE_REAL_PYTHON": sys.executable,
            "FAKE_SHA": SHA,
            "FAKE_SMOKE": str(smoke),
            "FAKE_SMOKE_CAPTURE": str(self.capture),
            "FAKE_VENV_PYTHON": str(venv_python),
        }
        if "ANPAI_TEST_TMP_ROOT" in os.environ:
            self.env["ANPAI_TEST_TMP_ROOT"] = str(self.root)

    def project(self, name):
        path = self.root / name
        path.mkdir()
        (path / "work-graph.yaml").write_text("nodes: []\n", encoding="utf-8")
        return path

    def write_executable(self, name, content):
        path = self.bin / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)
        return path

    def run_entry(self, *args):
        return subprocess.run(["/bin/bash", str(self.entry), *args], cwd=self.root,
                              env=self.env, capture_output=True, text=True, timeout=30)

    def assert_rejected_before_git_or_gh(self, *args):
        result = self.run_entry(*args)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stderr.strip(), "failure must explain itself")
        self.assertFalse(self.calls.exists(), result.stdout + result.stderr)
        self.assertFalse(self.capture.exists())
        return result

    def test_missing_fixture_does_not_fall_back_to_environment(self):
        result = self.run_entry(SHA)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("isolated project copy is required", result.stderr)
        if self.calls.exists():
            self.assertNotIn("gh ", self.calls.read_text(encoding="utf-8"))
        self.assertFalse(self.capture.exists())

    def test_relative_fixture_is_rejected(self):
        self.assert_rejected_before_git_or_gh(SHA, "project")

    def test_fixture_outside_tmp_is_rejected(self):
        paths = [Path("/")]
        if Path("/private/var/folders").is_dir():
            paths.append(Path("/private/var/folders"))
        for path in paths:
            with self.subTest(path=path):
                result = self.assert_rejected_before_git_or_gh(SHA, str(path))
                self.assertRegex(result.stderr, r"(?i)(temporary|/tmp)")

    def test_fixture_without_graph_is_rejected(self):
        missing = self.root / "missing-graph"
        missing.mkdir()
        self.assert_rejected_before_git_or_gh(SHA, str(missing))

    def test_fixture_with_symlink_is_rejected(self):
        (self.fixture / "link").symlink_to(self.fixture / "work-graph.yaml")
        self.assert_rejected_before_git_or_gh(SHA, str(self.fixture))

    def test_explicit_fixture_overrides_environment_and_reaches_smoke(self):
        result = self.run_entry(SHA, str(self.fixture))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.capture.read_text(encoding="utf-8"), str(self.fixture))
        calls = self.calls.read_text(encoding="utf-8")
        self.assertIn("git ", calls)
        self.assertIn("state=success", calls)
        self.assertIn("context=local/smoke", calls)

    def test_fixture_preflight_ignores_pythonhome(self):
        self.env["PYTHONHOME"] = str(self.root / "missing-python-home")
        result = self.run_entry(SHA, str(self.fixture))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.capture.read_text(encoding="utf-8"), str(self.fixture))

    @staticmethod
    def log_path(result):
        line = next(row for row in result.stdout.splitlines() if row.startswith("local-ci: log "))
        return Path(line.removeprefix("local-ci: log "))

    def test_isolated_runs_keep_separate_logs(self):
        first = self.run_entry(SHA, str(self.fixture))
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        first_log = self.log_path(first)
        before = first_log.read_bytes()
        second = self.run_entry(SHA, str(self.fixture))
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        second_log = self.log_path(second)
        if "ANPAI_TEST_TMP_ROOT" in self.env:
            self.assertNotEqual(first_log, second_log)
        self.assertEqual(first_log.read_bytes(), before)
        self.assertIn(b"smoke: ok", second_log.read_bytes())

    def test_isolated_log_symlink_is_not_followed(self):
        if "ANPAI_TEST_TMP_ROOT" not in self.env:
            result = self.run_entry(SHA, str(self.fixture))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return
        target = self.root / "protected-log"
        target.write_text("keep", encoding="utf-8")
        self.env["FAKE_LOG_LINK"] = str(target)
        result = self.run_entry(SHA, str(self.fixture))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("could not save log", result.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")
        self.assertTrue(self.log_path(result).is_symlink())

    def test_worktree_removal_failure_fails_the_run_and_keeps_the_log(self):
        self.env["FAKE_REMOVE_FAIL"] = "1"
        result = self.run_entry(SHA, str(self.fixture))
        calls = self.calls.read_text(encoding="utf-8")
        remove = next(line for line in calls.splitlines() if "worktree remove --force " in line)
        tree = Path(remove.rsplit(" ", 1)[1])
        self.assertRegex(tree.parent.name, r"^anpai-local-ci\.[A-Za-z0-9]+$")
        expected = self.env.get("ANPAI_TEST_TMP_ROOT", "/private/tmp" if Path("/private/tmp").is_dir() else "/tmp")
        self.assertEqual(tree.parent.parent.resolve(), Path(expected).resolve())
        self.addCleanup(shutil.rmtree, tree.parent)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"worktree cleanup failed: {tree}", result.stderr)
        self.assertTrue((tree / ".git").exists())
        self.assertIn("state=failure", calls)
        log = self.log_path(result)
        expected_parent = self.root if "ANPAI_TEST_TMP_ROOT" in self.env else self.home / "ai/tmp/local-ci"
        self.assertEqual(log.parent.parent if "ANPAI_TEST_TMP_ROOT" in self.env else log.parent, expected_parent)
        self.assertIn("smoke: ok", log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
