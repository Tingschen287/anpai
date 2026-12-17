"""Append-only ledger of the owner's own acceptance verdict on a task.

A reviewer bot's verdict lives in `reviews`; the person in the signed window records here, so the two
kinds of record never mix. One row per (task, revision, run watermark): the same hand-back cannot be
concluded twice, and a verdict names the hand-back it was made for.
"""
import re


VERDICTS = ('accept', 'rework')
TASK_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
MAX_REASON_BYTES = 4096
COLUMNS = ('id', 'task_id', 'revision', 'verdict', 'reason', 'decided_by', 'decided_at', 'run_watermark')
SETTLED = ('done', 'dropped')
UNSETTLED = ('queued', 'running', 'unknown')
# The hand-back actually persisted for a run's turn, as the product links it: a message of kind
# handoff in the run's session, tied to that turn in the idempotency ledger.
_HANDOFF = """SELECT 1 FROM messages m JOIN session_messages sm ON sm.mid=m.mid
    JOIN idempotency i ON i.key=m.mid JOIN runs r ON r.session_id=sm.session_id AND r.id=?
    WHERE m.kind='handoff' AND i.principal='@anpai-turns' AND i.method='INTERNAL'
      AND i.path='/messages/turn' AND json_extract(i.response,'$.turn_id')=r.id LIMIT 1"""


def valid_input(task_id, revision, verdict, reason, run_watermark):
    """A rework verdict must carry a non-blank reason; accept may carry none."""
    try:
        return (isinstance(task_id, str) and TASK_ID.fullmatch(task_id) is not None
                and type(revision) is int and revision >= 1
                and type(run_watermark) is int and run_watermark >= 0
                and verdict in VERDICTS and isinstance(reason, str)
                and (verdict != 'rework' or bool(reason.strip()))
                and len(reason.encode('utf-8')) <= MAX_REASON_BYTES)
    except UnicodeError:
        return False


def runs_of(store, task_id):
    """Every run of the task in insertion order; the last one carries the current watermark."""
    with store._lock:
        return [dict(row) for row in store._conn.execute(
            'SELECT rowid AS n,id,status FROM runs WHERE task_id=? ORDER BY rowid', (task_id,))]


def has_handoff(store, run_id):
    with store._lock:
        return store._conn.execute(_HANDOFF, (run_id,)).fetchone() is not None


def hand_back(store, task_id):
    """(revision, run watermark) of the hand-back the owner may rule on, or None.

    The newest run must have handed back for real and nothing may still be running: a run that merely
    stopped, or one that failed to start, is not a hand-back.
    """
    task = store.get_task(task_id)
    if task['state'] in SETTLED:
        return None
    found = runs_of(store, task_id)
    if not found or any(run['status'] in UNSETTLED for run in found):
        return None
    if not has_handoff(store, found[-1]['id']):
        return None
    return task['revision'], found[-1]['n']


class OwnerReviewLedger:
    def __init__(self, store):
        self.store = store
        self.db = store._conn
        with store._write():
            self.db.execute("""CREATE TABLE IF NOT EXISTS owner_reviews (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
                revision INTEGER NOT NULL CHECK(revision>0),
                verdict TEXT NOT NULL CHECK(verdict IN ('accept','rework')),
                reason TEXT NOT NULL,
                decided_by TEXT NOT NULL REFERENCES owner_principals(principal_id),
                decided_at TEXT NOT NULL,
                run_watermark INTEGER NOT NULL CHECK(run_watermark>=0),
                UNIQUE(task_id, revision, run_watermark))""")
            self.db.execute('CREATE INDEX IF NOT EXISTS owner_reviews_task ON owner_reviews(task_id)')
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_owner_review BEFORE UPDATE ON owner_reviews
                BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END""")
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS no_delete_owner_review BEFORE DELETE ON owner_reviews
                BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END""")

    def watermark(self, task_id):
        with self.store._lock:
            return self.db.execute('SELECT COALESCE(max(rowid),0) FROM runs WHERE task_id=?',
                                   (task_id,)).fetchone()[0]

    def settled(self, task_id, revision, watermark):
        with self.store._lock:
            return self.db.execute(
                'SELECT 1 FROM owner_reviews WHERE task_id=? AND revision=? AND run_watermark=? LIMIT 1',
                (task_id, revision, watermark)).fetchone() is not None

    def append(self, record):
        with self.store._write():
            self.db.execute('INSERT INTO owner_reviews VALUES(?,?,?,?,?,?,?,?)',
                            tuple(record[name] for name in COLUMNS))

    def page(self, task_id, after, limit):
        with self.store._lock:
            found = [dict(row) for row in self.db.execute(
                'SELECT rowid AS n,* FROM owner_reviews WHERE task_id=? AND rowid>? ORDER BY rowid LIMIT ?',
                (task_id, after, limit + 1))]
        items = [{name: row[name] for name in COLUMNS} for row in found[:limit]]
        return items, (found[limit - 1]['n'] if len(found) > limit else None)
