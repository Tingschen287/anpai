"""Thread identity and manual quota recovery through real loopback HTTP."""
import asyncio
import http.client
import json
import tempfile
import unittest
from pathlib import Path

from core.api import APIError, LocalService
from core.backend import Backend, ledger
from core.plugin_host import Authorization
from core.store import StoreError


class ThreadLimitsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = ledger(self.root)
        self.addCleanup(lambda: self.store.close())
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.backend = Backend(self.store, self.root)
        self.addCleanup(lambda: self.backend.close())
        self.service = LocalService(self.root, backend=self.backend).start()
        self.addCleanup(lambda: self.service.close())
        self.store.create_bot('bot', 'Bot', {})
        self.ref = self.backend.intake.files.save('synthetic text')
        self.store.put_content(self.ref['sha256'], self.ref['path'], 'local', principals=['local'])
        self.event = self.store.record_event('e', 'synthetic', 'sender', self.ref, 'e', 'external')

    def call(self, path, body, key='request', **headers):
        connection = http.client.HTTPConnection(*self.service.address, timeout=4)
        try:
            connection.request('POST', path, json.dumps(body), {'Authorization': 'Bearer ' + self.service.token,
                'Content-Type': 'application/json', 'Idempotency-Key': key, **headers})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def trip(self):
        self.store.commit_event_quota('e', 'trip', [{'scope': 'global', 'key': '*', 'metric': 'wakeups',
            'period': 'day', 'timezone': 'UTC', 'window_start': '2026-11-10T00:00:00Z', 'maximum': 0, 'amount': 1}])

    def test_http_cannot_inject_into_plugin_thread(self):
        self.store.record_event('trusted', 'synthetic', 'sender', self.ref, 'trusted', 'external',
                                group_id='group', thread_id='conversation')
        thread = self.store.event_thread('trusted')
        body = {'source': 'synthetic', 'sender_id': 'sender', 'raw_ref': self.ref, 'dedupe_key': 'inject'}
        for context in ({'group_id': 'group'}, {'thread_id': 'conversation'},
                        {'group_id': 'group', 'thread_id': 'conversation'}):
            self.assertEqual(self.call('/v1/events', {**body, **context})[0], 403)
        self.assertEqual(len(self.store.event_snapshot()['events']), 2)
        self.assertEqual(self.store.event_thread('trusted'), thread)

    def test_emit_requires_enabled_grant_and_bound_source(self):
        params = {'source': 'synthetic', 'sender_id': 's', 'dedupe_key': 'new', 'raw_text': 'text',
                  'group_id': 'g', 'thread_id': 't'}
        for auth in (Authorization(False, frozenset({'events.emit'}), frozenset({'synthetic'})),
                     Authorization(True, frozenset(), frozenset({'synthetic'})),
                     Authorization(True, frozenset({'events.emit'}), frozenset({'other'}))):
            with self.subTest(auth=auth), self.assertRaises(StoreError) as error:
                asyncio.run(self.backend.m3.emit('fixture', params, auth))
            self.assertEqual(error.exception.code, 'FORBIDDEN')
        self.assertEqual(len(self.store.event_snapshot()['events']), 1)

    def test_reset_denies_sessions_and_audits_every_denial(self):
        self.trip()
        for origin, role in (('human', 'owner'), ('event', 'external')):
            self.store.create_session(origin, 'bot', 'fake', origin, '.')
            token = self.backend.identities.issue(origin, 'bot', role)
            self.assertEqual(self.call('/v1/limits/reset', {'scope': 'global', 'key': '*'},
                                      **{'X-Anpai-Session': token})[0], 403)
        self.assertEqual(self.call('/v1/limits/reset', {'scope': 'global', 'key': '*'},
                                  **{'X-Anpai-Session': 'plugin:fixture'})[0], 403)
        with self.assertRaises(APIError) as error:
            self.backend.handle('post_limits_reset', {}, {}, {'scope': 'global', 'key': '*'},
                                {'X-Anpai-Session': 'plugin:fixture', 'Idempotency-Key': 'plugin-attempt'})
        self.assertEqual(error.exception.code, 'FORBIDDEN')
        audits = self.store._conn.execute("SELECT response FROM idempotency WHERE path='/limits/reset/denied'").fetchall()
        self.assertEqual(len(audits), 4)
        self.assertTrue(all(json.loads(row['response'])['code'] == 'FORBIDDEN' for row in audits))
        self.assertTrue(self.store.list_limits()[0]['tripped'])

    def test_owner_reset_blocks_unrecorded_then_is_idempotent_and_durable(self):
        self.trip()
        body = {'scope': 'global', 'key': '*'}
        self.store.set_event_processing('e', {'stage': 'received', 'status': 'failed', 'reason': 'USAGE_UNRECORDED'})
        self.assertEqual(self.call('/v1/limits/reset', body)[0], 409)
        self.store.set_event_processing('e', {'stage': 'received', 'status': 'pending'})
        first = self.call('/v1/limits/reset', body)
        self.assertEqual(first[0], 200)
        self.assertEqual(self.call('/v1/limits/reset', body), first)
        self.assertFalse(self.store.list_limits()[0]['tripped'])
        audit = json.loads(self.store._conn.execute("SELECT response FROM idempotency WHERE path='/limits/reset'").fetchone()['response'])
        self.assertEqual(audit['principal'], 'local')
        self.assertTrue(audit['before'][0]['tripped'])
        self.assertTrue(audit['reset_at'])
        self.assertTrue(self.store.limits_reset_after('global', '*', self.event['received_at']))
        self.assertFalse(self.store.limits_reset_after('global', '*', audit['reset_at']))
        self.assertFalse(self.store.limits_reset_after('source', 'other', self.event['received_at']))
        with ledger(self.root) as reopened:
            self.assertFalse(reopened.list_limits()[0]['tripped'])
            self.assertEqual(json.loads(reopened._conn.execute("SELECT response FROM idempotency WHERE path='/limits/reset'").fetchone()['response']), audit)
