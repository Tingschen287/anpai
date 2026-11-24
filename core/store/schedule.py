"""Plan configuration and the delivery watermark stored with the event ledger."""
from .sqlite import StoreError


_COLUMNS = 'id,kind,schedule,timezone,revision,last_confirmed_nominal_utc'


class ScheduleLedger:
    def __init__(self, store):
        self.store, self.db = store, store._conn
        with store._write():
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS schedule_plans (
                    id TEXT PRIMARY KEY NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('daily','weekly','health','pull')),
                    schedule TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    created_utc TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
                    last_confirmed_nominal_utc TEXT
                )""")

    def create(self, plan, created_utc):
        with self.store._write():
            inserted = self.db.execute("""
                INSERT INTO schedule_plans(id,kind,schedule,timezone,created_utc)
                VALUES(:id,:kind,:schedule,:timezone,:created_utc)
                ON CONFLICT(id) DO NOTHING""", {**plan, 'created_utc': created_utc}).rowcount
            if not inserted:
                raise StoreError('CONFLICT')
            return self.get(plan['id'])

    def get(self, plan_id):
        with self.store._lock:
            row = self.db.execute(f'SELECT {_COLUMNS} FROM schedule_plans WHERE id=?', (plan_id,)).fetchone()
            if row is None:
                raise StoreError('NOT_FOUND')
            return dict(row)

    def page(self, after, limit):
        # SQLite LIMIT/OFFSET consume signed 64-bit integers. A cursor beyond
        # SQLite's largest rowid is a valid empty page.
        if after >= 2**63 - 1:
            return {'items': [], 'next_after': None}
        with self.store._lock:
            found = self.db.execute(f'SELECT rowid,{_COLUMNS} FROM schedule_plans '
                                    'WHERE rowid>? ORDER BY rowid LIMIT ?', (after, limit + 1)).fetchall()
        next_after = found[limit - 1]['rowid'] if len(found) > limit else None
        items = [{key: row[key] for key in row.keys() if key != 'rowid'} for row in found[:limit]]
        return {'items': items, 'next_after': next_after}

    def scan_plans(self):
        # The cursor can lag or be lost when the service stops. The durable
        # confirmation is written with the Event, and bounds every new scan.
        with self.store._lock:
            return [dict(row) for row in self.db.execute("""
                SELECT id,kind,schedule,timezone,coalesce(last_confirmed_nominal_utc,created_utc) AS after_utc
                FROM schedule_plans ORDER BY rowid""")]

    def event_by_key(self, dedupe_key):
        with self.store._lock:
            row = self.db.execute("SELECT id FROM events WHERE source='schedule' AND dedupe_key=?",
                                  (dedupe_key,)).fetchone()
            return self.store.get_event(row['id']) if row else None

    def confirm(self, plan_id, nominal_utc):
        with self.store._write():
            updated = self.db.execute("""
                UPDATE schedule_plans SET last_confirmed_nominal_utc=?
                WHERE id=? AND coalesce(last_confirmed_nominal_utc,created_utc) < ?
                """, (nominal_utc, plan_id, nominal_utc)).rowcount
            if not updated:
                raise StoreError('CONFLICT')
