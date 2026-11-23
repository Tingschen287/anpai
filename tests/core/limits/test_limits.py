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
        self.tick = 0

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def event(self, event_id):
        self.store.record_event(event_id, 'synthetic', 'sender', self.ref, event_id, 'external')

    def quota(self, store=None, limits=LIMITS, probe=None):
        return Quota(store or self.store, limits, tz='America/New_York', clock=lambda: self.now, probe=probe,
                     elapsed=lambda: self.tick)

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
        self.tick += (after - before).total_seconds()
        self.assertTrue(self.admit(quota, 'second', at=after)['quota']['accepted'])
        rows = quota.status()['limits']
        self.assertEqual({r['window_start'] for r in rows if r['scope'] == 'bot'},
                         {'2026-03-07T05:00:00Z', '2026-03-08T05:00:00Z'})
        self.assertEqual({r['used'] for r in rows if r['scope'] == 'thread'}, {2})
        self.tick += 23 * 3600
        tomorrow = quota.buckets(bot='bot', source='synthetic', thread='thread',
            thread_started_at=NOW - timedelta(days=1), amounts=USAGE,
            at=datetime(2026, 3, 9, 4, 1, tzinfo=timezone.utc))
        self.assertEqual(next(r['window_start'] for r in tomorrow if r['scope'] == 'bot'), '2026-03-09T04:00:00Z')
        self.assertEqual(next(r['window_start'] for r in tomorrow if r['scope'] == 'thread'), '2026-03-07T06:59:00Z')

    def test_daily_windows_advance_after_reopen_on_same_boot(self):
        self.now = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        self.event('before-reopen')
        self.assertTrue(self.admit(self.quota(), 'before-reopen')['quota']['accepted'])
        self.store.close()
        self.store = Store(self.db)
        quota = self.quota()
        self.now += timedelta(hours=20)
        self.tick += 20 * 3600
        for day in range(10, 13):
            with self.subTest(day=day):
                self.now += timedelta(days=1)
                self.tick += 24 * 3600
                name = f'after-reopen-{day}'
                self.event(name)
                result = self.admit(quota, name)
                self.assertTrue(result['quota']['accepted'], result['event']['processing'])
                self.assertEqual({b['window_start'] for b in result['usage_buckets']
                                  if b['period'] == 'day'}, {f'2026-03-{day}T04:00:00Z'})
        self.assertEqual(sum(b['used'] for b in self.store.list_limits()
                             if b['scope'] == 'source'), 4)

    def test_daily_window_recovers_after_reboot_across_midnight(self):
        self.now = datetime(2026, 3, 8, 23, 59, tzinfo=timezone.utc)
        quota = Quota(self.store, LIMITS, clock=lambda: self.now, elapsed=lambda: self.tick)
        self.tick = 5000
        self.event('old-boot')
        with patch('core.store._clock.boot_id', return_value='old-boot'):
            self.assertTrue(self.admit(quota, 'old-boot')['quota']['accepted'])
        self.store.close()
        self.store = Store(self.db)
        quota = Quota(self.store, LIMITS, clock=lambda: self.now, elapsed=lambda: self.tick)
        self.now += timedelta(minutes=2)
        self.tick = 1
        self.event('new-boot')
        with patch('core.store._clock.boot_id', return_value='new-boot'):
            result = self.admit(quota, 'new-boot')
        self.assertTrue(result['quota']['accepted'], result['event']['processing'])
        self.assertEqual({b['window_start'] for b in result['usage_buckets'] if b['period'] == 'day'},
                         {'2026-03-09T00:00:00Z'})

    def test_reboot_rollback_inside_paid_day_stays_limited(self):
        quota = self.quota()
        self.event('paid')
        with patch('core.store._clock.boot_id', return_value='old-boot'):
            self.assertTrue(self.admit(quota, 'paid')['quota']['accepted'])
        self.now -= timedelta(minutes=1)
        self.event('rollback')
        with patch('core.store._clock.boot_id', return_value='new-boot'):
            result = self.admit(quota, 'rollback')
            self.assertFalse(result['quota']['accepted'])
            self.assertEqual(result['event']['processing']['reason'], 'quota window cannot be verified')
            self.now = NOW
            self.event('caught-up')
            self.assertTrue(self.admit(quota, 'caught-up')['quota']['accepted'])

    def test_paid_day_reboot_keeps_future_midnights_available(self):
        self.now = datetime(2026, 3, 8, 18, tzinfo=timezone.utc)
        quota = Quota(self.store, LIMITS, clock=lambda: self.now, elapsed=lambda: self.tick)
        self.event('paid')
        with patch('core.store._clock.boot_id', return_value='old-boot'):
            self.assertTrue(self.admit(quota, 'paid')['quota']['accepted'])
        self.now += timedelta(hours=1)
        # A missing boot ID uses the per-process fallback.
        with patch('core.store._clock.boot_id', return_value=None):
            self.event('new-boot')
            self.assertTrue(self.admit(quota, 'new-boot')['quota']['accepted'])
            for day in range(9, 12):
                with self.subTest(day=day):
                    midnight = datetime(2026, 3, day, tzinfo=timezone.utc)
                    self.tick += (midnight - self.now).total_seconds()
                    self.now = midnight
                    name = f'midnight-{day}'
                    self.event(name)
                    result = self.admit(quota, name)
                    self.assertTrue(result['quota']['accepted'], result['event']['processing'])
                    self.assertEqual({b['window_start'] for b in result['usage_buckets']
                                      if b['period'] == 'day'}, {f'2026-03-{day:02d}T00:00:00Z'})

    def test_malformed_clock_reference_fails_closed(self):
        quota = self.quota()
        self.event('paid')
        with patch('core.store._clock.boot_id', return_value='same-boot'):
            self.assertTrue(self.admit(quota, 'paid')['quota']['accepted'])
            original = self.store._conn.execute(
                "SELECT response FROM idempotency WHERE path='/clock/reference'").fetchone()[0]
            for index, value in enumerate(([], {}, {'tick': 'invalid'}, {'floor': None},
                                           {'gap': 'invalid'}, {'gap': []})):
                with self.subTest(value=value):
                    malformed = json.loads(original) | value if isinstance(value, dict) and value else value
                    encoded = json.dumps(malformed)
                    with self.store._write():
                        self.store._conn.execute(
                            "UPDATE idempotency SET response=? WHERE path='/clock/reference'", (encoded,))
                    event_id = f'malformed-{index}'
                    self.event(event_id)
                    result = self.admit(quota, event_id)
                    self.assertEqual(result['event']['processing']['reason'], 'quota window cannot be verified')
                    self.assertEqual(self.store._conn.execute(
                        "SELECT response FROM idempotency WHERE path='/clock/reference'").fetchone()[0], encoded)

    def test_suspend_uses_elapsed_boot_clock_for_new_day(self):
        self.now = datetime(2026, 3, 8, 23, 59, tzinfo=timezone.utc)
        quota = Quota(self.store, LIMITS, clock=lambda: self.now)
        for name in ('before-sleep', 'after-sleep'):
            self.event(name)
        with (patch('core.store._clock._SUSPEND_CLOCK', 42),
              patch('core.store._clock.time.clock_gettime', side_effect=lambda _: self.tick) as ticks,
              patch('core.store._clock.time.monotonic', return_value=0),
              patch('core.store._clock.boot_id', return_value='same-boot')):
            self.assertTrue(self.admit(quota, 'before-sleep')['quota']['accepted'])
            self.now += timedelta(hours=30)
            self.tick += 30 * 3600
            resumed = self.admit(quota, 'after-sleep')
            self.assertTrue(resumed['quota']['accepted'])
            self.assertEqual({b['window_start'] for b in resumed['usage_buckets'] if b['period'] == 'day'},
                             {'2026-03-10T00:00:00Z'})
            self.assertEqual([call.args for call in ticks.call_args_list], [(42,), (42,)])

    def test_late_settlement_uses_old_window_without_blocking_next_day(self):
        self.now = datetime(2026, 3, 8, 23, 59, tzinfo=timezone.utc)
        quota = Quota(self.store, LIMITS, clock=lambda: self.now, elapsed=lambda: self.tick)
        for name in ('started-before', 'other-after', 'same-bot-after'):
            self.event(name)
        estimated = USAGE | {'tokens': 0, 'runs': 0}
        started = self.admit(quota, 'started-before', usage=estimated)
        self.assertTrue(started['quota']['accepted'])
        self.assertFalse([b for b in self.store.list_limits() if b['scope'] == 'bot'])
        self.now += timedelta(minutes=2)
        self.tick += 120
        other = quota.admit_event_route('other-after', 'wake', 'wake', bot='other',
            thread='other-thread', thread_started_at=self.now, amounts=USAGE)
        self.assertTrue(other['quota']['accepted'])
        quota.commit_usage('started-before', 'execution', bot='bot', source='synthetic',
            thread='thread', thread_started_at=NOW - timedelta(days=1),
            amounts=USAGE | {'wakeups': 0, 'turns': 0, 'hops': 0}, snapshot=started['usage_buckets'])
        self.assertEqual([(b['window_start'], b['used']) for b in self.store.list_limits()
                          if b['key'] == 'bot' and b['metric'] == 'runs'], [('2026-03-08T00:00:00Z', 1)])
        new = self.admit(quota, 'same-bot-after')
        self.assertTrue(new['quota']['accepted'], new['event']['processing'])
        self.assertEqual([(b['window_start'], b['used']) for b in self.store.list_limits()
                          if b['key'] == 'bot' and b['metric'] == 'runs'],
                         [('2026-03-08T00:00:00Z', 1), ('2026-03-09T00:00:00Z', 1)])

    def test_future_refusal_keeps_spent_thread_and_global_trip(self):
        self.now = NOW
        limits = {**LIMITS, 'thread': {'turns': 1, 'hops': 8}}
        for name in ('paid', 'far', 'back', 'global-trip'):
            self.event(name)
        quota = self.quota(limits=limits)
        self.assertTrue(self.admit(quota, 'paid')['quota']['accepted'])
        original = self.store.list_limits()
        self.now += timedelta(days=4000)
        self.assertFalse(self.admit(quota, 'far')['quota']['accepted'])
        self.assertEqual(self.store.list_limits(), original)
        self.now = NOW
        self.assertFalse(self.admit(quota, 'back')['quota']['accepted'])
        thread = [r for r in self.store.list_limits() if r['scope'] == 'thread']
        self.assertEqual({(r['window_start'], r['used']) for r in thread},
                         {('2026-03-07T06:59:00Z', 1)})
        with self.store._write():
            self.store._conn.execute("UPDATE limits SET tripped=1 WHERE scope='global'")
        self.assertTrue(quota.status()['tripped'])
        self.assertFalse(self.admit(quota, 'global-trip')['quota']['accepted'])

    def test_unpaid_rejection_cannot_advance_source_window(self):
        self.now = datetime(2026, 3, 8, 23, 59, tzinfo=timezone.utc)
        limits = {**LIMITS, 'source': {'wakeups': 1}}
        quota = Quota(self.store, limits, clock=lambda: self.now, elapsed=lambda: self.tick)
        for name in ('paid', 'rejected', 'back'):
            self.event(name)
        self.assertTrue(self.admit(quota, 'paid')['quota']['accepted'])
        with self.store._write():
            self.store._conn.execute("UPDATE limits SET tripped=1 WHERE scope='bot'")
        self.now += timedelta(minutes=2)
        self.tick += 120
        rejected = self.admit(quota, 'rejected')
        self.assertFalse(rejected['quota']['accepted'])
        self.assertEqual(rejected['event']['processing']['reason'], 'quota limit reached')
        self.assertEqual([(r['window_start'], r['used']) for r in self.store.list_limits()
                          if r['scope'] == 'source'],
                         [('2026-03-08T00:00:00Z', 1), ('2026-03-09T00:00:00Z', 0)])
        self.now -= timedelta(seconds=90)
        blocked = quota.admit_event_route('back', 'wake', 'wake', bot='healthy', thread='other',
            thread_started_at=self.now, amounts=USAGE)
        self.assertFalse(blocked['quota']['accepted'])

    def test_future_debit_stays_quarantined_when_clock_returns_to_threshold(self):
        self.now = datetime(2026, 3, 9, 0, 0, tzinfo=timezone.utc)
        for name in ('future', '24h', '25h', 'detect', 'within', 'days-later'):
            self.event(name)
        quota = Quota(self.store, LIMITS, clock=lambda: self.now, elapsed=lambda: self.tick)
        self.assertTrue(self.admit(quota, 'future')['quota']['accepted'])
        original = self.store.list_limits()
        self.now -= timedelta(hours=24)
        for name in ('24h', '25h'):
            self.assertFalse(self.admit(quota, name)['quota']['accepted'])
            self.assertIsNone(self.store._conn.execute(
                "SELECT 1 FROM idempotency WHERE principal='@anpai-clock' AND key LIKE '%future%window%'").fetchone())
            self.now -= timedelta(hours=1)
        self.assertFalse(self.admit(quota, 'detect')['quota']['accepted'])
        markers = self.store._conn.execute(
            "SELECT key,response FROM idempotency WHERE principal='@anpai-clock' AND key LIKE '%future%window%'"
        ).fetchall()
        self.assertTrue(any('"source"' in row['key'] for row in markers))
        self.assertTrue(any('"global"' in row['key'] for row in markers))
        self.store.close()
        self.store = Store(self.db)
        quota = Quota(self.store, LIMITS, clock=lambda: self.now, elapsed=lambda: self.tick)
        self.assertEqual(self.store._conn.execute(
            "SELECT key,response FROM idempotency WHERE principal='@anpai-clock' AND key LIKE '%future%window%'"
        ).fetchall(), markers)
        self.now += timedelta(hours=1)
        self.assertFalse(self.admit(quota, 'within')['quota']['accepted'])
        self.now += timedelta(days=4)
        self.tick += 4 * 86400 - 25 * 3600
        self.assertFalse(self.admit(quota, 'days-later')['quota']['accepted'])
        self.assertEqual(self.store.list_limits(), original)

    def test_legacy_write_time_crosses_midnight_but_actual_debit_stays_in_original_day(self):
        self.now = datetime(2026, 3, 8, 23, 59, tzinfo=timezone.utc)
        quota = Quota(self.store, LIMITS, clock=lambda: self.now, elapsed=lambda: self.tick)
        for name in ('legacy', 'same-day', 'proven-day'):
            self.event(name)
        next_day = self.now + timedelta(minutes=2)
        with patch('core.store.sqlite._now', return_value=next_day.isoformat()):
            first = self.admit(quota, 'legacy')
        with self.store._write():
            self.store._conn.execute(
                "UPDATE idempotency SET response=json_remove(response,'$._decision_at') "
                "WHERE principal='@anpai-quota' AND path='/quota/route/legacy'")
            self.store._conn.execute("DELETE FROM idempotency WHERE path='/clock/reference'")
        self.store.close()
        self.store = Store(self.db)
        quota = Quota(self.store, LIMITS, clock=lambda: self.now, elapsed=lambda: self.tick)
        self.now = next_day - timedelta(seconds=90)
        second = self.admit(quota, 'same-day')
        self.assertTrue(second['quota']['accepted'])
        self.assertEqual([b['window_start'] for b in first['usage_buckets']],
                         [b['window_start'] for b in second['usage_buckets']])
        markers = self.store._conn.execute(
            "SELECT response FROM idempotency WHERE principal='@anpai-clock' AND key LIKE '%legacy%'"
        ).fetchall()
        self.assertTrue(any(json.loads(row[0])['reason'] == 'invalid time or window' for row in markers))
        self.tick += (next_day - self.now).total_seconds()
        self.now = next_day
        third = self.admit(quota, 'proven-day')
        self.assertTrue(third['quota']['accepted'])
        self.assertEqual([(b['window_start'], b['used']) for b in self.store.list_limits()
                          if b['scope'] == 'source'],
                         [('2026-03-08T00:00:00Z', 2), ('2026-03-09T00:00:00Z', 1)])

    def test_legacy_zero_rejection_and_unknown_usage_do_not_anchor_another_day(self):
        self.now = datetime(2026, 3, 8, 23, 59, tzinfo=timezone.utc)
        limits = LIMITS | {'source': {'wakeups': 1}}
        quota = Quota(self.store, limits, clock=lambda: self.now, elapsed=lambda: self.tick)
        for name in ('paid', 'legacy-refusal', 'back', 'report', 'tomorrow'):
            self.event(name)
        self.assertTrue(self.admit(quota, 'paid')['quota']['accepted'])
        items = quota._buckets(bot='bot', source='synthetic', thread='thread',
            thread_started_at=NOW - timedelta(days=1), amounts=USAGE, at=self.now + timedelta(minutes=2))
        denied = self.store.commit_event_quota('legacy-refusal', 'old', [
            {**b, 'maximum': 0} if b['scope'] == 'bot' else b for b in items])
        self.assertFalse(denied['accepted'])
        self.assertIn(('2026-03-09T00:00:00Z', 0), [(b['window_start'], b['used'])
                      for b in self.store.list_limits() if b['scope'] == 'source'])
        self.now += timedelta(seconds=30)
        blocked = quota.admit_event_route('back', 'wake', 'wake', bot='healthy', thread='next-thread',
            thread_started_at=self.now, amounts=USAGE)
        self.assertFalse(blocked['quota']['accepted'])
        self.assertEqual({b['used'] for b in self.store.list_limits() if b['scope'] == 'source'}, {0, 1})
        unknown = next(b for b in items if b['scope'] == 'global' and b['metric'] == 'runs')
        report = self.store.record_event_usage('report', 'run', [{**unknown, 'amount': None}])
        self.assertIsNone(report['charges'][0]['amount'])
        self.assertFalse(self.admit(quota, 'tomorrow')['quota']['accepted'])

    def test_bad_first_thread_time_cannot_select_a_window_for_another_key(self):
        quota = self.quota()
        self.store.record_event('future-first', 'synthetic', 'sender', self.ref, 'future-first', 'external',
                                received_at=(NOW + timedelta(days=2)).isoformat(), thread_id='future')
        self.store.record_event('future-second', 'synthetic', 'sender', self.ref, 'future-second', 'external',
                                received_at=NOW.isoformat(), thread_id='future')
        self.event('independent')
        key, started = self.store.event_thread('future-second')
        args = dict(bot='bot', thread=key, thread_started_at=datetime.fromisoformat(started), amounts=USAGE)
        refused = quota.admit_event_route('future-second', 'wake', 'wake', **args)
        self.assertFalse(refused['quota']['accepted'])
        self.assertFalse(self.store.list_limits())
        self.assertTrue(self.admit(quota, 'independent')['quota']['accepted'])
        self.assertEqual({r['window_start'] for r in self.store.list_limits() if r['period'] == 'day'},
                         {'2026-03-08T05:00:00Z'})
        self.assertIsNotNone(self.store._conn.execute(
            "SELECT 1 FROM idempotency WHERE principal='@anpai-clock' AND key LIKE '%future-first%'").fetchone())

    def test_verified_midnight_reset_rejects_old_reservation_and_wall_rollback(self):
        self.now = datetime(2026, 3, 8, 23, 59, tzinfo=timezone.utc)
        limits = LIMITS | {'source': {'wakeups': 1}}
        quota = Quota(self.store, limits, clock=lambda: self.now, elapsed=lambda: self.tick)
        for name in ('queued', 'trip', 'new', 'rolled-back'):
            self.store.record_event(name, 'synthetic', 'sender', self.ref, name, 'external',
                                    received_at=self.now.isoformat(), thread_id='thread')
        key, started = self.store.event_thread('queued')
        args = dict(bot='bot', thread=key, thread_started_at=datetime.fromisoformat(started), amounts=USAGE)

        def admit(name):
            return quota.admit_event_route(name, 'wake', 'wake', **args)

        pending = admit('queued')
        self.assertTrue(pending['quota']['accepted'])
        self.assertFalse(admit('trip')['quota']['accepted'])
        self.tick += 120
        self.now += timedelta(minutes=2)
        audit = quota.reset_limits('source', 'synthetic', {'wakeups': 1}, 'owner')
        self.assertEqual(audit['clock_window'], {'UTC': '2026-03-09T00:00:00Z'})
        self.assertIsNone(quota.queued_snapshot(self.store.get_event('queued'), 'bot', pending))
        self.now -= timedelta(minutes=2)
        self.assertFalse(admit('rolled-back')['quota']['accepted'])
        self.now += timedelta(minutes=2)
        self.assertTrue(admit('new')['quota']['accepted'])
        self.assertEqual([(r['window_start'], r['used']) for r in self.store.list_limits()
                          if r['scope'] == 'source'],
                         [('2026-03-08T00:00:00Z', 0), ('2026-03-09T00:00:00Z', 1)])

    def test_verified_new_day_cannot_start_previous_reservation(self):
        self.now = datetime(2026, 3, 8, 23, 59, tzinfo=timezone.utc)
        quota = Quota(self.store, LIMITS, clock=lambda: self.now, elapsed=lambda: self.tick)
        for event in ('queued', 'fresh'):
            self.store.record_event(event, 'synthetic', 'sender', self.ref, event, 'external',
                                    received_at=self.now.isoformat(), thread_id='thread')
        key, started = self.store.event_thread('queued')
        args = dict(bot='bot', thread=key, thread_started_at=datetime.fromisoformat(started), amounts=USAGE)
        pending = quota.admit_event_route('queued', 'wake', 'wake', **args)
        self.assertTrue(pending['quota']['accepted'])
        self.assertIsNotNone(quota.queued_snapshot(self.store.get_event('queued'), 'bot', pending))
        self.now += timedelta(minutes=2)
        self.tick += 120
        self.assertIsNone(quota.queued_snapshot(self.store.get_event('queued'), 'bot', pending))
        fresh = quota.admit_event_route('fresh', 'wake', 'wake', **args)
        self.assertTrue(fresh['quota']['accepted'])
        self.assertIsNotNone(quota.queued_snapshot(self.store.get_event('fresh'), 'bot', fresh))

    def test_same_window_unknown_spend_keeps_automatic_work_restricted(self):
        quota = self.quota()
        for name in ('paid', 'unknown', 'next'):
            self.event(name)
        paid = self.admit(quota, 'paid')
        self.assertTrue(paid['quota']['accepted'])
        charge = next(b for b in paid['usage_buckets'] if b['scope'] == 'global' and b['metric'] == 'tokens')
        self.store.record_event_usage('unknown', 'execution', [{**charge, 'amount': None}])
        original = quota.status()
        self.assertFalse(original['tripped'])
        self.assertFalse(self.admit(quota, 'next')['quota']['accepted'])
        self.assertEqual(quota.status(), original)

    def test_non_ascii_source_keeps_using_its_verified_balance(self):
        quota = self.quota()
        for name in ('paid', 'also-paid'):
            self.store.record_event(name, '合成来源', 'sender', self.ref, name, 'external')
            self.assertTrue(self.admit(quota, name)['quota']['accepted'])
        self.assertEqual([(r['key'], r['used']) for r in self.store.list_limits() if r['scope'] == 'source'],
                         [('合成来源', 2)])

    def test_unmatched_positive_balance_cannot_grant_another_admission(self):
        self.event('paid')
        self.event('next')
        quota = self.quota()
        self.assertTrue(self.admit(quota, 'paid')['quota']['accepted'])
        old = self.store.list_limits()
        with self.store._write():
            self.store._conn.execute("DELETE FROM event_operations WHERE kind='quota' AND event_id='paid'")
        self.assertFalse(self.admit(quota, 'next')['quota']['accepted'])
        self.assertEqual(self.store.list_limits(), old)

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
    q = Quota(store, limits, tz='America/New_York', clock=lambda: now, probe=ExitAt(), elapsed=lambda: 0)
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
