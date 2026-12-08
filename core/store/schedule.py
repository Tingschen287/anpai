"""Schedule configuration, delivery attempts and confirmation watermarks."""
from datetime import UTC, datetime, timedelta

from .schedule_rules import utc_stamp
from .sqlite import StoreError


_COLUMNS = 'id,kind,schedule,timezone,revision,last_confirmed_nominal_utc'
_ATTEMPT_FIELDS = 'plan_id,nominal_utc,number,at_utc,result,event_id,retry_dropped'
_MAX_ATTEMPTS = 4
_RETRY_DELAY = timedelta(seconds=60)
_PLAN_CHANGED = 'PLAN_CHANGED'
_DROP_CHECK = "CHECK(retry_dropped IS NULL OR retry_dropped IN ('PLAN_CHANGED'))"


def _attempt_timestamp(instant):
    # Fixed precision keeps deadlines comparable in SQLite, including exact seconds.
    return instant.astimezone(UTC).isoformat(timespec='microseconds')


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
                    updated_utc TEXT,
                    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
                    last_confirmed_nominal_utc TEXT
                )""")
            columns = {row['name'] for row in self.db.execute('PRAGMA table_info(schedule_plans)')}
            if 'updated_utc' not in columns:
                # Ledgers written before plans could change never updated one.
                self.db.execute('ALTER TABLE schedule_plans ADD COLUMN updated_utc TEXT')
            self.db.execute(f"""
                CREATE TABLE IF NOT EXISTS schedule_attempts (
                    seq INTEGER PRIMARY KEY,
                    plan_id TEXT NOT NULL REFERENCES schedule_plans(id),
                    nominal_utc TEXT NOT NULL,
                    number INTEGER NOT NULL CHECK(number BETWEEN 1 AND 4),
                    at_utc TEXT NOT NULL,
                    result TEXT CHECK(result IN ('failed','ack_lost','confirmed','exhausted')),
                    event_id TEXT REFERENCES events(id),
                    retry_at TEXT,
                    revision INTEGER,
                    retry_dropped TEXT {_DROP_CHECK},
                    UNIQUE(plan_id,nominal_utc,number)
                )""")
            # Ledgers written before attempts recorded their plan revision keep every
            # plan, Event and attempt; only the two new columns are added.
            attempt_columns = {row['name'] for row in self.db.execute('PRAGMA table_info(schedule_attempts)')}
            for name, definition in (('revision', 'INTEGER'), ('retry_dropped', f'TEXT {_DROP_CHECK}')):
                if name not in attempt_columns:
                    self.db.execute(f'ALTER TABLE schedule_attempts ADD COLUMN {name} {definition}')
            self.db.execute("""CREATE INDEX IF NOT EXISTS schedule_attempts_retry
                ON schedule_attempts(retry_at) WHERE retry_at IS NOT NULL""")
            self.db.execute("""CREATE INDEX IF NOT EXISTS schedule_attempts_pending
                ON schedule_attempts(seq) WHERE result IS NULL""")

    def create(self, plan, created_utc):
        with self.store._write():
            inserted = self.db.execute("""
                INSERT INTO schedule_plans(id,kind,schedule,timezone,created_utc)
                VALUES(:id,:kind,:schedule,:timezone,:created_utc)
                ON CONFLICT(id) DO NOTHING""", {**plan, 'created_utc': created_utc}).rowcount
            if not inserted:
                raise StoreError('CONFLICT')
            return self.get(plan['id'])

    def update(self, plan_id, fields, expected_revision, updated_utc):
        """Replace a plan's definition under its revision; one transaction with the retry drop."""
        with self.store._write():
            row = self.db.execute('SELECT revision FROM schedule_plans WHERE id=?', (plan_id,)).fetchone()
            if row is None:
                raise StoreError('NOT_FOUND')
            if row['revision'] != expected_revision:
                raise StoreError('CONFLICT')
            self.db.execute("""
                UPDATE schedule_plans SET kind=:kind,schedule=:schedule,timezone=:timezone,
                       revision=revision+1,updated_utc=:updated_utc WHERE id=:id AND revision=:expected""",
                {**fields, 'id': plan_id, 'updated_utc': updated_utc, 'expected': expected_revision})
            # A retry still owed for the previous definition can no longer produce that
            # definition's event, so it ends here with the reason on record. An attempt
            # already in flight keeps running and is settled under its own revision.
            self.db.execute("""
                UPDATE schedule_attempts SET retry_at=NULL,retry_dropped=:reason
                WHERE plan_id=:id AND retry_at IS NOT NULL""",
                {'id': plan_id, 'reason': _PLAN_CHANGED})
            return self.get(plan_id)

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
        # A selected slot survives restart even when it never gets an ACK. A changed
        # plan is scanned from its change, like a new plan from its registration.
        with self.store._lock:
            return [dict(row) for row in self.db.execute("""
                SELECT id,kind,schedule,timezone,revision,
                       max(created_utc, coalesce(updated_utc, ''),
                           coalesce(last_confirmed_nominal_utc, ''),
                           coalesce((SELECT max(nominal_utc) FROM schedule_attempts
                                     WHERE plan_id=p.id), '')) AS after_utc
                FROM schedule_plans p ORDER BY p.rowid""")]

    def attempts_page(self, plan_id, nominal_utc, after, limit):
        self.get(plan_id)
        if after >= 2**63 - 1:
            return {'items': [], 'next_after': None}
        where = ' AND nominal_utc=?' if nominal_utc is not None else ''
        filters = [] if nominal_utc is None else [nominal_utc]
        with self.store._lock:
            found = self.db.execute(f"""
                SELECT seq,{_ATTEMPT_FIELDS} FROM schedule_attempts
                WHERE plan_id=? AND seq>? AND result IS NOT NULL{where}
                ORDER BY seq LIMIT ?""", (plan_id, after, *filters, limit + 1)).fetchall()
        items = [dict(row) for row in found[:limit]]
        for item in items:
            item.pop('seq')
            if item['retry_dropped'] is None:
                # Only an attempt whose retry was dropped says so; other records are unchanged.
                item.pop('retry_dropped')
            item['at_utc'] = utc_stamp(datetime.fromisoformat(item['at_utc']))
        return {'items': items, 'next_after': found[limit - 1]['seq'] if len(found) > limit else None}

    def due_retries(self, through):
        with self.store._lock:
            return [(row['plan_id'], row['nominal_utc']) for row in self.db.execute("""
                SELECT plan_id,nominal_utc FROM schedule_attempts
                WHERE retry_at<=? ORDER BY retry_at,seq""", (_attempt_timestamp(through),))]

    def next_retry(self, after):
        with self.store._lock:
            deadline = self.db.execute("SELECT min(retry_at) FROM schedule_attempts WHERE retry_at>?",
                                       (_attempt_timestamp(after),)).fetchone()[0]
        return datetime.fromisoformat(deadline) if deadline is not None else None

    def claim_attempt(self, plan_id, nominal_utc, at, *, retry, revision=None):
        at_utc = _attempt_timestamp(at)
        with self.store._write():
            current = self.db.execute('SELECT revision FROM schedule_plans WHERE id=?',
                                      (plan_id,)).fetchone()
            # The scan read this definition before a change landed; the changed plan
            # is scanned from its change instead of firing or retrying the old slot.
            if current is None or revision is not None and current['revision'] != revision:
                return None
            previous = self.db.execute("""
                SELECT seq,number,retry_at,revision FROM schedule_attempts
                WHERE plan_id=? AND nominal_utc=? ORDER BY number DESC LIMIT 1
                """, (plan_id, nominal_utc)).fetchone()
            number, claimed = 1, current['revision']
            if retry:
                if previous is None or previous['retry_at'] is None or previous['retry_at'] > at_utc:
                    return None
                # A retry continues the definition its attempt was claimed under. The
                # change voided it (see update); it is never rebuilt from a newer one.
                if previous['revision'] not in (None, current['revision']):
                    return None
                self.db.execute("UPDATE schedule_attempts SET retry_at=NULL WHERE seq=?", (previous['seq'],))
                number, claimed = previous['number'] + 1, previous['revision'] or current['revision']
            elif previous is not None:
                return None
            return self.db.execute("""
                INSERT INTO schedule_attempts(plan_id,nominal_utc,number,at_utc,revision) VALUES(?,?,?,?,?)
                """, (plan_id, nominal_utc, number, at_utc, claimed)).lastrowid

    def recover_attempts(self):
        with self.store._write():
            pending = self.db.execute("SELECT seq FROM schedule_attempts WHERE result IS NULL").fetchall()
            for row in pending:
                self.finish_attempt(row['seq'])

    def finish_attempt(self, seq, acked_event_id=None):
        with self.store._write():
            attempt = self.db.execute("""
                SELECT plan_id,nominal_utc,number,at_utc,revision FROM schedule_attempts
                WHERE seq=? AND result IS NULL""", (seq,)).fetchone()
            if attempt is None:
                raise StoreError('CONFLICT')
            plan_id, nominal_utc, number = attempt['plan_id'], attempt['nominal_utc'], attempt['number']
            at_utc = attempt['at_utc']
            event_id = self._event_id(f'{plan_id}:{nominal_utc}')
            retry_at = dropped = None
            if acked_event_id is not None and event_id == acked_event_id:
                result = 'confirmed'
                self.db.execute("""
                    UPDATE schedule_plans SET last_confirmed_nominal_utc=?
                    WHERE id=? AND (last_confirmed_nominal_utc IS NULL OR last_confirmed_nominal_utc < ?)
                    """, (nominal_utc, plan_id, nominal_utc))
            elif number == _MAX_ATTEMPTS:
                result = 'exhausted'
            else:
                result = 'ack_lost' if event_id is not None else 'failed'
                if self._definition_replaced(plan_id, attempt['revision']):
                    # Settled under the revision it was claimed with. That definition was
                    # replaced meanwhile, so its slot is not retried, never with the newer one.
                    dropped = _PLAN_CHANGED
                else:
                    retry_at = _attempt_timestamp(datetime.fromisoformat(at_utc) + _RETRY_DELAY)
            self.db.execute("""
                UPDATE schedule_attempts SET result=?,event_id=?,retry_at=?,retry_dropped=? WHERE seq=?
                """, (result, event_id, retry_at, dropped, seq))
            return result == 'confirmed'

    def _definition_replaced(self, plan_id, revision):
        # Attempts claimed before revisions were recorded have nothing to compare against.
        if revision is None:
            return False
        row = self.db.execute('SELECT revision FROM schedule_plans WHERE id=?', (plan_id,)).fetchone()
        return row is None or row['revision'] != revision

    def _event_id(self, dedupe_key):
        row = self.db.execute("SELECT id FROM events WHERE source='schedule' AND dedupe_key=?",
                              (dedupe_key,)).fetchone()
        return row['id'] if row else None

    def event_by_key(self, dedupe_key):
        with self.store._lock:
            event_id = self._event_id(dedupe_key)
            return self.store.get_event(event_id) if event_id else None
