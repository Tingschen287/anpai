"""Recovery, lifetime and collection of synthetic session identities."""
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend import registry
from core.identity import sessions as identity_store

from core.testing.safe_temp import test_directory


def legacy(path, records):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps({'version': 1, 'sessions': records}, sort_keys=True), encoding='utf-8')
    path.chmod(0o600)


def record(sid, token, bot):
    return {'token': token, 'identity': {'principal': 'session:' + sid, 'role': 'owner',
                                          'session_id': sid, 'bot_id': bot}}


class IdentityLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = ledger(self.root)
        self.addCleanup(self.store.close)

    def backend(self):
        backend = Backend(self.store, self.root)
        self.addCleanup(backend.close)
        return backend

    def create(self, sid, bot='bot'):
        self.store.create_session(sid, bot, 'fake', 'human', 'workspace')

    def test_old_completion_marker_does_not_restore_superseded_http_credentials(self):
        for case in ('conflicting_sources', 'last_sessions_empty'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / 'run' / 'session-identities.json'
                shards = path.with_name(path.name + '.d')
                path.parent.mkdir(mode=0o700)
                shards.mkdir(mode=0o700)
                (shards / 'records').mkdir(mode=0o700)
                (shards / 'sessions').mkdir(mode=0o700)
                item = record('old', 'synthetic-old', 'bot')
                digest = identity_store._key(item['token'])
                identity_store._atomic_write(shards / 'records' / digest, json.dumps(item).encode())
                identity_store._atomic_write(shards / 'sessions' / identity_store._key('old'), digest.encode())
                old_marker = shards / 'migration-complete'
                new_marker = shards / 'migration-complete-v2'
                identity_store._atomic_write(old_marker, b'1')
                backup = path.with_name(path.name + '.bak')
                if case == 'conflicting_sources':
                    legacy(path, {})
                    legacy(backup, {'old': item})
                else:
                    backup.write_text('{"version":1,"sessions":' + json.dumps({'old': item}) +
                                      ',"sessions":{}}', encoding='utf-8')
                    backup.chmod(0o600)
                store = ledger(root)
                try:
                    store.create_bot('bot', 'synthetic', {})
                    store.create_session('old', 'bot', 'fake', 'human', 'workspace')
                    statuses, markers = [], []
                    open_private = identity_store._open_private
                    def checked_open(target):
                        if target == old_marker:
                            raise AssertionError('old completion marker was opened')
                        return open_private(target)
                    for _ in range(2):
                        with patch.object(identity_store, '_open_private', side_effect=checked_open):
                            with self.assertLogs('core.identity.sessions', level='WARNING') \
                                    if case == 'conflicting_sources' else nullcontext() as logs:
                                backend = Backend(store, root).start()
                        if case == 'conflicting_sources':
                            self.assertEqual(len(logs.output), 1)
                            self.assertIn('已忽略旧完成标记', logs.output[0])
                        try:
                            service = LocalService(root, port=0).start()
                            try:
                                service.backend, service.events = backend, backend.events
                                connection = http.client.HTTPConnection(*service.address, timeout=5)
                                try:
                                    connection.request('GET', '/v1/status', headers={
                                        'Authorization': 'Bearer ' + service.token,
                                        'X-Anpai-Session': item['token']})
                                    response = connection.getresponse()
                                    statuses.append(response.status)
                                    response.read()
                                finally:
                                    connection.close()
                                markers.append(new_marker.exists())
                            finally:
                                service.close()
                        finally:
                            backend.close()
                    self.assertEqual(statuses, [403, 403])
                    # A valid single source completes after removing unverified leftovers.
                    self.assertEqual(markers, [case == 'last_sessions_empty'] * 2)
                    self.assertEqual(old_marker.read_bytes(), b'1')
                finally:
                    store.close()

    def test_failed_marker_sync_blocks_collection_until_durable_and_prevents_resurrection(self):
        self.store.create_bot('bot', 'synthetic', {})
        self.create('ended')
        self.store.transition_session('ended', 'ended')
        path = self.root / 'run' / 'session-identities.json'
        item = record('ended', 'synthetic-old', 'bot')
        legacy(path, {'ended': item})
        real_sync = identity_store._sync_dir
        marker = path.with_name(path.name + '.d') / 'migration-complete-v2'
        def failed_marker_sync(directory):
            if Path(directory) == marker.parent and marker.exists():
                raise OSError('simulated marker sync failure')
            real_sync(directory)
        for _ in range(2):
            with patch.object(identity_store, '_sync_dir', side_effect=failed_marker_sync):
                with self.assertLogs('core.identity.sessions', level='WARNING'):
                    backend = self.backend()
                backend._prune_identities()
                self.assertIsNotNone(backend.identities.authenticate(item['token']))
        backend = self.backend()
        backend._prune_identities()
        self.assertIsNone(backend.identities.authenticate(item['token']))
        self.assertIsNone(self.backend().identities.authenticate(item['token']))

    def test_http_backend_is_unavailable_during_startup_recovery(self):
        # Run the real entry point; make an authenticated request inside Backend.start().
        probe = self.root / 'probe.json'
        code = r'''
import http.client, json, runpy, sys
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch
from core.backend import Backend
probe, data_dir = sys.argv[1:]
real_start = Backend.start
def start(backend):
    backend.store.create_bot('synthetic-bot', 'synthetic', {'type': 'worker'})
    backend.store.create_session('synthetic-session', 'synthetic-bot', 'fake', 'human', 'workspace')
    token = backend.identities.issue('synthetic-session', 'synthetic-bot', 'owner')
    address = urlsplit(backend.callback['ANPAI_BASE_URL'])
    bearer = Path(data_dir, 'run', 'token').read_text().strip()
    connection = http.client.HTTPConnection(address.hostname, address.port, timeout=5)
    connection.request('GET', '/v1/status', headers={'Authorization': 'Bearer ' + bearer,
                                                      'X-Anpai-Session': token})
    response = connection.getresponse()
    status = response.status
    response.read()
    connection.close()
    Path(probe).write_text(json.dumps({'status': status, 'port': address.port,
                                       'bearer': bearer, 'session': token}))
    return real_start(backend)
Backend.start = start
sys.argv = ['core.api', '--data-dir', data_dir, '--workspace', data_dir, '--port', '0',
            '--runtime-dir', str(Path(data_dir, 'run')),
            '--claude-command', str(Path(data_dir, 'no-claude'))]
with patch('core.connectors.wiring._search_directories', return_value=()):
    runpy.run_module('core.api', run_name='__main__')
'''
        env = {'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(self.root),
               'TMPDIR': test_directory('/private/tmp'), 'PYTHONDONTWRITEBYTECODE': '1'}
        process = subprocess.Popen([sys.executable, '-c', code, str(probe), str(self.root / 'service')],
                                   env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 15
            while not probe.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(.02)
            if not probe.exists() and process.poll() is not None:
                self.fail('service did not reach the startup probe: ' + process.stderr.read())
            self.assertTrue(probe.exists(), 'service did not reach the startup probe')
            data = json.loads(probe.read_text())
            self.assertEqual(data['status'], 403)
            status = None
            while time.monotonic() < deadline:
                conn = http.client.HTTPConnection('127.0.0.1', data['port'], timeout=2)
                try:
                    conn.request('GET', '/v1/status', headers={'Authorization': 'Bearer ' + data['bearer'],
                                                               'X-Anpai-Session': data['session']})
                    response = conn.getresponse()
                    status = response.status
                    response.read()
                finally:
                    conn.close()
                if status == 200:
                    break
                time.sleep(.02)
            self.assertEqual(status, 200)
        finally:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=10)

    def test_ended_sessions_with_unstopped_turns_are_retained(self):
        self.store.create_bot('bot', 'synthetic', {})
        backend = self.backend()
        for state in ('running', 'cancel_pending', 'unknown', 'succeeded'):
            self.create(state)
            self.store.register_input_resource('resource-' + state, 'fake', 'native-' + state)
            self.store.link_session_resource(state, 'resource-' + state)
            self.store.create_turn('turn-' + state, state)
            if state != 'running':
                self.store.transition_turn('turn-' + state, state)
            backend.identities.issue(state, 'bot', 'owner')
            self.store.transition_session(state, 'ended')
        backend._prune_identities()
        for state in ('running', 'cancel_pending', 'unknown'):
            self.assertIsNotNone(backend.identities.token(state), state)
        self.assertIsNone(backend.identities.token('succeeded'))
        self.store.add_turn_stop_evidence('turn-unknown', 'execution_stopped',
                                          {'path': 'synthetic/stop', 'sha256': '0' * 64})
        backend._prune_identities()
        self.assertIsNone(backend.identities.token('unknown'))

    def test_idempotency_expiry_uses_full_precision_and_timezone(self):
        now = datetime(2030, 1, 1, 0, 0, 0, 123000, tzinfo=timezone.utc)
        self.store.create_bot('bot', 'synthetic', {})
        backend = self.backend()
        for sid, expiry in (('future', (now + timedelta(microseconds=100)).isoformat()),
                            ('past', (now - timedelta(microseconds=100)).isoformat()),
                            ('offset', (now + timedelta(microseconds=100)).astimezone(timezone(timedelta(hours=8))).isoformat()),
                            ('nanosecond', '2030-01-01T00:00:00.1230001Z'),
                            ('invalid', 'not-a-time')):
            self.create(sid)
            backend.identities.issue(sid, 'bot', 'owner')
            self.store.execute_idempotent('session:' + sid, 'POST', '/test', 'key', {},
                                          lambda: (201, {}), expires_at=expiry)
            self.store.transition_session(sid, 'ended')
        with patch.object(registry, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = now
            backend._prune_identities()
        self.assertIsNotNone(backend.identities.token('future'))
        self.assertIsNotNone(backend.identities.token('offset'))
        self.assertIsNotNone(backend.identities.token('nanosecond'))
        self.assertIsNotNone(backend.identities.token('invalid'))
        self.assertIsNone(backend.identities.token('past'))

    def test_collection_operational_error_warns_and_startup_continues(self):
        self.store.create_bot('bot', 'synthetic', {})
        self.create('ended')
        backend = self.backend()
        token = backend.identities.issue('ended', 'bot', 'owner')
        self.store.transition_session('ended', 'ended')
        original = registry.rows
        def query(store, sql, *args):
            if 'idempotency' in sql or 'session_turns' in sql:
                raise sqlite3.OperationalError('synthetic query failure')
            return original(store, sql, *args)
        with patch.object(registry, 'rows', side_effect=query):
            with self.assertLogs('core.backend.registry', level='WARNING') as logs:
                backend.start()
        self.assertIsNotNone(backend.identities.authenticate(token))
        self.assertFalse(any('synthetic query failure' in line for line in logs.output))

    def test_service_starts_with_five_mib_legacy_and_all_identities(self):
        service = LocalService(self.root, port=0).start()
        self.addCleanup(service.close)
        bot = 'synthetic-bot-' + 'x' * 11000
        self.store.create_bot(bot, 'synthetic', {})
        records = {}
        with self.store._write():
            for i in range(500):
                sid = f'session-{i}'
                self.create(sid, bot)
                records[sid] = record(sid, f'synthetic-token-{i}', bot)
        path = self.root / 'run' / 'session-identities.json'
        legacy(path, records)
        self.assertGreater(path.stat().st_size, 5 * 1024 * 1024)
        backend = self.backend().start()
        service.backend, service.events = backend, backend.events
        connection = http.client.HTTPConnection(*service.address, timeout=5)
        self.addCleanup(connection.close)
        connection.request('GET', '/v1/status', headers={'Authorization': 'Bearer ' + service.token})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        response.read()
        self.assertTrue(all(backend.authenticate_session(item['token']) == item['identity']
                            for item in records.values()))
        self.assertTrue(backend.identities.backup.is_file())

    def test_ended_and_rolled_back_sessions_are_collected_unknown_is_retained(self):
        self.store.create_bot('bot', 'synthetic', {})
        backend = self.backend()
        for sid in ('active', 'unknown', 'ended'):
            self.create(sid)
        active = backend.identities.issue('active', 'bot', 'owner')
        unknown = backend.identities.issue('unknown', 'bot', 'owner')
        ended = backend.identities.issue('ended', 'bot', 'owner')
        orphan = backend.identities.issue('rolled-back', 'bot', 'owner')
        self.store.transition_session('unknown', 'unknown')
        self.store.transition_session('ended', 'ended')
        backend._prune_identities()
        self.assertTrue(backend.identities.authenticate(active) is not None)
        self.assertTrue(backend.identities.authenticate(unknown) is not None)
        self.assertIsNone(backend.identities.authenticate(ended))
        self.assertIsNone(backend.identities.authenticate(orphan))
        reopened = type(backend.identities)(backend.identities.path)
        self.assertTrue(reopened.authenticate(active) is not None)
        self.assertTrue(reopened.authenticate(unknown) is not None)
        self.assertIsNone(reopened.authenticate(ended))

    def test_ended_identity_is_kept_during_ledger_idempotency_window(self):
        self.store.create_bot('bot', 'synthetic', {})
        backend = self.backend()
        for sid, expiry in (('retained', '9999-12-31T23:59:59Z'),
                            ('expired', '2000-01-01T00:00:00Z')):
            self.create(sid)
            backend.identities.issue(sid, 'bot', 'owner')
            self.store.execute_idempotent('session:' + sid, 'POST', '/test', 'key', {},
                                          lambda: (201, {'ok': True}), expires_at=expiry)
            self.store.transition_session(sid, 'ended')
        backend._prune_identities()
        self.assertIsNotNone(backend.identities.token('retained'))
        self.assertIsNone(backend.identities.token('expired'))
        result = self.store.execute_idempotent('session:retained', 'POST', '/test', 'key', {},
                                               lambda: self.fail('must replay the existing receipt'))
        self.assertEqual(result, (201, {'ok': True}))

    def test_thousands_of_ended_sessions_leave_bounded_identity_storage(self):
        self.store.create_bot('bot', 'synthetic', {})
        backend = self.backend()
        peak = 0
        for i in range(2200):
            sid = f'session-{i}'
            self.create(sid)
            backend.identities.issue(sid, 'bot', 'owner')
            self.store.transition_session(sid, 'ended')
            if i % 50 == 49:
                size = sum(p.stat().st_size for p in backend.identities.directory.rglob('*') if p.is_file())
                peak = max(peak, size)
                backend._prune_identities()
        self.assertLess(peak, 50000)
        self.assertEqual(len(list(backend.identities.entries())), 0)
        self.assertEqual(sum(p.stat().st_size for p in backend.identities.directory.rglob('*') if p.is_file()), 1)

    def test_background_collection_removes_ended_session(self):
        self.store.create_bot('bot', 'synthetic', {})
        backend = self.backend().start()
        self.create('ended')
        token = backend.identities.issue('ended', 'bot', 'owner')
        self.store.transition_session('ended', 'ended')
        deadline = time.monotonic() + 8
        while backend.identities.token('ended') is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNone(backend.identities.authenticate(token))

    def test_collection_waits_for_session_transaction_to_commit(self):
        self.store.create_bot('bot', 'synthetic', {})
        backend = self.backend()
        entered = threading.Event()
        original_entries = backend.identities.entries
        def entries():
            for item in original_entries():
                entered.set()
                yield item
        backend.identities.entries = entries
        with self.store._write():
            self.create('pending')
            token = backend.identities.issue('pending', 'bot', 'owner')
            collector = threading.Thread(target=backend._prune_identities)
            collector.start()
            self.assertTrue(entered.wait(2))
            self.assertTrue(collector.is_alive())
        collector.join(timeout=5)
        self.assertFalse(collector.is_alive())
        self.assertTrue(backend.identities.authenticate(token) is not None)


if __name__ == '__main__':
    unittest.main()
