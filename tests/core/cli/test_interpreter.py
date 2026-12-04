"""The source CLI finds its Python without assuming an inherited login PATH."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[3]


class SourceInterpreterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.product = self.root / 'product'
        (self.product / 'bin').mkdir(parents=True)
        self.entry = self.product / 'bin/anpai'
        shutil.copy2(SOURCE / 'bin/anpai', self.entry)
        (self.product / 'core').symlink_to(SOURCE / 'core', target_is_directory=True)
        self.tools = self.root / 'tools'
        self.tools.mkdir()
        (self.tools / 'dirname').symlink_to(shutil.which('dirname'))
        self.account = self.root / 'account'
        self.account.mkdir()
        bootstrap = self.tools / 'python3'
        bootstrap.write_text('#!/bin/sh\nprintf "%s\\n" "$TEST_ACCOUNT_HOME"\n')
        bootstrap.chmod(0o755)
        self.env = {'PATH': str(self.tools), 'HOME': str(self.root / 'isolated-home'),
                    'TEST_ACCOUNT_HOME': str(self.account), 'PYTHONDONTWRITEBYTECODE': '1'}

    def run_cli(self, *args):
        return subprocess.run([str(self.entry), *args], env=self.env, cwd=self.root,
                              capture_output=True, text=True, timeout=10)

    def test_finds_account_python_when_home_and_path_are_isolated(self):
        installed = self.account / '.local/bin'
        installed.mkdir(parents=True)
        (installed / 'python3.12').symlink_to(sys.executable)
        result = self.run_cli('memory', '--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('usage:', result.stdout)

    def test_macos_account_lookup_does_not_need_python_app(self):
        installed = self.account / '.local/bin'
        installed.mkdir(parents=True)
        (installed / 'python3.12').symlink_to(sys.executable)
        identity = self.tools / 'id'
        identity.write_text('#!/bin/sh\nprintf "fixture-account\\n"\n')
        identity.chmod(0o755)
        directory = self.tools / 'dscl'
        directory.write_text('#!/bin/sh\nprintf "NFSHomeDirectory: %s\\n" "$TEST_ACCOUNT_HOME"\n')
        directory.chmod(0o755)
        bootstrap = self.tools / 'python3'
        bootstrap.write_text('#!/bin/sh\nexit 88\n')
        result = self.run_cli('memory', '--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('usage:', result.stdout)

    def test_source_virtual_environment_is_used(self):
        venv = self.product / '.venv-dev/bin'
        venv.mkdir(parents=True)
        (venv / 'python').symlink_to(sys.executable)
        result = self.run_cli('memory', '--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('usage:', result.stdout)

    def test_bad_venv_does_not_mask_account_python(self):
        venv = self.product / '.venv-dev/bin'
        venv.mkdir(parents=True)
        wrong = venv / 'python'
        wrong.write_text('#!/bin/sh\nexit 1\n')
        wrong.chmod(0o755)
        installed = self.account / '.local/bin'
        installed.mkdir(parents=True)
        (installed / 'python3.12').symlink_to(sys.executable)
        result = self.run_cli('memory', '--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('usage:', result.stdout)

    def test_versioned_python_on_path_is_used(self):
        (self.tools / 'python3.12').symlink_to(sys.executable)
        result = self.run_cli('memory', '--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('usage:', result.stdout)

    def test_explicit_python_has_priority(self):
        chosen = self.root / 'chosen-python'
        chosen.write_text('#!/bin/sh\nprintf "selected explicitly\\n"\n')
        chosen.chmod(0o755)
        self.env['ANPAI_PYTHON'] = str(chosen)
        result = self.run_cli('memory', '--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'selected explicitly\n')

    def test_missing_runtime_fails_clearly(self):
        result = self.run_cli('memory', '--help')
        self.assertEqual(result.returncode, 127)
        self.assertIn('Python 3.12', result.stderr)


if __name__ == '__main__':
    unittest.main()
