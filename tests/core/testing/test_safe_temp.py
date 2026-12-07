"""The test scratch root must never follow links into a real workspace."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.testing import safe_temp


class SafeTempRootTests(unittest.TestCase):
    def setUp(self):
        parent = os.environ.get('ANPAI_TEST_TMP_ROOT') or os.environ.get('TMPDIR')
        self.scratch = tempfile.TemporaryDirectory(prefix='guard-', dir=parent)
        self.addCleanup(self.scratch.cleanup)
        self.home = Path(self.scratch.name).resolve() / 'fake-home'
        self.anchor = self.home / 'ai/tmp'
        self.root = self.anchor / 'run'
        self.root.mkdir(parents=True)
        self.env = {safe_temp.ROOT_ENV: str(self.root), 'HOME': '/synthetic-untrusted-home'}
        self.account = patch.object(safe_temp.pwd, 'getpwuid',
                                    return_value=SimpleNamespace(pw_dir=str(self.home)))
        self.account.start()
        self.addCleanup(self.account.stop)

    def test_unset_keeps_original_default(self):
        expected = Path('/private/tmp') if Path('/private/tmp').is_dir() else Path('/tmp')
        self.assertEqual(safe_temp.temporary_root({}), expected)

    def test_owned_descendant_is_accepted_and_home_environment_is_ignored(self):
        self.assertEqual(safe_temp.alternate_root(self.env), self.root)
        child = self.root / 'project'
        child.mkdir()
        self.assertTrue(safe_temp.contains_fixture(child, self.env))
        self.assertFalse(safe_temp.contains_fixture(self.root, self.env))

    def test_relative_anchor_outside_missing_and_empty_roots_fail_closed(self):
        for value in ('', 'relative', str(self.anchor), str(self.home),
                      str(self.root / 'missing'), str(self.home / 'ai/00.projects')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                safe_temp.alternate_root({safe_temp.ROOT_ENV: value})

    def test_symlinked_root_or_ancestor_is_rejected(self):
        link = self.anchor / 'link'
        link.symlink_to(self.root, target_is_directory=True)
        (self.root / 'child').mkdir()
        for value in (link, link / 'child'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                safe_temp.alternate_root({safe_temp.ROOT_ENV: str(value)})

    def test_fixture_link_cannot_escape_or_alias_a_child(self):
        outside = self.home / 'outside'
        outside.mkdir()
        (self.root / 'escape').symlink_to(outside, target_is_directory=True)
        child = self.root / 'child'
        child.mkdir()
        (self.root / 'alias').symlink_to(child, target_is_directory=True)
        self.assertFalse(safe_temp.contains_fixture(self.root / 'escape', self.env))
        self.assertFalse(safe_temp.contains_fixture(self.root / 'alias', self.env))

    def test_graph_guard_respects_selected_root_without_changing_legacy_behavior(self):
        child = self.root / 'fixture'
        child.mkdir()
        with patch.dict(os.environ, self.env):
            self.assertTrue(safe_temp.isolated_fixture(child, Path('/private/tmp')))
            self.assertFalse(safe_temp.isolated_fixture(self.home, Path('/private/tmp')))
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(safe_temp.isolated_fixture(Path('/private/tmp/example'), Path('/private/tmp')))
            # TMPDIR can itself be under /private/tmp. Test the legacy boundary
            # with a guaranteed distinct root as well as the real default.
            self.assertFalse(safe_temp.isolated_fixture(child, self.home / 'other-root'))
            self.assertEqual(safe_temp.isolated_fixture(child, Path('/private/tmp')),
                             child.is_relative_to('/private/tmp'))

    def test_real_graph_fixture_constructors_reject_aliased_backend_data(self):
        from core.backend import Backend, ledger
        from core.testing.m4_graph_dispatch import GraphDispatch
        from core.testing.m4_graph_handoff import GraphHandoff
        from core.testing.m4_graph_projection import GraphProjection
        from core.testing.m4_graph_ready import GraphReady
        from core.testing.m4_graph_rerun import GraphRerun

        actual = self.root / 'actual'
        data = actual / 'data'
        data.mkdir(parents=True)
        alias = self.root / 'alias'
        alias.symlink_to(actual, target_is_directory=True)
        store = ledger(data)
        self.addCleanup(store.close)
        backend = Backend(store, alias / 'data', {})
        self.addCleanup(backend.close)
        with patch.dict(os.environ, self.env):
            for fixture in (GraphReady, GraphDispatch, GraphHandoff, GraphProjection, GraphRerun):
                with self.subTest(fixture=fixture.__name__), self.assertRaises(ValueError):
                    fixture(SimpleNamespace(backend=backend))

    def test_synthetic_account_is_scoped_validated_and_restored(self):
        from core.backend import _external
        from core.connectors import service, triage
        originals = (_external.account_home, service.account_home, triage.account_home)
        data = self.root / 'data'
        data.mkdir()
        with patch.dict(os.environ, self.env):
            with safe_temp.synthetic_account(data, triage=True):
                expected = data / '.synthetic-account-home'
                self.assertEqual((_external.account_home(), service.account_home(), triage.account_home()),
                                 (expected, expected, expected))
            self.assertEqual((_external.account_home, service.account_home, triage.account_home), originals)
            with self.assertRaises(ValueError):
                safe_temp.synthetic_account(self.home, triage=True)
            self.assertEqual((_external.account_home, service.account_home, triage.account_home), originals)

    def test_synthetic_account_rolls_back_when_patch_installation_fails(self):
        from unittest import mock
        from core.backend import _external
        data = self.root / 'data'
        data.mkdir()
        original_account = _external.account_home
        real_patch = mock.patch

        def fail_second(target, **kwargs):
            if target == 'core.connectors.service.account_home':
                raise RuntimeError('synthetic patch failure')
            return real_patch(target, **kwargs)

        with patch.dict(os.environ, self.env), real_patch.object(mock, 'patch', side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, 'synthetic patch failure'):
                safe_temp.synthetic_account(data)
        self.assertIs(_external.account_home, original_account)

    def test_group_or_world_writable_root_is_rejected(self):
        self.root.chmod(0o777)
        try:
            with self.assertRaises(ValueError):
                safe_temp.alternate_root(self.env)
        finally:
            self.root.chmod(0o700)


if __name__ == '__main__':
    unittest.main()
