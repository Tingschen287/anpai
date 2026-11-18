import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.identity import SessionIdentities
from core.identity import sessions as identity_store


def record(sid, token, bot='bot'):
    return {'token': token, 'identity': {'principal': 'session:' + sid, 'role': 'owner',
                                          'session_id': sid, 'bot_id': bot}}


def legacy(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'version': 1, 'sessions': records}, sort_keys=True), encoding='utf-8')
    path.chmod(0o600)


class SessionIdentityTests(unittest.TestCase):
    def test_issue_record_and_token_survive_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'run' / 'session-identities.json'
            first = SessionIdentities(path)
            token = first.issue('session-1', 'bot-1', 'external')
            self.assertTrue(first.issue('session-1', 'bot-1', 'external') == token)
            files = [p for p in first.directory.rglob('*') if p.is_file()]
            self.assertTrue(files)
            self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files))
            second = SessionIdentities(path)
            self.assertTrue(second.token('session-1') == token)
            self.assertTrue(second.authenticate(token) == {
                'principal': 'session:session-1', 'role': 'external',
                'session_id': 'session-1', 'bot_id': 'bot-1'})
            self.assertIsNone(second.authenticate('not-the-token'))

    def test_oversized_issued_record_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'run' / 'session-identities.json'
            identities = SessionIdentities(path)
            bot_id = 'synthetic-' + 'x' * (5 * 1024 * 1024)
            token = identities.issue('session-large', bot_id, 'owner')
            self.assertGreater(sum(p.stat().st_size for p in Path(directory).rglob('*')
                                   if p.is_file()), 4 * 1024 * 1024)
            reopened = SessionIdentities(path)
            self.assertTrue(reopened.token('session-large') == token)
            self.assertTrue(reopened.authenticate(token)['bot_id'] == bot_id)

    def test_five_mib_legacy_file_migrates_all_records_and_keeps_private_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'run' / 'session-identities.json'
            records = {f'session-{i}': record(f'session-{i}', f'synthetic-{i}', 'x' * 11000)
                       for i in range(500)}
            legacy(path, records)
            self.assertGreater(path.stat().st_size, 5 * 1024 * 1024)
            expected_hash = hashlib.sha256(path.read_bytes()).digest()
            first = SessionIdentities(path)
            self.assertTrue(first.marker.is_file())
            self.assertTrue(hashlib.sha256(first.backup.read_bytes()).digest() == expected_hash)
            self.assertEqual(stat.S_IMODE(first.backup.stat().st_mode), 0o600)
            self.assertTrue(all(first.token(sid) == item['token'] for sid, item in records.items()))
            second = SessionIdentities(path)
            self.assertTrue(all(second.authenticate(item['token']) == item['identity']
                                for item in records.values()))
            self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o600
                                for p in first.directory.rglob('*') if p.is_file()))

    def test_bad_and_truncated_legacy_records_are_isolated_and_warning_is_sanitized(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'identities.json'
            one, two = record('one', 'synthetic-secret-one'), record('two', 'synthetic-secret-two')
            prefix = '{"version":1,"sessions":{' + ','.join([
                json.dumps('one') + ':' + json.dumps(one),
                json.dumps('bad') + ':' + json.dumps({'token': 'synthetic-secret-bad'}),
                json.dumps('two') + ':' + json.dumps(two),
            ]) + ',"truncated":{"token":"synthetic-secret-truncated'
            path.write_text(prefix, encoding='utf-8')
            path.chmod(0o600)
            with self.assertLogs('core.identity.sessions', level='WARNING') as logs:
                identities = SessionIdentities(path)
            self.assertTrue(identities.authenticate(one['token']) == one['identity'])
            self.assertTrue(identities.authenticate(two['token']) == two['identity'])
            self.assertIsNone(identities.authenticate('synthetic-secret-bad'))
            self.assertFalse(any('synthetic-secret' in message for message in logs.output))
            self.assertTrue(identities.backup.is_file())

    def test_syntactically_bad_legacy_record_does_not_hide_the_next_one(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'identities.json'
            first = record('first', 'synthetic-first')
            last = record('last', 'synthetic-last')
            raw = ('{"version":1,"sessions":{"first":' + json.dumps(first) +
                   ',"broken":{"token": ???},"last":' + json.dumps(last) + '}}')
            path.write_text(raw, encoding='utf-8')
            path.chmod(0o600)
            with self.assertLogs('core.identity.sessions', level='WARNING') as logs:
                identities = SessionIdentities(path)
            self.assertTrue(identities.authenticate(first['token']) == first['identity'])
            self.assertTrue(identities.authenticate(last['token']) == last['identity'])
            self.assertFalse(any('synthetic-' in message for message in logs.output))

    def test_invalid_unicode_credential_does_not_escape_in_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            identities = SessionIdentities(Path(directory) / 'identities.json')
            malformed = 'synthetic-private-' + chr(0xD800)
            self.assertIsNone(identities.authenticate(malformed))
            self.assertIsNone(identities.token(malformed))
            with self.assertRaises(ValueError) as caught:
                identities.issue('session', malformed, 'owner')
            self.assertFalse('synthetic-private' in str(caught.exception))

    def test_truncated_utf8_and_missing_closing_braces_keep_complete_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good = record('good', 'synthetic-good')
            for number, suffix in enumerate((',"broken":{"token":"'.encode() + bytes([0xe4, 0xb8]), b'')):
                with self.subTest(case=number):
                    path = root / f'identities-{number}.json'
                    raw = ('{"version":1,"sessions":{"good":' + json.dumps(good)).encode() + suffix
                    path.write_bytes(raw)
                    path.chmod(0o600)
                    with self.assertLogs('core.identity.sessions', level='WARNING'):
                        identities = SessionIdentities(path)
                    self.assertTrue(identities.authenticate(good['token']) == good['identity'])

    def test_bad_shard_does_not_block_other_records(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'identities.json'
            first = SessionIdentities(path)
            good = first.issue('good', 'bot', 'owner')
            bad = first.issue('bad', 'bot', 'owner')
            (first.records / identity_store._key(bad)).write_text('{', encoding='utf-8')
            second = SessionIdentities(path)
            with self.assertLogs('core.identity.sessions', level='WARNING') as logs:
                self.assertIsNone(second.authenticate(bad))
            self.assertTrue(second.authenticate(good)['session_id'] == 'good')
            self.assertFalse(any(bad in message or good in message for message in logs.output))

    def test_unsafe_or_invalid_legacy_file_warns_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'identities.json'
            legacy(path, {'one': record('one', 'synthetic-secret')})
            path.chmod(0o644)
            with self.assertLogs('core.identity.sessions', level='WARNING') as logs:
                first = SessionIdentities(path)
            self.assertIsNone(first.authenticate('synthetic-secret'))
            self.assertFalse(any('synthetic-secret' in message for message in logs.output))
            path.chmod(0o600)
            path.write_text('{"version":1,"sessions":[]}', encoding='utf-8')
            with self.assertLogs('core.identity.sessions', level='WARNING'):
                second = SessionIdentities(path)
            self.assertIsNone(second.token('one'))

    def test_unsupported_legacy_version_never_issues_an_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'identities.json'
            for version in (2, True, 1.0):
                with self.subTest(version=version):
                    other = path.with_name('identities-' + str(version) + '.json')
                    other.write_text(json.dumps({'version': version,
                        'sessions': {'one': record('one', 'synthetic-token')}}), encoding='utf-8')
                    other.chmod(0o600)
                    with self.assertLogs('core.identity.sessions', level='WARNING'):
                        identities = SessionIdentities(other)
                    self.assertIsNone(identities.authenticate('synthetic-token'))

    def test_migration_restarts_after_each_interrupted_publication(self):
        class SimulatedCrash(BaseException):
            pass
        real_write = identity_store._atomic_write
        for crash_at in range(7):
            with self.subTest(crash_at=crash_at), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'identities.json'
                records = {f's{i}': record(f's{i}', f'synthetic-{i}') for i in range(3)}
                legacy(path, records)
                calls = []
                def interrupted(target, data):
                    if len(calls) == crash_at:
                        raise SimulatedCrash()
                    calls.append(target)
                    return real_write(target, data)
                with patch.object(identity_store, '_atomic_write', side_effect=interrupted):
                    with self.assertRaises(SimulatedCrash):
                        SessionIdentities(path)
                recovered = SessionIdentities(path)
                self.assertTrue(recovered.backup.is_file())
                self.assertTrue(all(recovered.token(sid) == item['token'] for sid, item in records.items()))
                self.assertTrue(all(recovered.authenticate(item['token']) == item['identity']
                                    for item in records.values()))
                again = SessionIdentities(path)
                self.assertTrue(all(again.token(sid) == item['token'] for sid, item in records.items()))

    def test_migration_write_error_does_not_publish_completion_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'identities.json'
            records = {'one': record('one', 'synthetic-one'), 'two': record('two', 'synthetic-two')}
            legacy(path, records)
            real_write, failures = identity_store._atomic_write, []
            def interrupted(target, data):
                if not failures:
                    failures.append(True)
                    raise ValueError('synthetic failure')
                return real_write(target, data)
            with patch.object(identity_store, '_atomic_write', side_effect=interrupted):
                with self.assertLogs('core.identity.sessions', level='WARNING'):
                    partial = SessionIdentities(path)
            self.assertFalse(partial.marker.exists())
            recovered = SessionIdentities(path)
            self.assertTrue(all(recovered.token(sid) == item['token'] for sid, item in records.items()))

    def test_migration_replay_syncs_existing_shards_before_completion(self):
        for interrupted_dir in ('records', 'sessions'):
            with self.subTest(interrupted_dir=interrupted_dir), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'identities.json'
                legacy(path, {'one': record('one', 'synthetic-token')})
                real_sync = identity_store._sync_dir
                failed = []

                def interrupted(target):
                    if Path(target).name == interrupted_dir and not failed:
                        failed.append(True)
                        raise OSError('simulated interruption')
                    real_sync(target)

                with patch.object(identity_store, '_sync_dir', side_effect=interrupted):
                    with self.assertLogs('core.identity.sessions', level='WARNING'):
                        partial = SessionIdentities(path)
                self.assertTrue(failed)
                self.assertFalse(partial.marker.exists())
                events = []
                real_write = identity_store._atomic_write

                def sync(target):
                    events.append(('sync', Path(target).name))
                    real_sync(target)

                def write(target, data):
                    if Path(target).name == 'migration-complete':
                        events.append(('marker', 'begin'))
                    real_write(target, data)

                with patch.object(identity_store, '_sync_dir', side_effect=sync), \
                        patch.object(identity_store, '_atomic_write', side_effect=write):
                    recovered = SessionIdentities(path)
                self.assertTrue(recovered.marker.is_file())
                self.assertLess(events.index(('sync', 'records')), events.index(('marker', 'begin')))
                self.assertLess(events.index(('sync', 'sessions')), events.index(('marker', 'begin')))
                self.assertIsNotNone(recovered.token('one'))

    def test_directory_entries_are_synced_before_publishing_each_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identities = SessionIdentities(root / 'run' / 'identities.json')
            events = []
            real_sync, real_replace = identity_store._sync_dir, os.replace
            def sync(path):
                events.append(('sync', Path(path).relative_to(root).as_posix()))
                real_sync(path)
            def replace(source, target):
                events.append(('replace', Path(target).parent.name))
                real_replace(source, target)
            with patch.object(identity_store, '_sync_dir', side_effect=sync), patch.object(os, 'replace', side_effect=replace):
                identities.issue('session', 'bot', 'owner')
                events.append(('ledger', 'commit'))
            self.assertLess(events.index(('sync', '.')), events.index(('replace', 'records')))
            self.assertLess(events.index(('sync', 'run')), events.index(('replace', 'records')))
            self.assertLess(events.index(('sync', 'run/identities.json.d')), events.index(('replace', 'records')))
            self.assertLess(events.index(('replace', 'records')), events.index(('replace', 'sessions')))
            self.assertLess(events.index(('sync', 'run/identities.json.d/sessions')), events.index(('ledger', 'commit')))


if __name__ == '__main__':
    unittest.main()
