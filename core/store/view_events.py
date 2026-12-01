"""Durable, transactional event facts and pending index exports."""
import json

from .sqlite import StoreError


class ViewEvents:
    def __init__(self, store):
        self.store, self.db = store, store._conn

    def _exists(self):
        with self.store._lock:
            return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='view_events'").fetchone() is not None

    def _ensure(self):
        with self.store._write():
            self.db.execute("""CREATE TABLE IF NOT EXISTS view_events (
                event_id TEXT PRIMARY KEY REFERENCES events(id),
                destination TEXT NOT NULL, kind TEXT NOT NULL, record TEXT NOT NULL,
                refs TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('pending','done'))
            )""")

    def content_exists(self, ref):
        with self.store._lock:
            row = self.db.execute('SELECT path FROM content_objects WHERE sha256=?', (ref['sha256'],)).fetchone()
            return row is not None and row['path'] == ref['path']

    def stage(self, event_id, destination, kind, record, refs):
        self._ensure()
        value = (destination, kind, record, json.dumps(refs, ensure_ascii=False, separators=(',', ':')))
        with self.store._write():
            row = self.db.execute('SELECT destination,kind,record,refs FROM view_events WHERE event_id=?',
                                  (event_id,)).fetchone()
            if row is not None:
                if tuple(row) != value:
                    raise StoreError('CONFLICT', 'index event already staged with different data')
                return False
            self.db.execute('INSERT INTO view_events VALUES(?,?,?,?,?,?)', (event_id, *value, 'pending'))
            return True

    def pending(self):
        if not self._exists():
            return None
        with self.store._lock:
            row = self.db.execute("SELECT rowid AS seq,* FROM view_events WHERE state='pending' ORDER BY rowid LIMIT 1").fetchone()
        return dict(row) if row else None

    def records(self, item):
        with self.store._lock:
            result = self.db.execute('SELECT record FROM view_events WHERE destination=? AND kind=? AND rowid<=? ORDER BY rowid',
                                     (item['destination'], item['kind'], item['seq'])).fetchall()
        return [row['record'] for row in result]

    def finish(self, event_id):
        with self.store._write():
            self.db.execute("UPDATE view_events SET state='done' WHERE event_id=? AND state='pending'", (event_id,))

    def references(self, event_id):
        if not self._exists():
            return []
        with self.store._lock:
            row = self.db.execute('SELECT record,refs FROM view_events WHERE event_id=?', (event_id,)).fetchone()
        return [] if row is None else [{'path': path, 'record': row['record']} for path in json.loads(row['refs'])]
