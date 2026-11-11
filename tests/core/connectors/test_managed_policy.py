"""Managed policy checks use synthetic documents, never login files or a model."""
import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.connectors.policy import (ManagedSettings, check_managed_settings, external_policy_decision,
                                    external_directory_identity, managed_settings_locations,
                                    read_managed_files, read_managed_settings, verified_external_directory)


class ManagedPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.base = self.root / 'system'
        self.cache = self.root / 'remote-settings.json'
        self.workspace = self.root / 'external' / 'session'

    def decision(self, *documents, uncertain=False):
        return check_managed_settings(ManagedSettings(documents, uncertain), self.workspace)

    def test_absent_managed_settings_allow(self):
        result = read_managed_files(self.base, self.cache)
        self.assertEqual(check_managed_settings(result, self.workspace), (True, ''))

    def test_production_reader_allows_absent_local_and_remote_sources(self):
        plist = self.root / 'preferences' / 'com.anthropic.claudecode.plist'
        with patch('core.connectors.policy.managed_settings_locations',
                   return_value=(self.base, self.cache, (plist,))):
            self.assertEqual(read_managed_settings(), ManagedSettings())
            self.assertEqual(external_policy_decision(self.workspace), (True, ''))

    def test_production_locations_include_system_and_account_cache(self):
        home = self.root / 'account'
        with patch('core.connectors.policy.account_home', return_value=home), \
             patch('core.connectors.policy.pwd.getpwuid', return_value=SimpleNamespace(pw_name='account')):
            with patch('core.connectors.policy.sys.platform', 'darwin'):
                base, cache, plists = managed_settings_locations()
                self.assertEqual(base, Path('/Library/Application Support/ClaudeCode'))
                self.assertEqual(cache, home / '.claude/remote-settings.json')
                self.assertEqual(plists, (Path('/Library/Managed Preferences/com.anthropic.claudecode.plist'),
                    Path('/Library/Managed Preferences/account/com.anthropic.claudecode.plist')))
            with patch('core.connectors.policy.sys.platform', 'linux'):
                self.assertEqual(managed_settings_locations(),
                                 (Path('/etc/claude-code'), home / '.claude/remote-settings.json', ()))
            with patch('core.connectors.policy.sys.platform', 'unsupported'):
                self.assertFalse(external_policy_decision(self.workspace)[0])

    def test_each_policy_source_is_rechecked_and_safe_documents_allow(self):
        plist = self.root / 'preferences' / 'com.anthropic.claudecode.plist'
        user_plist = self.root / 'preferences' / 'account' / 'com.anthropic.claudecode.plist'
        sources = ((self.base / 'managed-settings.json', False),
                   (self.base / 'managed-settings.d' / '10.json', False),
                   (self.cache, False), (plist, True), (user_plist, True))
        with patch('core.connectors.policy.managed_settings_locations',
                   return_value=(self.base, self.cache, (plist, user_plist))):
            for path, is_plist in sources:
                with self.subTest(source=path):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    def put(value):
                        path.write_bytes(plistlib.dumps(value) if is_plist else json.dumps(value).encode())
                    put({'hooks': {}, 'permissions': {'additionalDirectories': []}})
                    self.assertEqual(external_policy_decision(self.workspace), (True, ''))
                    put({'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': 'x'}]}]}})
                    allowed, reason = external_policy_decision(self.workspace)
                    self.assertFalse(allowed)
                    self.assertIn('钩子', reason)
                    path.unlink()
                    self.assertEqual(external_policy_decision(self.workspace), (True, ''))

    def test_hooks_and_helpers_refuse(self):
        for value in ({'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': 'x'}]}]}},
                      {'hooks': {'SessionStart': [{'hooks': [{'type': 'http', 'url': 'https://example.invalid'}]}]}},
                      {'apiKeyHelper': 'x'}, {'policyHelper': {'command': 'x'}},
                      {'statusLine': {'type': 'command', 'command': 'x'}}):
            with self.subTest(value=value):
                self.assertFalse(self.decision(value)[0])
        self.assertFalse(self.decision({'hooks': {'SessionStart': []}, 'disableAllHooks': True})[0])

    def test_known_safe_settings_allow_but_invalid_values_refuse(self):
        safe = {'model': 'sonnet', 'language': 'Chinese', 'alwaysThinkingEnabled': False,
                'allowManagedPermissionRulesOnly': True,
                'permissions': {'deny': ['Bash'], 'disableBypassPermissionsMode': 'disable'}}
        self.assertEqual(self.decision(safe), (True, ''))
        for bad in ({'model': {}}, {'language': []}, {'alwaysThinkingEnabled': 'yes'},
                    {'disableAllHooks': None}, {'permissions': {'deny': 'Bash'}},
                    {'permissions': {'disableBypassPermissionsMode': 'anything'}}):
            with self.subTest(value=bad):
                self.assertFalse(self.decision(bad)[0])

    def test_additional_directories_refuse_other_or_uncertain_paths(self):
        for value in (['/outside'], ['~/ai'], ['.'], 'bad', [None]):
            with self.subTest(value=value):
                self.assertFalse(self.decision({'permissions': {'additionalDirectories': value}})[0])
        self.assertTrue(self.decision({'permissions': {'additionalDirectories': [str(self.workspace)]}})[0])
        self.assertTrue(self.decision({'permissions': {'additionalDirectories': [str(self.workspace / 'child')]}})[0])
        self.assertFalse(self.decision({'permissions': {'additionalDirectories': [str(self.workspace) + '-other']}})[0])

    def test_bad_json_duplicate_keys_and_bad_plist_refuse(self):
        self.base.mkdir()
        source = self.base / 'managed-settings.json'
        source.write_text('{"hooks": {}, "hooks": {}}')
        self.assertFalse(check_managed_settings(read_managed_files(self.base, self.cache), self.workspace)[0])
        source.unlink()
        plist = self.root / 'managed.plist'
        plist.write_bytes(b'not a plist')
        self.assertFalse(check_managed_settings(read_managed_files(self.base, self.cache, (plist,)), self.workspace)[0])
        plist.write_bytes(b'<?xml version="1.0"?><plist><dict><key>hooks</key>')
        self.assertFalse(check_managed_settings(read_managed_files(self.base, self.cache, (plist,)), self.workspace)[0])
        plist.write_bytes(b'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
                          b'<key>hooks</key><dict><key>SessionStart</key><array/></dict>'
                          b'<key>hooks</key><dict/></dict></plist>')
        self.assertFalse(check_managed_settings(read_managed_files(self.base, self.cache, (plist,)), self.workspace)[0])

    def test_nonregular_and_symlinked_policy_sources_refuse(self):
        self.base.mkdir()
        source = self.base / 'managed-settings.json'
        source.mkdir()
        self.assertFalse(check_managed_settings(read_managed_files(self.base, self.cache), self.workspace)[0])
        source.rmdir()
        self.cache.symlink_to(self.root / 'missing')
        result = read_managed_files(self.base, self.cache)
        self.assertTrue(result.uncertain)
        self.assertFalse(check_managed_settings(result, self.workspace)[0])

    def test_broken_and_unreadable_files_refuse(self):
        self.base.mkdir()
        (self.base / 'managed-settings.json').write_text('{broken')
        self.assertFalse(check_managed_settings(read_managed_files(self.base, self.cache), self.workspace)[0])
        with patch('core.connectors.policy.os.open', side_effect=PermissionError('denied')):
            self.assertFalse(check_managed_settings(read_managed_files(self.base, self.cache), self.workspace)[0])

    def test_symlinked_settings_are_not_read(self):
        self.base.mkdir()
        target = self.root / 'must-not-read'
        target.write_text('{"hooks": {"SessionStart": []}}')
        (self.base / 'managed-settings.json').symlink_to(target)
        result = read_managed_files(self.base, self.cache)
        self.assertEqual(result.documents, ())
        self.assertTrue(result.uncertain)

    def test_symlinked_ancestor_refuses_every_managed_source(self):
        real = self.root / 'real'
        real.mkdir()
        alias = self.root / 'alias'
        alias.symlink_to(real, target_is_directory=True)
        system = real / 'system'
        system.mkdir()
        (system / 'managed-settings.json').write_text('{}')
        (real / 'remote-settings.json').write_text('{}')
        (real / 'managed.plist').write_bytes(plistlib.dumps({}))
        for base, cache, plists in (
                (alias / 'system', self.cache, ()),
                (system, alias / 'remote-settings.json', ()),
                (system, self.cache, (alias / 'managed.plist',)),
                (alias / 'missing-system', self.cache, ())):
            with self.subTest(base=base, cache=cache, plists=plists):
                result = read_managed_files(base, cache, plists)
                self.assertTrue(result.uncertain)
                self.assertFalse(check_managed_settings(result, self.workspace)[0])

    def test_external_directory_identity_requires_original_private_empty_directory(self):
        directory = self.root.resolve() / 'isolated'
        directory.mkdir(mode=0o700)
        identity = external_directory_identity(directory)
        self.assertEqual(verified_external_directory(directory, identity), str(directory))
        (directory / 'unexpected').touch()
        with self.assertRaises(ValueError):
            verified_external_directory(directory, identity)
        (directory / 'unexpected').unlink()
        directory.chmod(0o755)
        with self.assertRaises(ValueError):
            verified_external_directory(directory, identity)
        directory.chmod(0o700)
        with patch('core.connectors.policy.os.getuid', return_value=directory.stat().st_uid + 1):
            with self.assertRaises(ValueError):
                verified_external_directory(directory, identity)
        directory.rename(directory.with_name('original'))
        directory.mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            verified_external_directory(directory, identity)
        directory.rmdir()
        directory.symlink_to(directory.with_name('original'), target_is_directory=True)
        with self.assertRaises(ValueError):
            verified_external_directory(directory, identity)

    def test_dropins_and_remote_cache_are_read_and_never_merged_open(self):
        self.base.mkdir()
        (self.base / 'managed-settings.json').write_text('{}')
        dropins = self.base / 'managed-settings.d'
        dropins.mkdir()
        (dropins / '10.json').write_text(json.dumps({'permissions': {'additionalDirectories': ['/secret']}}))
        self.cache.write_text('{}')
        result = read_managed_files(self.base, self.cache)
        self.assertEqual(len(result.documents), 3)
        self.assertIn('额外目录', check_managed_settings(result, self.workspace)[1])

    def test_unverifiable_remote_and_unknown_settings_refuse(self):
        self.assertFalse(self.decision(uncertain=True)[0])
        self.assertFalse(self.decision({'env': {'HOME': '/different'}})[0])
        self.assertFalse(self.decision({'permissions': {'allow': ['Read(//**)']}})[0])
        with patch('core.connectors.policy.read_managed_settings', side_effect=RuntimeError('unavailable')):
            self.assertFalse(external_policy_decision(self.workspace)[0])


if __name__ == '__main__':
    unittest.main()
