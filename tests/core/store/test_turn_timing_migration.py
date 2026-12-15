"""Turn timing upgrades preserve legacy data and bootstrap the same guards."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from core.store import Store, StoreError

SQL = Path(__file__).resolve().parents[3] / 'contracts' / 'store.sql'
STARTED = '2026-11-09T08:00:00.123+08:00'
ENDED = '2026-11-09T00:01:12.523Z'
TIMING = {'ended_at': ENDED, 'duration_ms': 72400, 'duration_source': 'service'}


class TurnTimingMigrationTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'ledger.db'

    def schema_version(self, store):
        return store._conn.execute('PRAGMA user_version').fetchone()[0]

    def test_cold_boot_and_reopen_keep_timing_immutable(self):
        with Store(self.path, turn_clock=lambda: ENDED) as store:
            self.assertEqual(self.schema_version(store), 4)
            self.seed(store._conn)
            turn = store.create_turn('new', 'session', started_at=STARTED)
            self.assertEqual(store.turn_timing(turn, None), TIMING)
            terminal = store.transition_turn('new', 'succeeded', timing=TIMING)
            self.assertEqual(terminal, {**turn, **TIMING, 'state': 'succeeded'})
        with Store(self.path) as reopened:
            self.assertEqual(reopened.get_turn('new'), terminal)
            with self.assertRaisesRegex(StoreError, 'CONFLICT'):
                reopened.transition_turn('new', 'succeeded', timing={**TIMING, 'duration_ms': 1})
            self.assertEqual(reopened.get_turn('new'), terminal)
            self.assertEqual(list(reopened._conn.execute('PRAGMA foreign_key_check')), [])
        self.assertFalse(list(self.path.parent.glob('*.v3-*.backup')))

    def test_refuses_a_schema_newer_than_turn_timing(self):
        with Store(self.path) as store:
            store._conn.execute('PRAGMA user_version=5')
        with self.assertRaises(StoreError) as error:
            Store(self.path)
        self.assertEqual(error.exception.code, 'UNSUPPORTED_VERSION')

    def test_legacy_v1_and_v3_rows_remain_unmeasured_across_upgrade_and_reopen(self):
        for version in (1, 3):
            with self.subTest(version=version):
                path = self.path.with_name(f'legacy-{version}.db')
                if version == 1:
                    script = SQL.read_text(encoding='utf-8')
                    before, rest = script.split('-- BEGIN TURN TIMING\n', 1)
                    _, after = rest.split('-- END TURN TIMING\n', 1)
                    with closing(sqlite3.connect(path)) as conn:
                        conn.executescript(before + after)
                else:
                    # Reconstruct the pre-timing schema from the current store.
                    with Store(path) as store:
                        store._conn.executescript("""
                            DROP TRIGGER turn_timing_immutable;
                            ALTER TABLE session_turns DROP COLUMN duration_source;
                            ALTER TABLE session_turns DROP COLUMN duration_ms;
                            ALTER TABLE session_turns DROP COLUMN ended_at;
                            DELETE FROM schema_migrations WHERE version=4;
                            PRAGMA user_version=3;
                        """)
                with closing(sqlite3.connect(path)) as conn, conn:
                    self.seed(conn)
                    for state in ('succeeded', 'unknown', 'cancel_pending'):
                        conn.execute("""INSERT INTO session_turns VALUES
                            (?,?,'running',?)""", (state, f'session-{state}', STARTED))
                        conn.execute("UPDATE session_turns SET state=? WHERE id=?", (state, state))

                for _ in range(2):
                    with Store(path) as store:
                        self.assertEqual(self.schema_version(store), 4)
                        self.assertEqual(store._conn.execute(
                            "SELECT count(*) FROM schema_migrations WHERE version=4 AND checksum='turn-timing-1'"
                        ).fetchone()[0], 1)
                        for state in ('succeeded', 'unknown', 'cancel_pending'):
                            self.assertEqual(store.get_turn(state), {
                                'id': state, 'session_id': f'session-{state}', 'state': state, 'started_at': STARTED,
                            })
                        with self.assertRaisesRegex(StoreError, 'CONFLICT'):
                            store.transition_turn('succeeded', 'succeeded', timing=TIMING)
                        self.assertEqual(list(store._conn.execute('PRAGMA foreign_key_check')), [])

                backups = list(path.parent.glob(f'{path.name}.v{version}-*.backup'))
                self.assertEqual(len(backups), 1)
                with closing(sqlite3.connect(backups[0])) as old:
                    self.assertEqual(old.execute('PRAGMA user_version').fetchone()[0], version)
                    self.assertEqual(len(old.execute('PRAGMA table_info(session_turns)').fetchall()), 4)

    def seed(self, conn):
        conn.execute("INSERT INTO bots VALUES('fixture-bot','Fixture',1,'{}')")
        conn.execute("INSERT INTO bot_versions VALUES('fixture-bot',1,?,'now')", ('a' * 64,))
        for sid in ('session', 'session-succeeded', 'session-unknown', 'session-cancel_pending'):
            conn.execute("""INSERT INTO sessions VALUES
                (?,'fixture-bot',1,'fixture',NULL,'idle','human','fixture','fixture')""", (sid,))
            conn.execute('INSERT INTO input_resources(id,connector_id) VALUES(?,?)', (sid, 'fixture'))
            conn.execute('INSERT INTO session_input_resources VALUES(?,?)', (sid, sid))
