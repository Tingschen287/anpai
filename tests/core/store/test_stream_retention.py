"""Persistent stream retention, migration and restart boundaries."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.api.events import APIError
from core.backend.events import StoreEvents, ledger
from core.store import Store, StoreError


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'ledger.sqlite3'

    def test_pruning_cursor_boundary_restart_and_smaller_startup_limit(self):
        with Store(self.path, epoch='one', stream_max_events=3) as store:
            for n in range(5):
                store.append_stream_event('session.output', {'n': n})
            self.assertEqual([e['seq'] for e in store.stream_events(after=2)['items']], [3, 4, 5])
            for after in (0, 1):
                with self.assertRaises(StoreError) as error:
                    store.stream_events(after=after)
                self.assertEqual(error.exception.code, 'CURSOR_EXPIRED')
            with self.assertRaises(StoreError) as error:
                store.stream_events(after=6)
            self.assertEqual(error.exception.code, 'INVALID_REQUEST')
            page = store.stream_events(after=2, limit=2)
            self.assertEqual(page['next_after'], 4)
            self.assertEqual([e['seq'] for e in store.stream_events(after=page['next_after'])['items']], [5])
        with Store(self.path, epoch='one', stream_max_events=2) as store:
            events = StoreEvents(store, {})
            self.assertEqual(events.snapshot()['high_watermark'], 5)
            with self.assertRaises(APIError) as error:
                events.page(2, 50, 'one')
            self.assertEqual((error.exception.status, error.exception.code), (410, 'CURSOR_EXPIRED'))
            self.assertEqual([e['seq'] for e in events.page(3, 50, 'one')['items']], [4, 5])
            self.assertEqual(store.prune_stream_events(), 0)

    def test_rollback_keeps_stream_floor_and_panel_together(self):
        with Store(self.path, epoch='one', stream_max_events=1) as store:
            panel = {'plugin_id': 'a', 'panel': {'id': 'b', 'value': 1}}
            store.append_stream_event('panel.updated', panel)
            with self.assertRaisesRegex(RuntimeError, 'rollback'):
                with store._write():
                    store.append_stream_event('panel.updated', {'plugin_id': 'a', 'panel': {'id': 'b', 'value': 2}})
                    raise RuntimeError('rollback')
            self.assertEqual(store.stream_panel('a', 'b')['value'], 1)
            self.assertEqual([e['seq'] for e in store.stream_events(after=0)['items']], [1])
            store.append_stream_event('session.output', {})
            self.assertEqual(store.stream_panel('a', 'b')['value'], 1)
            with self.assertRaises(StoreError):
                store.stream_events(after=0)

    def test_epoch_change_does_not_invent_retention_gap(self):
        store = ledger(self.tmp.name, stream_max_events=2)
        old = store.epoch
        for n in range(4):
            store.append_stream_event('session.output', {'n': n})
        store.close()
        store = ledger(self.tmp.name, stream_max_events=2)
        self.assertEqual(store.epoch, old)
        store.close()
        Path(self.tmp.name, 'ledger.epoch').unlink()
        with ledger(self.tmp.name, stream_max_events=2) as store:
            self.assertNotEqual(store.epoch, old)
            store.append_stream_event('session.output', {'n': 'new'})
            self.assertEqual([e['seq'] for e in store.stream_events(after=0)['items']], [5])
            with self.assertRaises(StoreError) as error:
                store.stream_events(after=4, epoch=old)
            self.assertEqual(error.exception.code, 'CURSOR_EXPIRED')
            store.append_stream_event('session.output', {'n': 2})
            store.append_stream_event('session.output', {'n': 3})
            with self.assertRaises(StoreError) as error:
                store.stream_events(after=0)
            self.assertEqual(error.exception.code, 'CURSOR_EXPIRED')
            self.assertEqual([e['seq'] for e in store.stream_events(after=5)['items']], [6, 7])

    def test_v2_upgrade_backups_and_preserves_latest_panels(self):
        root = Path(__file__).resolve().parents[3]
        with sqlite3.connect(self.path) as db:
            db.executescript((root / 'contracts/store.sql').read_text())
            db.executescript((root / 'core/store/m3.sql').read_text())
            db.execute("INSERT INTO schema_migrations VALUES(2,'m3-1','2026-11-10T00:00:00Z')")
            db.execute('PRAGMA user_version=2')
            db.execute("INSERT INTO stream_events(epoch,type,data) VALUES('one','panel.updated',?)",
                       ('{"plugin_id":"a","panel":{"id":"b","value":1}}',))
            db.execute("INSERT INTO stream_events(epoch,type,data) VALUES('one','panel.updated',?)",
                       ('{"plugin_id":"a","panel":{"id":"b","value":2}}',))
            db.execute("INSERT INTO stream_events(epoch,type,data) VALUES('one','session.output','{}')")
        with Store(self.path, epoch='one', stream_max_events=1) as store:
            self.assertEqual(store.stream_panel('a', 'b')['value'], 2)
            self.assertEqual([e['seq'] for e in store.stream_events(after=2)['items']], [3])
        copies = list(self.path.parent.glob('ledger.sqlite3.v2-*.backup'))
        self.assertEqual(len(copies), 1)
        with sqlite3.connect(copies[0]) as backup:
            self.assertEqual(backup.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertEqual(backup.execute('SELECT count(*) FROM stream_events').fetchone()[0], 3)

    def test_invalid_retention_limit_rejected(self):
        for value in (0, -1, True, 1.5, '2'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Store(self.path, stream_max_events=value)

    def test_seven_day_expiry_keeps_high_watermark_even_when_empty(self):
        with Store(self.path, epoch='one', stream_max_events=10) as store:
            with patch('core.store.sqlite._now', return_value='2026-01-01T00:00:00Z'):
                store.append_stream_event('session.output', {'n': 1})
            with patch('core.store.sqlite._now', return_value='2026-01-08T00:00:00Z'):
                self.assertEqual([e['seq'] for e in store.stream_events(after=0)['items']], [1])
            with patch('core.store.sqlite._now', return_value='2026-01-08T00:00:01Z'):
                with self.assertRaises(StoreError) as error:
                    store.stream_events(after=0)
                self.assertEqual(error.exception.code, 'CURSOR_EXPIRED')
                self.assertEqual(store._conn.execute('SELECT count(*) FROM stream_events').fetchone()[0], 0)
                self.assertEqual(store._conn.execute('SELECT floor FROM stream_retention').fetchone()[0], 1)
                self.assertEqual(store.stream_events(after=1)['items'], [])
                self.assertEqual(StoreEvents(store, {}).snapshot()['high_watermark'], 1)
                self.assertEqual(store.event_snapshot()['high_watermark'], 1)
                store.append_stream_event('session.output', {'n': 2})
                self.assertEqual([e['seq'] for e in store.stream_events(after=1)['items']], [2])
        with Store(self.path, epoch='one', stream_max_events=10) as store:
            self.assertEqual(store.stream_high_watermark(), 2)
            with self.assertRaises(StoreError) as error:
                store.stream_events(after=0)
            self.assertEqual(error.exception.code, 'CURSOR_EXPIRED')

    def test_clock_rollback_does_not_prune_a_newer_prefix(self):
        with Store(self.path, epoch='one', stream_max_events=10) as store:
            with patch('core.store.sqlite._now', return_value='2026-01-08T00:00:00Z'):
                store.append_stream_event('session.output', {'n': 1})
            with patch('core.store.sqlite._now', return_value='2026-01-01T00:00:00Z'):
                store.append_stream_event('session.output', {'n': 2})
            with patch('core.store.sqlite._now', return_value='2026-01-09T00:00:00Z'):
                self.assertEqual([e['seq'] for e in store.stream_events(after=0)['items']], [1, 2])


if __name__ == '__main__':
    unittest.main()
