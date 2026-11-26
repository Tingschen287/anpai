"""Persistent role policy, brief digests and admission reports."""
import json
from contextlib import contextmanager
from pathlib import Path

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
            self.db.execute(
                'CREATE TABLE IF NOT EXISTS dispatch_superseded_resources ('
                'resource_id TEXT PRIMARY KEY REFERENCES input_resources(id), '
                'session_id TEXT NOT NULL REFERENCES sessions(id), '
                'replacement_session_id TEXT NOT NULL REFERENCES sessions(id))')
            self.db.execute(
                'CREATE TRIGGER IF NOT EXISTS dispatch_superseded_no_lease BEFORE INSERT ON input_leases '
                'WHEN EXISTS(SELECT 1 FROM dispatch_superseded_resources WHERE resource_id=NEW.resource_id) '
                "BEGIN SELECT RAISE(ABORT,'CONFLICT'); END")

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

    def graph_attempts(self, ref):
        """Find durable receipts for this node, including Runs of other Tasks."""
        with self.store._lock:
            found = self.db.execute(
                "SELECT i.response FROM idempotency i JOIN runs r ON r.id=i.key "
                "WHERE i.principal='@anpai-graph-dispatch' AND i.method='INTERNAL' "
                "AND i.path='/graph/dispatch/run' AND json_extract(i.response,'$.project')=? "
                "AND json_extract(i.response,'$.node')=? ORDER BY r.rowid",
                (ref['project'], ref['node'])).fetchall()
            return [json.loads(row[0]) for row in found]

    def has_unlinked_graph_runs(self, ref):
        """A Run without its Graph receipt may represent an unconfirmed execution."""
        with self.store._lock:
            return bool(self.db.execute(
                "SELECT EXISTS(SELECT 1 FROM runs r JOIN tasks t ON t.id=r.task_id "
                "WHERE json_extract(t.graph_ref,'$.project')=? AND json_extract(t.graph_ref,'$.node')=? "
                "AND NOT EXISTS(SELECT 1 FROM idempotency i WHERE i.principal='@anpai-graph-dispatch' "
                "AND i.method='INTERNAL' AND i.path='/graph/dispatch/run' AND i.key=r.id "
                "AND json_extract(i.response,'$.run_id')=r.id AND json_extract(i.response,'$.project')=? "
                "AND json_extract(i.response,'$.node')=?))",
                (ref['project'], ref['node'], ref['project'], ref['node'])).fetchone()[0])

    def graph_handoff_claimed(self, run_id, mid):
        with self.store._lock:
            row = self.db.execute(
                "SELECT response FROM idempotency WHERE principal='@anpai-graph-handoff' "
                "AND method='INTERNAL' AND path='/graph/handoff/run' AND key=?", (run_id,)).fetchone()
            return bool(row and json.loads(row[0]) == {'run_id': run_id, 'handoff_id': mid})

    def graph_submission(self, run_id):
        with self.store._lock:
            row = self.db.execute(
                "SELECT response FROM idempotency WHERE principal='@anpai-graph-handoff' "
                "AND method='INTERNAL' AND path='/graph/handoff/confirmed' AND key=?", (run_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def confirm_graph_submission(self, run_id, mid, event_id):
        record = {'run_id': run_id, 'handoff_id': mid, 'event_id': event_id}
        self.store.execute_idempotent('@anpai-graph-handoff', 'INTERNAL', '/graph/handoff/confirmed',
                                      run_id, record, lambda: (201, record),
                                      expires_at='9999-12-31T23:59:59Z')

    def unused_input_resource(self, session_id):
        """A fresh replacement is safe only if the entire native resource was unused."""
        with self.store._write():
            row = self.db.execute(
                "SELECT r.generation=0 "
                "AND NOT EXISTS(SELECT 1 FROM input_leases l WHERE l.resource_id=s.resource_id) "
                "AND NOT EXISTS(SELECT 1 FROM input_lease_history h WHERE h.resource_id=s.resource_id) "
                "AND NOT EXISTS(SELECT 1 FROM session_input_resources x "
                "JOIN session_turns t ON t.session_id=x.session_id WHERE x.resource_id=s.resource_id) "
                "AND NOT EXISTS(SELECT 1 FROM session_input_resources x "
                "JOIN runs r ON r.session_id=x.session_id WHERE x.resource_id=s.resource_id) "
                "FROM session_input_resources s JOIN input_resources r ON r.id=s.resource_id "
                "WHERE s.session_id=?", (session_id,)).fetchone()
            return bool(row and row[0])

    def fence_unused_input_resource(self, old_session, new_session):
        """Permanently retire the old resource when its replacement is created."""
        with self.store._write():
            if not (self.unused_input_resource(old_session) and self.unused_input_resource(new_session)):
                raise StoreError('CONFLICT', 'original input resource is not unused')
            old = self.db.execute('SELECT resource_id FROM session_input_resources WHERE session_id=?',
                                  (old_session,)).fetchone()[0]
            new = self.db.execute('SELECT resource_id FROM session_input_resources WHERE session_id=?',
                                  (new_session,)).fetchone()[0]
            if old == new:
                raise StoreError('CONFLICT', 'replacement resource is not new')
            # Keep the old session readable on its original resource. Fencing
            # the resource also covers any other session linked to that native
            # resource, and the trigger guards every lease acquisition path.
            self.db.execute('INSERT INTO dispatch_superseded_resources VALUES(?,?,?)',
                            (old, old_session, new_session))

    def check_turn_available(self, session_id, turn_id):
        """Check the turn resource and inbox guards before taking a lease.

        create_turn remains authoritative and repeats both guards. The dispatch
        transaction holds the writer lock from this check through that insert.
        """
        with self.store._write():
            blocked = self.db.execute(
                "SELECT NOT EXISTS(SELECT 1 FROM session_input_resources WHERE session_id=?) "
                "OR EXISTS(SELECT 1 FROM session_turns WHERE session_id=? AND state='unknown') "
                "OR EXISTS(SELECT 1 FROM session_input_resources n "
                "JOIN session_input_resources o ON o.resource_id=n.resource_id "
                "JOIN session_turns t ON t.session_id=o.session_id WHERE n.session_id=? AND "
                "(t.state IN ('running','cancel_pending') OR (t.state='unknown' AND NOT EXISTS("
                "SELECT 1 FROM turn_unknown_resolutions r JOIN turn_stop_evidence e ON e.turn_id=r.turn_id "
                "WHERE r.turn_id=t.id)))) "
                "OR EXISTS(SELECT 1 FROM inbox_items i JOIN inbox_starts a ON a.item_id=i.id "
                "JOIN sessions s ON s.id=? AND s.bot_id=i.recipient_bot_id "
                "LEFT JOIN session_turns t ON t.id=a.turn_id WHERE a.turn_id!=? AND "
                "((a.state='reserved' AND i.state='starting') OR t.state IN ('running','cancel_pending') "
                "OR (t.state='unknown' AND NOT EXISTS(SELECT 1 FROM turn_unknown_resolutions r "
                "JOIN turn_stop_evidence e ON e.turn_id=r.turn_id WHERE r.turn_id=t.id))))",
                (session_id, session_id, session_id, session_id, turn_id)).fetchone()[0]
            if blocked:
                raise StoreError('TURN_STOP_UNCONFIRMED')

    def check_workdir(self, task, session, workspace, workdirs, tracked_clis):
        """Apply create_run's directory guard before a Graph controller write.

        The surrounding dispatch transaction holds the store writer lock until
        create_run repeats its authoritative check and persists the Run.
        """
        if not task['change']:
            return
        with self.store._lock:
            occupied = self.db.execute(
                "SELECT s.id,s.cli,s.workdir FROM runs r JOIN tasks t ON t.id=r.task_id "
                "JOIN sessions s ON s.id=r.session_id WHERE r.task_id!=? AND t.change=1 "
                "AND r.status NOT IN ('done','failed')", (task['id'],)).fetchall()

            def actual_dir(item):
                if item['id'] in workdirs:
                    path = Path(workdirs[item['id']])
                    resolved = path.resolve(strict=True)
                    if not path.is_absolute() or path != resolved or not resolved.is_dir():
                        raise ValueError('session workdir changed')
                    return resolved
                if item['cli'] in tracked_clis:
                    raise ValueError('session workdir unavailable')
                path = (Path(workspace).resolve() / item['workdir']).resolve(strict=True)
                if not path.is_dir():
                    raise ValueError('session workdir unavailable')
                return path

            def identities(path):
                info = (part.stat() for part in (path, *path.parents))
                return [(item.st_dev, item.st_ino) for item in info]

            try:
                current = identities(actual_dir(session))
                for other in occupied:
                    previous = identities(actual_dir(other))
                    if current[0] in previous or previous[0] in current:
                        raise StoreError('CONFLICT', 'WORKDIR_BUSY：工作目录与另一件未停稳的改动任务重叠，请先停止或处理。')
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise StoreError('CONFLICT', 'WORKDIR_UNCONFIRMED：无法确认工作目录，请先检查路径。') from exc
