"""Thread identity and manual quota recovery through real loopback HTTP."""
import asyncio
import http.client
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.api import APIError, LocalService
from core.backend import Backend, ledger
from core.limits import Quota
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
        self.store.record_event('e', 'synthetic', 'sender', self.ref, 'e', 'external')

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

    def test_owner_global_reset_after_reboot_preserves_unnamed_daily_keys(self):
        now = datetime(2026, 11, 11, 23, 59, tzinfo=timezone.utc)
        tick = 0
        limits = {
            'bot': {'tokens': 1, 'runs': 1}, 'source': {'wakeups': 1},
            'thread': {'turns': 8, 'hops': 8}, 'global': {'tokens': 10, 'runs': 10, 'wakeups': 10},
        }
        quota = Quota(self.store, limits, clock=lambda: now, elapsed=lambda: tick)
        self.backend.quota = quota
        prior_thread = now - timedelta(hours=1)

        def admit(name, bot='bot', source='synthetic'):
            self.store.record_event(name, source, 'sender', self.ref, name, 'external')
            return quota.admit_event_route(name, 'wake', 'wake', bot=bot, thread=name,
                thread_started_at=prior_thread,
                amounts={'tokens': 1, 'runs': 1, 'wakeups': 1, 'turns': 1, 'hops': 1})

        def reset(scope, key, attempt='first'):
            return self.call('/v1/limits/reset', {'scope': scope, 'key': key}, key=f'{scope}-{key}-{attempt}')[0]

        with patch('core.store._clock.boot_id', return_value='old-boot'):
            self.assertTrue(admit('paid')['quota']['accepted'])
            self.assertTrue(admit('paid-dormant', 'dormant', 'other-source')['quota']['accepted'])
            before = self.store.list_limits()
            self.assertFalse(any(b['tripped'] for b in before))
            now += timedelta(minutes=2)
            self.assertEqual(reset('global', '*', 'same-boot-jump'), 409)
            self.assertEqual(self.store.list_limits(), before)
            self.trip()
            self.assertTrue(quota.global_tripped())
        with patch('core.store._clock.boot_id', return_value='new-boot'):
            tick = 1
            self.assertFalse(admit('still-tripped')['quota']['accepted'])
            self.store.set_event_processing('e', {'stage': 'received', 'status': 'failed', 'reason': 'USAGE_UNRECORDED'})
            self.assertEqual(reset('global', '*', 'unknown'), 409)
            self.store.set_event_processing('e', {'stage': 'received', 'status': 'pending'})
            self.assertEqual(reset('global', '*'), 200)
            reference = quota._check().reference(quota._day_ref)
            self.assertFalse(quota.global_tripped())
            self.assertTrue(self.store.limits_reset_after_admission('paid', {('global', '*')}))
            self.assertTrue(admit('global-only')['quota']['accepted'])
            self.assertTrue(admit('dormant-after-global-reset', 'dormant', 'other-source')['quota']['accepted'])
            self.assertEqual(reference, (now, None))
            now -= timedelta(days=1)
            self.assertFalse(admit('post-reset-wall-rollback')['quota']['accepted'])
            now += timedelta(days=1)
            self.assertEqual(admit('budget-spent')['event']['processing']['reason'], 'quota limit reached')
            self.assertEqual(sum(b['used'] for b in self.store.list_limits()
                                 if b['scope'] == 'source' and b['key'] == 'synthetic'), 2)
            self.assertEqual(sum(b['used'] for b in self.store.list_limits()
                                 if b['scope'] == 'source' and b['key'] == 'other-source'), 2)

    def test_owner_global_reset_after_reboot_rejects_rolled_back_wall(self):
        accepted_at = datetime(2026, 11, 12, 0, 2, tzinfo=timezone.utc)
        now = accepted_at
        quota = Quota(self.store, {
            'bot': {'tokens': 1, 'runs': 1}, 'source': {'wakeups': 2},
            'thread': {'turns': 1, 'hops': 1}, 'global': {'tokens': 1, 'runs': 1, 'wakeups': 2},
        }, clock=lambda: now, elapsed=lambda: 0)
        self.backend.quota = quota

        def admit(name):
            self.store.record_event(name, 'synthetic', 'sender', self.ref, name, 'external')
            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread=name,
                thread_started_at=accepted_at - timedelta(hours=1),
                amounts={'tokens': 0, 'runs': 0, 'wakeups': 1, 'turns': 0, 'hops': 0})

        with patch('core.store._clock.boot_id', return_value='old-boot'):
            self.assertTrue(admit('paid-before-rollback')['quota']['accepted'])
            self.trip()
            self.assertTrue(quota.global_tripped())
        with patch('core.store._clock.boot_id', return_value='new-boot'):
            now -= timedelta(minutes=1)
            self.assertEqual(self.call('/v1/limits/reset', {'scope': 'global', 'key': '*'})[0], 200)
            self.assertFalse(quota.global_tripped())
            self.assertEqual(quota._check().reference(quota._day_ref), (None, None))
            refused = admit('after-rollback')
            self.assertFalse(refused['quota']['accepted'])
            self.assertEqual(refused['event']['processing']['reason'], 'quota window cannot be verified')
            now = accepted_at
            self.assertTrue(admit('wall-caught-up')['quota']['accepted'])

    def test_owner_reset_blocks_unrecorded_then_is_idempotent_and_durable(self):
        quota = Quota(self.store, {
            'bot': {'tokens': 2, 'runs': 2}, 'source': {'wakeups': 2},
            'thread': {'turns': 2, 'hops': 2}, 'global': {'tokens': 2, 'runs': 2, 'wakeups': 2},
        })
        self.backend.quota = quota
        at = datetime(2026, 11, 11, tzinfo=timezone.utc)

        def admit(event_id):
            self.store.record_event(event_id, 'synthetic', 'sender', self.ref, event_id, 'external')
            result = quota.admit_event_route(event_id, 'wake', 'wake', bot='bot', thread=event_id,
                                             thread_started_at=at, at=at,
                                             amounts={'tokens': 0, 'runs': 0, 'wakeups': 1, 'turns': 1, 'hops': 1})
            self.assertTrue(result['quota']['accepted'])

        admit('before')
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
        admit('after')
        self.assertTrue(self.store.limits_reset_after_admission('before', {('global', '*')}))
        self.assertFalse(self.store.limits_reset_after_admission('after', {('global', '*')}))
        self.assertFalse(self.store.limits_reset_after_admission('before', {('source', 'synthetic')}))
        with ledger(self.root) as reopened:
            self.assertFalse(reopened.list_limits()[0]['tripped'])
            self.assertEqual(json.loads(reopened._conn.execute("SELECT response FROM idempotency WHERE path='/limits/reset'").fetchone()['response']), audit)
