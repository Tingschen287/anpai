"""Additive ledger for Run observations and append-only owner verdicts."""
import json
import re

from .sqlite import _json


CHOICES = ('done', 'failed', 'keep_unknown')


def valid_input(run_id, view_id, choice, note):
    try:
        return (isinstance(run_id, str) and 0 < len(run_id) <= 128
                and isinstance(view_id, str) and re.fullmatch('[a-f0-9]{64}', view_id)
                and choice in CHOICES and isinstance(note, str) and bool(note.strip())
                and len(note.encode('utf-8')) <= 4096)
    except UnicodeError:
        return False


def is_signed_owner(store, principal):
    with store._lock:
        return store._conn.execute(
            "SELECT 1 FROM owner_principals o JOIN principals p ON p.id=o.principal_id "
            "WHERE p.id=? AND p.kind='human' AND p.via='mac_signed'", (principal,),
        ).fetchone() is not None


class RunResolutionLedger:
    def __init__(self, store):
        self.store = store
        self.db = store._conn
        with store._write():
            self.db.execute("""CREATE TABLE IF NOT EXISTS run_resolution_evidence (
                run_id TEXT NOT NULL REFERENCES runs(id),
                kind TEXT NOT NULL CHECK(kind IN ('processes','artifacts')),
                evidence TEXT NOT NULL CHECK(json_valid(evidence)), PRIMARY KEY(run_id,kind))""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS run_resolutions (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
                decided_by TEXT NOT NULL REFERENCES owner_principals(principal_id),
                decided_at TEXT NOT NULL, view_id TEXT NOT NULL,
                choice TEXT NOT NULL CHECK(choice IN ('done','failed','keep_unknown')),
                note TEXT NOT NULL, stop_status TEXT NOT NULL CHECK(stop_status IN ('missing','insufficient','verified')),
                applied_status TEXT NOT NULL CHECK(applied_status IN ('unknown','failed','done')),
                evidence TEXT NOT NULL CHECK(json_valid(evidence)), UNIQUE(run_id,view_id))""")
            self.db.execute('CREATE INDEX IF NOT EXISTS run_resolutions_run ON run_resolutions(run_id)')

    def observe(self, run_id, kind, evidence):
        with self.store._write():
            self.db.execute('INSERT OR IGNORE INTO run_resolution_evidence VALUES(?,?,?)',
                            (run_id, kind, _json(evidence)))

    def evidence(self, run_id):
        with self.store._lock:
            return {row['kind']: json.loads(row['evidence']) for row in self.db.execute(
                'SELECT kind,evidence FROM run_resolution_evidence WHERE run_id=?', (run_id,))}

    def latest(self, run_id):
        with self.store._lock:
            row = self.db.execute('SELECT * FROM run_resolutions WHERE run_id=? ORDER BY rowid DESC LIMIT 1',
                                  (run_id,)).fetchone()
        if row is None:
            return None
        record = dict(row)
        evidence = json.loads(record.pop('evidence'))
        return {**record, **evidence}

    def append(self, record, evidence):
        with self.store._write():
            self.db.execute('INSERT INTO run_resolutions VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (*[record[name] for name in ('id', 'run_id', 'decided_by', 'decided_at', 'view_id',
                                                        'choice', 'note', 'stop_status', 'applied_status')],
                             _json(evidence)))
