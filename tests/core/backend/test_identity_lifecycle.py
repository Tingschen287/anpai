"""Recovery, lifetime and collection of synthetic session identities."""
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from core.api import LocalService
from core.backend import Backend, ledger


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
        self.assertEqual(sum(p.stat().st_size for p in backend.identities.directory.rglob('*') if p.is_file()), 0)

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
