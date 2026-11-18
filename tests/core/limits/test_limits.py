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

    def test_clock_rollback_keeps_each_window_then_rolls_forward(self):
        first = datetime(2026, 3, 8, 5, 1, tzinfo=timezone.utc)
        self.now = first
        quota = self.quota()
        for name in ('first', 'rollback', 'next-day'):
            self.event(name)
        def admit(name):
            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread='thread',
                                          thread_started_at=first, amounts=USAGE)
        self.assertTrue(admit('first')['quota']['accepted'])
        self.now = first - timedelta(minutes=2)  # previous local day
        with self.assertLogs('core.limits', level='WARNING') as logs:
            self.assertTrue(admit('rollback')['quota']['accepted'])
        self.assertTrue(any('rollback' in line for line in logs.output))
        self.assertNotIn('filtered', '\n'.join(logs.output))
        rows = self.store.list_limits()
        self.assertEqual({r['window_start'] for r in rows if r['period'] == 'day'}, {'2026-03-08T05:00:00Z'})
        self.assertEqual({r['used'] for r in rows}, {2})
        self.now = datetime(2026, 3, 9, 4, 0, 1, tzinfo=timezone.utc)
        self.assertTrue(admit('next-day')['quota']['accepted'])
        rows = self.store.list_limits()
        self.assertEqual({r['window_start'] for r in rows if r['scope'] == 'source'},
                         {'2026-03-08T05:00:00Z', '2026-03-09T04:00:00Z'})
        self.assertEqual({r['used'] for r in rows if r['scope'] == 'thread'}, {3})

    def test_clock_rollback_cannot_reopen_an_exhausted_scope(self):
        first = datetime(2026, 3, 8, 5, 1, tzinfo=timezone.utc)
        for scope, metrics in LIMITS.items():
            for metric in metrics:
                with self.subTest(scope=scope, metric=metric), tempfile.TemporaryDirectory() as tmp:
                    with Store(Path(tmp) / 'db') as store:
                        store.put_content(self.ref['sha256'], self.ref['path'], 'owner')
                        for name in ('first', 'rollback'):
                            store.record_event(name, 'synthetic', 'sender', self.ref, name, 'external')
                        limits = {s: dict(v) for s, v in LIMITS.items()}
                        limits[scope][metric] = 1
                        self.now = first
                        quota = self.quota(store, limits)
                        def admit(name):
                            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread='thread',
                                                          thread_started_at=first, amounts=USAGE)
                        self.assertTrue(admit('first')['quota']['accepted'])
                        self.now = first - timedelta(minutes=2)
                        with self.assertLogs('core.limits', level='WARNING'):
                            refused = admit('rollback')
                        self.assertFalse(refused['quota']['accepted'])
                        self.assertEqual(refused['event']['processing']['status'], 'limited')
                        rows = [r for r in store.list_limits() if r['scope'] == scope and r['metric'] == metric]
                        self.assertEqual(len(rows), 1)
                        self.assertEqual((rows[0]['used'], rows[0]['tripped']), (1, True))

    def test_clock_rollback_during_dst_fold_preserves_thread_and_daily_window(self):
        first = datetime.fromisoformat('2027-11-07T01:30:00-08:00')
        earlier_fold = datetime.fromisoformat('2027-11-07T01:30:00-07:00')
        self.now = first
        quota = Quota(self.store, LIMITS, tz='America/Los_Angeles', clock=lambda: self.now)
        for name in ('first', 'rollback', 'restored', 'next-day'):
            self.event(name)
        def admit(name):
            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread='thread',
                                          thread_started_at=first, amounts=USAGE)
        self.assertTrue(admit('first')['quota']['accepted'])
        self.now = earlier_fold
        with self.assertLogs('core.limits', level='WARNING'):
            self.assertTrue(admit('rollback')['quota']['accepted'])
        self.now = first
        self.assertTrue(admit('restored')['quota']['accepted'])
        self.assertEqual({r['window_start'] for r in self.store.list_limits() if r['scope'] == 'source'},
                         {'2027-11-07T07:00:00Z'})
        self.now = datetime.fromisoformat('2027-11-08T00:00:01-08:00')
        self.assertTrue(admit('next-day')['quota']['accepted'])
        rows = self.store.list_limits()
        self.assertEqual({r['window_start'] for r in rows if r['scope'] == 'source'},
                         {'2027-11-07T07:00:00Z', '2027-11-08T08:00:00Z'})
        self.assertEqual({r['used'] for r in rows if r['scope'] == 'thread'}, {4})

    def test_clock_fences_are_scoped_to_each_key(self):
        first = datetime(2026, 3, 8, 5, 1, tzinfo=timezone.utc)
        self.now = first
        self.event('first')
        quota = self.quota()
        quota.admit_event_route('first', 'wake', 'wake', bot='bot', thread='thread',
                                thread_started_at=first, amounts=USAGE)
        self.now -= timedelta(minutes=2)
        with self.assertLogs('core.limits', level='WARNING'):
            buckets = quota.buckets(bot='other-bot', source='other-source', thread='other-thread',
                                    thread_started_at=self.now, amounts=USAGE)
        starts = {b['scope']: b['window_start'] for b in buckets}
        self.assertEqual(starts['bot'], '2026-03-07T05:00:00Z')
        self.assertEqual(starts['source'], '2026-03-07T05:00:00Z')
        self.assertEqual(starts['global'], '2026-03-08T05:00:00Z')

    def test_last_decision_time_survives_restart_and_same_day_rollback(self):
        first = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        self.now = first
        self.event('first')
        quota = self.quota()
        self.assertTrue(quota.admit_event_route('first', 'wake', 'wake', bot='bot', thread='thread',
                        thread_started_at=first, amounts=USAGE)['quota']['accepted'])
        self.store.close()
        self.store = Store(self.db)
        self.now -= timedelta(hours=1)
        quota = self.quota()
        self.event('second')
        with self.assertLogs('core.limits', level='WARNING') as logs:
            result = quota.admit_event_route('second', 'wake', 'wake', bot='bot', thread='new-thread',
                                             thread_started_at=self.now, amounts=USAGE)
        self.assertTrue(result['quota']['accepted'])
        for scope in ('bot', 'source', 'global'):
            self.assertTrue(any(scope + ' scope' in line for line in logs.output))
        recorded = self.store._quota_recorded_times({'bot': 'bot', 'source': 'synthetic',
                                                     'thread': 'thread', 'global': '*'})
        self.assertEqual(set(recorded.values()), {first})

    def test_usage_receipt_fences_submillisecond_clock_rollback(self):
        first = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        self.now = first
        self.event('first')
        quota = self.quota()
        admission = quota.admit_event_route('first', 'wake', 'wake', bot='bot', thread='thread',
                                            thread_started_at=first, amounts=USAGE)
        self.now = first + timedelta(hours=1, microseconds=456)
        quota.commit_usage('first', 'actual', bot='bot', source='synthetic', thread='thread',
                           thread_started_at=first, amounts={'tokens': 1}, snapshot=admission['usage_buckets'])
        last_count = self.now
        self.now -= timedelta(microseconds=1)
        with self.assertLogs('core.limits', level='WARNING') as logs:
            quota.buckets(bot='bot', source='synthetic', thread='thread', thread_started_at=first, amounts=USAGE)
        self.assertTrue(all(any(scope + ' scope' in line for line in logs.output)
                            for scope in ('bot', 'source', 'thread', 'global')))
        times = self.store._quota_recorded_times({'bot': 'bot', 'source': 'synthetic',
                                                  'thread': 'thread', 'global': '*'}, after=self.now)
        self.assertEqual(set(times.values()), {last_count})

    def test_manual_reset_then_rollback_cannot_reopen_old_daily_window(self):
        first = datetime(2026, 3, 8, 4, 59, tzinfo=timezone.utc)
        reset_at = first + timedelta(minutes=2)
        self.now = first
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['source']['wakeups'] = 1
        quota = self.quota(limits=limits)
        for name in ('first', 'trip', 'rollback', 'restored'):
            self.event(name)
        def admit(name):
            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread='thread',
                                          thread_started_at=first, amounts=USAGE)
        self.assertTrue(admit('first')['quota']['accepted'])
        self.assertFalse(admit('trip')['quota']['accepted'])
        with patch('core.store.sqlite._now', return_value=reset_at.isoformat()):
            self.store.reset_limits('source', 'synthetic', {'wakeups': 1}, 'owner')
        with self.assertLogs('core.limits', level='WARNING'):
            self.assertTrue(admit('rollback')['quota']['accepted'])
        rows = [r for r in self.store.list_limits() if r['scope'] == 'source']
        self.assertEqual({(r['window_start'], r['used']) for r in rows},
                         {('2026-03-07T05:00:00Z', 0), ('2026-03-08T05:00:00Z', 1)})
        self.now = reset_at
        self.assertFalse(admit('restored')['quota']['accepted'])

    def test_rollback_before_first_admission_keeps_daily_keys_independent(self):
        received_at = datetime(2026, 3, 8, 5, 1, tzinfo=timezone.utc)
        self.now = received_at - timedelta(minutes=2)
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['source']['wakeups'] = 1
        quota = self.quota(limits=limits)
        for name in ('first', 'restored'):
            self.event(name)
        def admit(name):
            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread='thread',
                                          thread_started_at=received_at, amounts=USAGE)
        with self.assertLogs('core.limits', level='WARNING') as logs:
            self.assertTrue(admit('first')['quota']['accepted'])
        self.assertTrue(any('thread scope' in line for line in logs.output))
        self.assertFalse(any(scope + ' scope' in line for line in logs.output
                             for scope in ('bot', 'source', 'global')))
        source = [r for r in self.store.list_limits() if r['scope'] == 'source']
        self.assertEqual([(r['window_start'], r['used']) for r in source], [('2026-03-07T05:00:00Z', 1)])
        self.now = received_at
        self.assertTrue(admit('restored')['quota']['accepted'])
        self.assertEqual({(r['window_start'], r['used']) for r in self.store.list_limits() if r['scope'] == 'source'},
                         {('2026-03-07T05:00:00Z', 1), ('2026-03-08T05:00:00Z', 1)})

    def test_future_thread_does_not_move_an_exhausted_bot_to_tomorrow(self):
        self.now = datetime(2026, 3, 8, 4, 59, tzinfo=timezone.utc)
        started = self.now + timedelta(minutes=2)
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['bot']['runs'] = 1
        quota = self.quota(limits=limits)
        for name in ('first', 'old-conversation'):
            self.event(name)
        self.assertTrue(quota.admit_event_route('first', 'wake', 'wake', bot='bot', thread='other',
                        thread_started_at=self.now, amounts=USAGE)['quota']['accepted'])
        with self.assertLogs('core.limits', level='WARNING'):
            result = quota.admit_event_route('old-conversation', 'wake', 'wake', bot='bot',
                thread='old', thread_started_at=started, amounts=USAGE)
        self.assertFalse(result['quota']['accepted'])
        starts = {b['scope']: b['window_start'] for b in result['usage_buckets']}
        self.assertEqual(starts, {'bot': '2026-03-07T05:00:00Z', 'source': '2026-03-07T05:00:00Z',
                                  'thread': '2026-03-08T05:01:00Z', 'global': '2026-03-07T05:00:00Z'})

    def test_legacy_receipt_uses_charged_window_not_write_time(self):
        self.now = datetime(2026, 3, 8, 5, 1, tzinfo=timezone.utc)
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['source']['wakeups'] = 1
        quota = self.quota(limits=limits)
        self.event('legacy')
        self.assertTrue(quota.admit_event_route('legacy', 'wake', 'wake', bot='bot', thread='old',
                        thread_started_at=self.now, amounts=USAGE)['quota']['accepted'])
        with self.store._write():
            self.store._conn.execute("UPDATE idempotency SET created_at=?, "
                "response=json_remove(response,'$._quota_decision_at') "
                "WHERE principal='@anpai-quota' AND path='/quota/route/legacy'",
                ('2026-03-09T05:01:00Z',))
        self.store.close()
        self.store = Store(self.db)
        self.now -= timedelta(minutes=2)
        self.event('rollback')
        quota = self.quota(limits=limits)
        with self.assertLogs('core.limits', level='WARNING'):
            result = quota.admit_event_route('rollback', 'wake', 'wake', bot='bot', thread='new',
                                              thread_started_at=self.now, amounts=USAGE)
        self.assertFalse(result['quota']['accepted'])
        self.assertEqual({(r['window_start'], r['used']) for r in self.store.list_limits()
                          if r['scope'] == 'source'}, {('2026-03-08T05:00:00Z', 1)})

    def test_new_usage_receipt_decision_time_must_match_charged_window(self):
        self.now = datetime(2026, 3, 8, 4, 59, tzinfo=timezone.utc)
        quota = self.quota()
        self.event('snapshot')
        result = quota.admit_event_route('snapshot', 'wake', 'wake', bot='bot', thread='old',
                                         thread_started_at=self.now, amounts=USAGE)
        self.assertNotIn('_quota_decision_at', result)
        self.now += timedelta(minutes=2)
        usage = quota.commit_usage('snapshot', 'actual', bot='bot', source='synthetic', thread='old',
            thread_started_at=self.now - timedelta(minutes=2), amounts={'tokens': 1},
            snapshot=result['usage_buckets'])
        self.assertNotIn('_quota_decision_at', usage)
        self.now -= timedelta(minutes=3)
        with self.assertLogs('core.limits', level='WARNING'):
            buckets = quota.buckets(bot='bot', source='synthetic', thread='new',
                                     thread_started_at=self.now, amounts=USAGE)
        self.assertEqual(next(b['window_start'] for b in buckets if b['scope'] == 'source'),
                         '2026-03-07T05:00:00Z')

    def test_far_future_receipts_and_trips_do_not_lock_source(self):
        self.now = datetime(2037, 3, 8, 12, tzinfo=timezone.utc)
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['source']['wakeups'] = 1
        quota = self.quota(limits=limits)
        for name in ('future', 'future-trip', 'current'):
            self.event(name)
        def admit(name):
            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread=name,
                                          thread_started_at=self.now, amounts=USAGE)
        self.assertTrue(admit('future')['quota']['accepted'])
        self.assertFalse(admit('future-trip')['quota']['accepted'])
        self.now = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        with self.assertLogs('core.limits', level='WARNING') as logs:
            result = admit('current')
        self.assertTrue(result['quota']['accepted'])
        self.assertTrue(any('source scope' in line and 'future' in line for line in logs.output))
        self.assertEqual(next(b['window_start'] for b in result['usage_buckets'] if b['scope'] == 'source'),
                         '2026-03-08T05:00:00Z')

    def test_far_future_thread_recovers_once_without_resetting_each_event(self):
        future = datetime(2037, 3, 8, 12, tzinfo=timezone.utc)
        self.now = future
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['thread']['turns'] = 1
        quota = self.quota(limits=limits)
        for name in ('future', 'future-trip', 'current', 'current-trip'):
            self.event(name)

        def admit(name):
            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread='same-thread',
                                          thread_started_at=future, amounts=USAGE)

        self.assertTrue(admit('future')['quota']['accepted'])
        self.assertFalse(admit('future-trip')['quota']['accepted'])
        self.now = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        with self.assertLogs('core.limits', level='WARNING') as logs:
            current = admit('current')
        self.assertTrue(any('thread scope' in line and 'ignored_future=True' in line for line in logs.output))
        self.assertTrue(current['quota']['accepted'])
        start = next(b['window_start'] for b in current['usage_buckets'] if b['scope'] == 'thread')
        self.assertEqual(start, '2026-03-08T12:00:00Z')
        self.now += timedelta(seconds=1)
        blocked = admit('current-trip')
        self.assertFalse(blocked['quota']['accepted'])
        self.assertEqual(next(b['window_start'] for b in blocked['usage_buckets'] if b['scope'] == 'thread'), start)

    def test_far_future_usage_on_an_existing_thread_recovers_once(self):
        started = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        future = datetime(2037, 3, 8, 12, tzinfo=timezone.utc)
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['thread']['turns'] = 1
        quota = self.quota(limits=limits)
        for index, offset in enumerate((timedelta(), timedelta(minutes=5))):
            with self.subTest(offset=offset):
                names = [f'old-{index}-{phase}' for phase in ('future', 'trip', 'current', 'blocked')]
                for name in names:
                    self.event(name)
                def admit(name):
                    return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread=f'old-{index}',
                                                  thread_started_at=started, amounts=USAGE)
                self.now = future
                self.assertTrue(admit(names[0])['quota']['accepted'])
                self.assertFalse(admit(names[1])['quota']['accepted'])
                self.now = started + offset
                with self.assertLogs('core.limits', level='WARNING') as logs:
                    recovered = admit(names[2])
                self.assertTrue(any('thread scope' in line and 'ignored_future=True' in line for line in logs.output))
                self.assertTrue(recovered['quota']['accepted'])
                bucket = next(b['window_start'] for b in recovered['usage_buckets'] if b['scope'] == 'thread')
                self.assertNotEqual(bucket, started.isoformat().replace('+00:00', 'Z'))
                self.now += timedelta(seconds=1)
                blocked = admit(names[3])
                self.assertFalse(blocked['quota']['accepted'])
                self.assertEqual(next(b['window_start'] for b in blocked['usage_buckets'] if b['scope'] == 'thread'), bucket)

    def test_far_future_global_trip_does_not_mask_current_trip(self):
        self.now = datetime(2037, 3, 8, 12, tzinfo=timezone.utc)
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['global']['wakeups'] = 1
        quota = self.quota(limits=limits)
        for name in ('future', 'future-trip', 'current', 'current-trip'):
            self.event(name)
        def admit(name):
            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread=name,
                                          thread_started_at=self.now, amounts=USAGE)
        self.assertTrue(admit('future')['quota']['accepted'])
        self.assertFalse(admit('future-trip')['quota']['accepted'])
        self.now = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        self.assertFalse(quota.status()['tripped'])
        with self.assertLogs('core.limits', level='WARNING'):
            self.assertTrue(admit('current')['quota']['accepted'])
        self.assertFalse(admit('current-trip')['quota']['accepted'])
        self.assertTrue(quota.status()['tripped'])

    def test_far_future_receipt_does_not_hide_a_new_valid_floor(self):
        self.now = datetime(2037, 3, 8, 12, tzinfo=timezone.utc)
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['source']['wakeups'] = 1
        quota = self.quota(limits=limits)
        for name in ('future', 'current', 'rollback'):
            self.event(name)
        def admit(name):
            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread=name,
                                          thread_started_at=self.now, amounts=USAGE)
        self.assertTrue(admit('future')['quota']['accepted'])
        self.now = datetime(2026, 3, 8, 5, 1, tzinfo=timezone.utc)
        with self.assertLogs('core.limits', level='WARNING'):
            self.assertTrue(admit('current')['quota']['accepted'])
        self.now -= timedelta(minutes=2)
        self.assertFalse(admit('rollback')['quota']['accepted'])
        self.assertEqual({(r['window_start'], r['used']) for r in self.store.list_limits()
                          if r['scope'] == 'source' and r['window_start'].startswith('2026')},
                         {('2026-03-08T05:00:00Z', 1)})

    def test_rollback_tolerance_24_25_and_26_hours(self):
        first = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        self.now = first
        quota = self.quota()
        self.event('first')
        self.assertTrue(quota.admit_event_route('first', 'wake', 'wake', bot='bot', thread='thread',
                        thread_started_at=first, amounts=USAGE)['quota']['accepted'])
        for hours, expected in ((24, '2026-03-08T05:00:00Z'), (25, '2026-03-08T05:00:00Z'),
                                (26, '2026-03-07T05:00:00Z')):
            with self.subTest(hours=hours):
                self.now = first - timedelta(hours=hours)
                buckets = quota.buckets(bot='bot', source='synthetic', thread='new',
                                         thread_started_at=self.now, amounts=USAGE)
                self.assertEqual(next(b['window_start'] for b in buckets if b['scope'] == 'source'), expected)

    def test_rollback_warnings_are_rate_limited_per_key(self):
        first = datetime(2026, 3, 8, 5, 1, tzinfo=timezone.utc)
        self.now = first
        quota = self.quota()
        self.event('first')
        self.assertTrue(quota.admit_event_route('first', 'wake', 'wake', bot='bot', thread='thread',
                        thread_started_at=first, amounts=USAGE)['quota']['accepted'])
        self.now -= timedelta(minutes=2)
        args = dict(bot='bot', source='synthetic', thread='thread', thread_started_at=first, amounts=USAGE)
        with patch('core.limits._clock.monotonic', return_value=100):
            with self.assertLogs('core.limits', level='WARNING') as logs:
                for _ in range(100):
                    quota.buckets(**args)
            self.assertEqual(len(logs.output), 4)
        with patch('core.limits._clock.monotonic', return_value=700):
            with self.assertLogs('core.limits', level='WARNING') as logs:
                quota.buckets(**args)
            self.assertEqual(len(logs.output), 4)
            self.assertTrue(all('suppressed=99' in line for line in logs.output))

    @unittest.skip('Known issue: reset ordering must use durable order, not received_at')
    def test_known_reset_after_rollback_invalidates_old_reservation(self):
        received = datetime(2026, 3, 8, 12, 1, tzinfo=timezone.utc)
        self.now = received
        self.store.record_event('pending', 'synthetic', 'sender', self.ref, 'pending', 'external',
                                received_at=received.isoformat())
        self.event('trip')
        thread, started = self.store.event_thread('pending')
        started = datetime.fromisoformat(started.replace('Z', '+00:00'))
        limits = {scope: dict(values) for scope, values in LIMITS.items()}
        limits['source']['wakeups'] = 1
        quota = self.quota(limits=limits)
        def admit(name):
            return quota.admit_event_route(name, 'wake', 'wake', bot='bot', thread=thread,
                                          thread_started_at=started, amounts=USAGE)
        reservation = admit('pending')
        self.assertTrue(reservation['quota']['accepted'])
        self.assertFalse(admit('trip')['quota']['accepted'])
        self.now = received - timedelta(minutes=1)
        with patch('core.store.sqlite._now', return_value=self.now.isoformat()):
            self.store.reset_limits('source', 'synthetic', {'wakeups': 1}, 'owner')
        event = self.store.get_event('pending')
        self.assertIsNone(quota.queued_snapshot(event, 'bot', reservation))

    @unittest.skip('Known issue: lease expiry must survive clock rollback')
    def test_known_expired_lease_cannot_revive_after_clock_rollback(self):
        self.store.create_bot('lease-bot', 'lease-bot', {})
        self.store.create_session('lease-session', 'lease-bot', 'fake', 'human', '/work')
        self.store.register_input_resource('resource', 'fake', 'native')
        self.store.link_session_resource('lease-session', 'resource')
        before, expiry, after = ('2026-11-10T00:00:00Z', '2026-11-10T00:00:01Z',
                                 '2026-11-10T00:00:02Z')
        with patch('core.store.sqlite._now', return_value=before):
            lease = self.store.acquire_lease('resource', 'owner', 'window', expiry)
        def can_write(at):
            return self.store.lease_status('lease-session', lease_id=lease['lease_id'],
                                           generation=lease['generation'], now=at)['can_write']
        self.assertFalse(can_write(after))
        revived = can_write(before)
        try:
            with patch('core.store.sqlite._now', return_value=before):
                self.store.acquire_lease('resource', 'owner', 'window', after)
            takeover = True
        except StoreError:
            takeover = False
        self.assertEqual((revived, takeover), (False, True))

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
