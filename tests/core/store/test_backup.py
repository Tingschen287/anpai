"""Daily ledger backups: one copy per start, seven kept, readable and owner-only."""
import logging
import sqlite3
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.store import Store
from core.store.backup import existing

DAY = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = self.dir / "ledger.sqlite3"
        self.store = self.open()

    def open(self, path=None):
        store = Store(path or self.db, epoch="backup-test")
        self.addCleanup(store.close)
        return store

    def test_first_start_writes_one_backup(self):
        copies = existing(self.dir / "backups")
        self.assertEqual(len(copies), 1)
        self.assertRegex(copies[0].name, r"^ledger-\d{8}\.sqlite$")
        self.assertEqual(stat.S_IMODE(copies[0].stat().st_mode), 0o600)
        self.assertIsNone(self.store.daily_backup(), "the one copy is today's")

    def test_same_day_restart_does_not_repeat(self):
        self.assertEqual(len(existing(self.dir / "backups")), 1)
        self.store.close()
        self.store = self.open()
        self.assertEqual(len(existing(self.dir / "backups")), 1)

    def test_keeps_newest_seven_and_drops_the_oldest(self):
        copies = self.dir / "copies"
        for day in range(8):
            self.assertIsNotNone(self.store.daily_backup(copies, now=DAY + timedelta(days=day)))
        self.assertEqual([path.name for path in existing(copies)],
                         [f"ledger-202611{day:02d}.sqlite" for day in range(11, 18)])

    def test_backup_opens_and_holds_the_same_rows(self):
        self.store.create_bot("lead", "Lead", {"model": "claude"}, created_at="2026-11-10T00:00:00Z")
        copy = self.store.daily_backup(self.dir / "copies", now=DAY)
        source = sqlite3.connect(str(self.db))
        try:
            expected = source.execute("SELECT id,name,version,definition FROM bots").fetchall()
        finally:
            source.close()
        backup = sqlite3.connect(str(copy))
        try:
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(backup.execute("SELECT id,name,version,definition FROM bots").fetchall(), expected)
        finally:
            backup.close()
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)

    def test_broken_backup_logs_and_still_opens(self):
        data = self.dir / "sub"
        data.mkdir()
        (data / "backups").write_text("not a directory", encoding="utf-8")
        with self.assertLogs("core.store.sqlite", logging.WARNING):
            store = self.open(data / "ledger.sqlite3")
        store.create_bot("lead", "Lead", {"model": "claude"})
        self.assertEqual(store.get_bot("lead")["name"], "Lead")


if __name__ == "__main__":
    unittest.main()
