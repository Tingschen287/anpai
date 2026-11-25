"""Persistent role policy, brief digests and admission reports."""
import json
from contextlib import contextmanager

from .sqlite import StoreError


class DispatchLedger:
    def __init__(self, store):
        self.store = store
        self.db = store._conn
        with store._write():
            self.db.execute(
                'CREATE TABLE IF NOT EXISTS dispatch_rules (revision INTEGER PRIMARY KEY, settings TEXT NOT NULL)')
            self.db.execute(
                'CREATE TABLE IF NOT EXISTS dispatch_briefs (bot_id TEXT, version INTEGER, sha256 TEXT NOT NULL, '
                'PRIMARY KEY(bot_id,version), FOREIGN KEY(bot_id,version) REFERENCES bot_versions(bot_id,version))')
            self.db.execute(
                'CREATE TABLE IF NOT EXISTS dispatch_blocks (id TEXT PRIMARY KEY, '
                'task_id TEXT NOT NULL REFERENCES tasks(id), request_id TEXT NOT NULL UNIQUE, report TEXT NOT NULL)')
            self.db.execute(
                'CREATE INDEX IF NOT EXISTS dispatch_blocks_task ON dispatch_blocks(task_id)')
            self.db.execute(
                'CREATE TABLE IF NOT EXISTS dispatch_roles (run_id TEXT PRIMARY KEY REFERENCES runs(id), '
                'role TEXT NOT NULL, rules_revision INTEGER NOT NULL, applied_rules TEXT NOT NULL)')

    def rules(self):
        with self.store._lock:
            row = self.db.execute('SELECT revision,settings FROM dispatch_rules ORDER BY revision DESC LIMIT 1').fetchone()
            return {'revision': row[0], **json.loads(row[1])} if row else {'revision': 0, 'roles': {}, 'rules': []}

    def save_rules(self, revision, settings):
        with self.store._write():
            if self.rules()['revision'] != revision:
                raise StoreError('CONFLICT')
            revision += 1
            self.db.execute('INSERT INTO dispatch_rules VALUES(?,?)', (revision, json.dumps(settings, ensure_ascii=False)))
            return {'revision': revision, **settings}

    def verify_brief(self, bot_id, version, digest):
        with self.store._write():
            self.db.execute('INSERT OR IGNORE INTO dispatch_briefs VALUES(?,?,?)', (bot_id, version, digest))
            registered = self.db.execute('SELECT sha256 FROM dispatch_briefs WHERE bot_id=? AND version=?',
                                         (bot_id, version)).fetchone()
            return registered is not None and registered[0] == digest

    @contextmanager
    def admission(self):
        """Keep the failure report in the outer idempotency transaction."""
        with self.store._write():
            self.db.execute('SAVEPOINT role_admission')
            try:
                yield
            except Exception:
                self.db.execute('ROLLBACK TO role_admission')
                raise
            finally:
                self.db.execute('RELEASE role_admission')

    def record_block(self, report):
        with self.store._write():
            self.db.execute('INSERT INTO dispatch_blocks VALUES(?,?,?,?)',
                            (report['id'], report['task_id'], report['request_id'],
                             json.dumps(report, ensure_ascii=False)))

    def blocks(self, task_id, request_id, after, limit):
        with self.store._lock:
            found = self.db.execute(
                'SELECT rowid,report FROM dispatch_blocks WHERE task_id=? AND rowid>? '
                'AND (? IS NULL OR request_id=?) ORDER BY rowid LIMIT ?',
                (task_id, after, request_id, request_id, limit + 1)).fetchall()
            return {'items': [json.loads(row[1]) for row in found[:limit]],
                    'next_after': found[limit - 1][0] if len(found) > limit else None}

    def link_role(self, run_id, role, revision, applied):
        with self.store._write():
            self.db.execute('INSERT INTO dispatch_roles VALUES(?,?,?,?)',
                            (run_id, role, revision, json.dumps(applied)))

    def role(self, run_id):
        with self.store._lock:
            row = self.db.execute('SELECT role FROM dispatch_roles WHERE run_id=?', (run_id,)).fetchone()
            return row[0] if row else None

    def link_graph_run(self, run_id, receipt):
        # Internal receipts use the existing durable idempotency ledger, as do
        # clock references. Keep the Graph association for the life of the Run.
        record = {'run_id': run_id, **receipt}
        self.store.get_run(run_id)
        self.store.execute_idempotent('@anpai-graph-dispatch', 'INTERNAL', '/graph/dispatch/run',
                                      run_id, record, lambda: (201, record),
                                      expires_at='9999-12-31T23:59:59Z')

    def graph_run(self, run_id):
        with self.store._lock:
            row = self.db.execute("SELECT response FROM idempotency WHERE principal='@anpai-graph-dispatch' "
                                  "AND method='INTERNAL' AND path='/graph/dispatch/run' AND key=?",
                                  (run_id,)).fetchone()
            return json.loads(row[0]) if row else None
