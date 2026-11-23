import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.limits import Quota, load_config
from core.store import Store, StoreError


NOW = datetime(2026, 3, 8, 6, 59, tzinfo=timezone.utc)
USAGE = {'tokens': 1, 'runs': 1, 'wakeups': 1, 'turns': 1, 'hops': 1}
LIMITS = {'bot': {'tokens': 50, 'runs': 50}, 'source': {'wakeups': 50},
          'thread': {'turns': 50, 'hops': 8}, 'global': {'tokens': 50, 'runs': 50, 'wakeups': 50}}


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'db'
        self.store = Store(self.db)
        self.ref = {'path': 'content/e', 'sha256': hashlib.sha256(b'filtered').hexdigest()}
        self.store.put_content(self.ref['sha256'], self.ref['path'], 'owner')
        self.now = NOW

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def event(self, event_id):
        self.store.record_event(event_id, 'synthetic', 'sender', self.ref, event_id, 'external')

    def quota(self, store=None, limits=LIMITS, probe=None):
        return Quota(store or self.store, limits, tz='America/New_York', clock=lambda: self.now, probe=probe)

    def admit(self, quota, event_id, *, at=None, usage=USAGE, automatic=True):
        return quota.admit_event_route(event_id, 'wake', 'wake', bot='bot', thread='thread',
            thread_started_at=NOW - timedelta(days=1), amounts=usage, at=at, automatic=automatic)

    def test_startup_file_defaults_validation_and_restart(self):
        path = self.db.parent / 'limits.json'
        self.assertEqual(load_config(path), {})
        for bad in ('{', '[]', '{"limits":null}', '{"limits":{"bot":{"runs":true}}}',
                    '{"limits":{"bot":{"runs":-1}}}', '{"timezone":"not/a/zone"}',
                    '{"limits":{"bot":{"runs":1,"runs":2}}}'):
            path.write_text(bad)
            with self.assertRaisesRegex(ValueError, 'invalid limits.json'):
                load_config(path)
        import json
        from core.backend import Backend
        path.write_text(json.dumps({'limits': LIMITS}))
        backend = Backend(self.store, path.parent)
        self.assertEqual(backend.quota.limits['source', 'wakeups'], 50)
        path.write_text('{"limits":{"source":{"wakeups":3}}}')
        self.assertEqual(backend.quota.limits['source', 'wakeups'], 50)
        backend.close()
        restarted = Backend(self.store, path.parent)
        self.assertEqual(restarted.quota.limits['source', 'wakeups'], 3)
        restarted.close()
        path.write_text('broken-private-value')
        result = subprocess.run([sys.executable, '-m', 'core.api', '--data-dir', str(path.parent)],
                                capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('invalid limits.json', result.stderr)
        self.assertNotIn('broken-private-value', result.stderr)

    def test_default_configuration_stops_automatic_wakeup_but_not_human(self):
        self.event('auto')
        self.event('human')
        quota = self.quota(limits={})
        denied = self.admit(quota, 'auto')
        self.assertFalse(denied['quota']['accepted'])
        self.assertEqual(denied['event']['processing']['status'], 'limited')
        before = quota.status()['limits']
        self.assertTrue(self.admit(quota, 'human', automatic=False)['quota']['accepted'])
        self.assertEqual(quota.status()['limits'], before)

    def test_each_scope_and_metric_stops_work_at_its_own_boundary(self):
        for scope, metrics in LIMITS.items():
            for metric in metrics:
                with self.subTest(scope=scope, metric=metric), tempfile.TemporaryDirectory() as tmp:
                    with Store(Path(tmp) / 'db') as store:
                        store.put_content(self.ref['sha256'], self.ref['path'], 'owner')
                        for name in ('first', 'second'):
                            store.record_event(name, 'synthetic', 'sender', self.ref, name, 'external')
                        limits = {s: dict(v) for s, v in LIMITS.items()}
                        limits[scope][metric] = 1
                        quota = self.quota(store, limits)
                        self.assertTrue(self.admit(quota, 'first')['quota']['accepted'])
                        result = self.admit(quota, 'second')
                        self.assertFalse(result['quota']['accepted'])
                        bucket = next(b for b in quota.status()['limits'] if b['scope'] == scope and b['metric'] == metric)
                        self.assertEqual((bucket['used'], bucket['tripped']), (1, True))
                        self.assertIsNone(result['event']['route'])

    def test_concurrent_last_slot_and_replay_after_reopen(self):
        for i in range(20):
            self.event(str(i))
        limits = {s: dict(v) for s, v in LIMITS.items()}
        limits['source']['wakeups'] = 1
        barrier = threading.Barrier(20)
        def attempt(i):
            with Store(self.db) as store:
                quota = self.quota(store, limits)
                barrier.wait(timeout=30)
                return self.admit(quota, str(i), at=NOW)
        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(attempt, range(20)))
        winners = [i for i, r in enumerate(results) if r['quota']['accepted']]
        self.assertEqual(len(winners), 1)
        self.store.close()
        self.store = Store(self.db)
        replay = self.admit(self.quota(limits=limits), str(winners[0]), at=NOW)
        self.assertTrue(replay['quota']['accepted'])
        bucket = next(b for b in self.store.list_limits() if b['scope'] == 'source')
        self.assertEqual(bucket['used'], 1)
        self.assertEqual(sum(self.store.get_event(str(i))['route'] == 'wake' for i in range(20)), 1)

    def test_local_midnight_dst_and_thread_lifetime(self):
        before = datetime(2026, 3, 8, 4, 59, tzinfo=timezone.utc)
        after = datetime(2026, 3, 8, 5, 1, tzinfo=timezone.utc)
        self.event('first')
        self.event('second')
        quota = self.quota()
        self.assertTrue(self.admit(quota, 'first', at=before)['quota']['accepted'])
        self.assertTrue(self.admit(quota, 'second', at=after)['quota']['accepted'])
        rows = quota.status()['limits']
        self.assertEqual({r['window_start'] for r in rows if r['scope'] == 'bot'},
                         {'2026-03-07T05:00:00Z', '2026-03-08T05:00:00Z'})
        self.assertEqual({r['used'] for r in rows if r['scope'] == 'thread'}, {2})
        tomorrow = quota.buckets(bot='bot', source='synthetic', thread='thread',
            thread_started_at=NOW - timedelta(days=1), amounts=USAGE,
            at=datetime(2026, 3, 9, 4, 1, tzinfo=timezone.utc))
        self.assertEqual(next(r['window_start'] for r in tomorrow if r['scope'] == 'bot'), '2026-03-09T04:00:00Z')
        self.assertEqual(next(r['window_start'] for r in tomorrow if r['scope'] == 'thread'), '2026-03-07T06:59:00Z')

    def test_known_reset_after_rollback_invalidates_old_reservation(self):
        received = datetime(2026, 3, 8, 12, 1, tzinfo=timezone.utc)
        self.now = received
        for name, at in (('thread-seed', NOW), ('pending', received), ('trip', received)):
            self.store.record_event(name, 'synthetic', 'sender', self.ref, name, 'external',
                                    received_at=at.isoformat(), thread_id='source-thread')
        thread, started = self.store.event_thread('pending')
        started = datetime.fromisoformat(started.replace('Z', '+00:00'))
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['source']['wakeups'] = 1
        quota = self.quota(limits=limits)

        def admit(name, charge_id='wake'):
            return quota.admit_event_route(name, charge_id, 'wake', bot='bot', thread=thread,
                                           thread_started_at=started, amounts=USAGE)

        reservation = admit('pending')
        self.assertTrue(reservation['quota']['accepted'])
        self.assertFalse(admit('trip')['quota']['accepted'])
        self.now = received - timedelta(minutes=1)
        with patch('core.store.sqlite._now', return_value=self.now.isoformat()):
            self.store.reset_limits('source', 'synthetic', {'wakeups': 1}, 'owner')
        self.store.close()
        self.store = Store(self.db)
        quota = self.quota(limits=limits)
        # A replay under a new charge key does not create a new reservation.
        self.assertTrue(admit('pending', 'replay')['quota']['accepted'])
        event = self.store.get_event('pending')
        self.assertIsNone(quota.queued_snapshot(event, 'bot', reservation))

    def test_known_expired_lease_cannot_revive_after_clock_rollback(self):
        self.store.create_bot('lease-bot', 'lease-bot', {})
        self.store.create_session('lease-session', 'lease-bot', 'fake', 'human', '/work')
        self.store.register_input_resource('resource', 'fake', 'native')
        self.store.link_session_resource('lease-session', 'resource')
        before, expiry, after = ('2026-11-10T00:00:00Z', '2026-11-10T00:00:01Z',
                                 '2026-11-10T00:00:02Z')
        with patch('core.store.sqlite._now', return_value=before):
            lease = self.store.acquire_lease('resource', 'owner', 'window', expiry)

        def can_write(at, handle=lease):
            return self.store.lease_status('lease-session', lease_id=handle['lease_id'],
                                           generation=handle['generation'], now=at)['can_write']

        self.assertTrue(can_write(before))
        self.assertFalse(can_write(after))
        self.store.close()
        self.store = Store(self.db)
        self.assertFalse(can_write(before))
        with patch('core.store.sqlite._now', return_value=before):
            takeover = self.store.acquire_lease('resource', 'owner', 'window', after)
        self.assertEqual(takeover['generation'], lease['generation'] + 1)
        self.assertFalse(can_write(before))
        self.assertTrue(can_write(before, takeover))

    def test_global_trip_remains_visible_across_midnight_restart_and_human_work(self):
        limits = {s: dict(v) for s, v in LIMITS.items()}
        limits['global']['wakeups'] = 1
        for event in ('first', 'trip', 'tomorrow', 'human'):
            self.event(event)
        quota = self.quota(limits=limits)
        self.assertTrue(self.admit(quota, 'first', at=NOW)['quota']['accepted'])
        self.assertFalse(self.admit(quota, 'trip', at=NOW)['quota']['accepted'])
        self.assertTrue(quota.status()['tripped'])
        self.assertIn('limit.tripped', [e['type'] for e in self.store.stream_events(limit=100)['items']])
        self.store.close()
        self.store = Store(self.db)
        quota = self.quota(limits=limits)
        self.assertFalse(self.admit(quota, 'tomorrow', at=NOW + timedelta(days=1))['quota']['accepted'])
        before = quota.status()['limits']
        self.assertTrue(self.admit(quota, 'human', automatic=False)['quota']['accepted'])
        self.assertEqual(quota.status()['limits'], before)

    def test_accepted_and_rejected_attempts_replay_after_clock_and_breaker_change(self):
        limits = {s: dict(v) for s, v in LIMITS.items()}
        limits['source']['wakeups'] = 1
        for event in ('winner', 'blocked', 'other'):
            self.event(event)
        quota = self.quota(limits=limits)
        winner = self.admit(quota, 'winner')
        blocked = self.admit(quota, 'blocked')
        self.assertTrue(winner['quota']['accepted'])
        self.assertFalse(blocked['quota']['accepted'])
        self.now += timedelta(days=1)
        self.assertEqual(self.admit(quota, 'winner'), winner)
        self.assertEqual(self.admit(quota, 'blocked'), blocked)
        self.assertEqual(next(x for x in quota.status()['limits'] if x['scope'] == 'source')['used'], 1)
        with self.assertRaises(StoreError):
            self.admit(quota, 'winner', usage=USAGE | {'tokens': 2})

    def test_actual_usage_replay_does_not_charge_twice(self):
        self.event('event')
        quota = self.quota()
        args = {'bot': 'bot', 'source': 'synthetic', 'thread': 'thread',
                'thread_started_at': NOW - timedelta(days=1), 'amounts': {'tokens': 3}}
        first = quota.commit_usage('event', 'actual', **args)
        self.assertEqual(first['execution_id'], 'actual')
        self.now += timedelta(days=1)
        self.assertEqual(quota.commit_usage('event', 'actual', **args), first)
        self.assertEqual({r['used'] for r in self.store.list_limits() if r['metric'] == 'tokens'}, {3})
        self.assertTrue(all(c['amount'] is None for c in first['charges'] if c['metric'] != 'tokens'))

    def test_actual_tokens_are_recorded_after_a_turn_reaches_its_cap(self):
        self.event('event')
        limits = {s: dict(v) for s, v in LIMITS.items()}
        limits['thread']['turns'] = 1
        quota = self.quota(limits=limits)
        self.assertTrue(self.admit(quota, 'event', usage=USAGE | {'tokens': 0})['quota']['accepted'])
        result = quota.commit_usage('event', 'actual', bot='bot', source='synthetic', thread='thread',
            thread_started_at=NOW - timedelta(days=1), amounts={'tokens': 3})
        self.assertEqual(result['execution_id'], 'actual')
        tokens = [r for r in quota.status()['limits'] if r['metric'] == 'tokens']
        self.assertEqual({r['used'] for r in tokens}, {3})

    def test_fault_probes_reject_nested_transaction(self):
        self.event('event')
        class Probe:
            def reached(self, name):
                raise AssertionError('must not report a nested commit')
        with self.store._write():
            with self.assertRaises(RuntimeError):
                self.admit(self.quota(probe=Probe()), 'event')
        self.assertEqual(self.store.list_limits(), [])

    def test_commit_boundaries_rollback_before_and_replay_after_commit(self):
        class Fault:
            def __init__(self, target):
                self.target = target
            def reached(self, name):
                if name == self.target:
                    raise RuntimeError(name)
        self.event('before')
        with self.assertRaises(RuntimeError):
            self.admit(self.quota(probe=Fault('quota_before_commit')), 'before', at=NOW)
        self.assertEqual(self.store.list_limits(), [])
        self.assertIsNone(self.store.get_event('before')['route'])
        self.assertTrue(self.admit(self.quota(), 'before', at=NOW)['quota']['accepted'])
        self.event('after')
        with self.assertRaises(RuntimeError):
            self.admit(self.quota(probe=Fault('quota_committed')), 'after', at=NOW)
        rows = self.store.list_limits()
        self.store.close()
        self.store = Store(self.db)
        self.assertTrue(self.admit(self.quota(), 'after', at=NOW)['quota']['accepted'])
        self.assertEqual(self.store.list_limits(), rows)

    def test_process_exit_at_commit_boundary_preserves_route_and_quota(self):
        script = '''
import os, sys
from datetime import datetime, timezone, timedelta
from core.limits import Quota, load_config
from core.store import Store
now = datetime(2026, 3, 8, 6, 59, tzinfo=timezone.utc)
limits = {'bot': {'tokens': 50, 'runs': 50}, 'source': {'wakeups': 50},
          'thread': {'turns': 50, 'hops': 8}, 'global': {'tokens': 50, 'runs': 50, 'wakeups': 50}}
class ExitAt:
    def reached(self, name):
        if name == sys.argv[3]: os._exit(86)
with Store(sys.argv[1]) as store:
    q = Quota(store, limits, tz='America/New_York', clock=lambda: now, probe=ExitAt())
    q.admit_event_route(sys.argv[2], 'wake', 'wake', bot='bot', thread='thread',
        thread_started_at=now-timedelta(days=1), amounts={'tokens': 1, 'runs': 1,
        'wakeups': 1, 'turns': 1, 'hops': 1}, at=now)
'''
        for event, boundary, committed in [('before', 'quota_before_commit', False),
                                           ('after', 'quota_committed', True)]:
            self.event(event)
            process = subprocess.run([sys.executable, '-c', script, str(self.db), event, boundary],
                env={'PATH': os.defpath, 'PYTHONDONTWRITEBYTECODE': '1'}, timeout=30)
            self.assertEqual(process.returncode, 86)
            self.store.close()
            self.store = Store(self.db)
            self.assertEqual(self.store.get_event(event)['route'] == 'wake', committed)
            count_before_retry = next((x['used'] for x in self.store.list_limits()
                                       if x['scope'] == 'source'), 0)
            self.assertEqual(count_before_retry, 2 if committed else 0)
            self.assertTrue(self.admit(self.quota(), event, at=NOW)['quota']['accepted'])
        self.assertEqual(next(x['used'] for x in self.store.list_limits() if x['scope'] == 'source'), 2)

    def test_startup_file_cannot_raise_thread_hops_above_eight(self):
        limits = {s: dict(v) for s, v in LIMITS.items()}
        limits['thread']['hops'] = 100
        path = self.db.parent / 'limits.json'
        path.write_text(json.dumps({'limits': limits, 'timezone': 'America/New_York'}))
        config = load_config(path)
        self.assertEqual(config['limits']['thread']['hops'], 100)
        quota = Quota(self.store, config['limits'], tz=config['timezone'], clock=lambda: self.now)
        for i in range(9):
            self.event(str(i))
            result = self.admit(quota, str(i))
            self.assertEqual(result['quota']['accepted'], i < 8)
            if i == 8:
                self.assertIsNone(result['event']['route'])
                self.assertEqual(result['event']['processing']['status'], 'limited')
        hops = next(r for r in quota.status()['limits'] if r['scope'] == 'thread' and r['metric'] == 'hops')
        self.assertEqual((hops['maximum'], hops['used'], hops['tripped']), (8, 8, True))

    def test_ninth_hop_and_untrusted_dimensions(self):
        limits = {s: dict(v) for s, v in LIMITS.items()}
        limits['thread']['hops'] = 100
        quota = self.quota(limits=limits)
        for i in range(9):
            self.event(str(i))
            self.assertEqual(self.admit(quota, str(i))['quota']['accepted'], i < 8)
        with self.assertRaises(ValueError):
            quota.commit_usage('0', 'usage', bot='bot', source='forged', thread='thread',
                thread_started_at=NOW - timedelta(days=1), amounts={'tokens': 1})
        self.event('unknown')
        with self.assertRaises(ValueError):
            self.admit(quota, 'unknown', usage={'wakeups': 1})


if __name__ == '__main__':
    unittest.main()
