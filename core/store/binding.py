"""Durable source provenance, thread grants and delivery receipts."""
import uuid

from .sqlite import StoreError


class BindingLedger:
    def __init__(self, store):
        self.store, self.db = store, store._conn
        with store._write():
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS thread_event_sources (
                    event_id TEXT PRIMARY KEY REFERENCES events(id),
                    plugin_id TEXT NOT NULL REFERENCES plugins(id)
                )""")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS thread_bindings (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    source_plugin_id TEXT NOT NULL REFERENCES plugins(id),
                    worker_bot_id TEXT NOT NULL REFERENCES bots(id),
                    grant_id TEXT NOT NULL UNIQUE,
                    granted_by TEXT NOT NULL,
                    task_id TEXT NOT NULL REFERENCES tasks(id),
                    task_revision INTEGER NOT NULL,
                    initial_event_id TEXT NOT NULL UNIQUE REFERENCES thread_event_sources(event_id),
                    initial_session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id),
                    state TEXT NOT NULL CHECK(state IN ('active','unbound')),
                    bound_at TEXT NOT NULL,
                    unbound_at TEXT,
                    unbind_reason TEXT
                )""")
            self.db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_thread_binding
                ON thread_bindings(source,group_id,thread_id) WHERE state='active'""")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS thread_deliveries (
                    enqueue_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    binding_id TEXT NOT NULL REFERENCES thread_bindings(id),
                    event_id TEXT NOT NULL UNIQUE REFERENCES thread_event_sources(event_id),
                    state TEXT NOT NULL CHECK(state IN ('queued','starting','delivered','blocked','rerouted')),
                    target_session_id TEXT UNIQUE REFERENCES sessions(id),
                    message_id TEXT UNIQUE REFERENCES messages(mid),
                    turn_id TEXT UNIQUE REFERENCES session_turns(id),
                    final_route TEXT,
                    reason TEXT
                )""")
            self.db.execute("""
                CREATE INDEX IF NOT EXISTS thread_delivery_page
                ON thread_deliveries(binding_id,enqueue_seq)""")

    def _one(self, sql, *args):
        with self.store._lock:
            row = self.db.execute(sql, args).fetchone()
            return dict(row) if row else None

    def source_plugin(self, event_id):
        row = self._one('SELECT plugin_id FROM thread_event_sources WHERE event_id=?', event_id)
        return row['plugin_id'] if row else None

    def record_source(self, event_id, plugin_id):
        with self.store._write():
            self.db.execute('INSERT INTO thread_event_sources VALUES(?,?)', (event_id, plugin_id))

    def active_for(self, event):
        """Only the full, opaque three-field key participates in active binding lookup."""
        if not event.get('group_id') or not event.get('thread_id'):
            return None
        return self._one("SELECT * FROM thread_bindings WHERE state='active' "
                         "AND source=? AND group_id=? AND thread_id=?",
                         event['source'], event['group_id'], event['thread_id'])

    def binding(self, binding_id):
        result = self._one('SELECT * FROM thread_bindings WHERE id=?', binding_id)
        if result is None:
            raise StoreError('NOT_FOUND')
        return result

    def active_bindings(self, *, task_id=None, plugin_id=None):
        with self.store._lock:
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM thread_bindings WHERE state='active' "
                "AND (? IS NULL OR task_id=?) AND (? IS NULL OR source_plugin_id=?)",
                (task_id, task_id, plugin_id, plugin_id))]

    def unbind(self, binding_id, at, reason):
        with self.store._write():
            return self.db.execute(
                "UPDATE thread_bindings SET state='unbound',unbound_at=?,unbind_reason=? "
                "WHERE id=? AND state='active'", (at, reason, binding_id)).rowcount == 1

    def unstarted(self, binding_id):
        with self.store._lock:
            return [row['event_id'] for row in self.db.execute(
                "SELECT d.event_id FROM thread_deliveries d JOIN events e ON e.id=d.event_id "
                "WHERE d.binding_id=? AND e.route IS NULL AND d.turn_id IS NULL "
                "AND d.target_session_id IS NULL AND d.message_id IS NULL "
                "AND (d.state='queued' OR (d.state='blocked' AND d.reason='WORKER_BUSY')) "
                "ORDER BY d.enqueue_seq", (binding_id,))]

    def set_disposition(self, event_id, reason, *, reroute):
        state, route = ('rerouted', 'triage') if reroute else ('blocked', 'denied')
        with self.store._write():
            self.db.execute(
                "UPDATE thread_deliveries SET state=?,final_route=?,reason=? "
                "WHERE event_id=? AND turn_id IS NULL",
                (state, route, reason, event_id))

    def initial(self, event_id):
        return self._one('SELECT id FROM thread_bindings WHERE initial_event_id=?', event_id)

    def grant(self, event, plugin_id, worker_id, principal, task, session_id, at):
        binding_id, grant_id = uuid.uuid4().hex, uuid.uuid4().hex
        with self.store._write():
            self.db.execute("""
                INSERT INTO thread_bindings(id,source,group_id,thread_id,source_plugin_id,worker_bot_id,
                  grant_id,granted_by,task_id,task_revision,initial_event_id,initial_session_id,state,bound_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'active',?)
                """, (binding_id, event['source'], event['group_id'], event['thread_id'], plugin_id, worker_id,
                      grant_id, principal, task['id'], task['revision'], event['id'], session_id, at))
            return self.binding(binding_id)

    def delivery(self, event_id):
        return self._one('SELECT * FROM thread_deliveries WHERE event_id=?', event_id)

    def deliveries(self, binding_id, after, limit):
        with self.store._lock:
            found = self.db.execute('SELECT * FROM thread_deliveries WHERE binding_id=? AND enqueue_seq>? '
                                    'ORDER BY enqueue_seq LIMIT ?', (binding_id, after, limit + 1)).fetchall()
        items = [{k: v for k, v in dict(row).items() if v is not None} for row in found[:limit]]
        return {'items': items, 'next_after': items[-1]['enqueue_seq'] if len(found) > limit else None}

    def reserve(self, binding_id, event_id):
        with self.store._write():
            self.db.execute("INSERT INTO thread_deliveries(id,binding_id,event_id,state) VALUES(?,?,?,'queued')",
                            (uuid.uuid4().hex, binding_id, event_id))

    def claim_next(self, bot_id):
        with self.store._write():
            delivery = self._one("SELECT d.event_id,d.binding_id FROM thread_deliveries d "
                                 "JOIN thread_bindings b ON b.id=d.binding_id "
                                 "WHERE b.worker_bot_id=? AND b.state='active' AND d.state='queued' "
                                 "ORDER BY d.enqueue_seq LIMIT 1", bot_id)
            if delivery:
                self.db.execute("UPDATE thread_deliveries SET state='starting' WHERE event_id=?",
                                (delivery['event_id'],))
            return delivery

    def queued_workers(self):
        with self.store._lock:
            return [row['worker_bot_id'] for row in self.db.execute(
                "SELECT b.worker_bot_id FROM thread_deliveries d JOIN thread_bindings b ON b.id=d.binding_id "
                "WHERE b.state='active' AND d.state='queued' "
                "GROUP BY b.worker_bot_id ORDER BY MIN(d.enqueue_seq)")]

    def link_turn(self, event_id, session_id, message_id, turn_id):
        with self.store._write():
            if self.db.execute("UPDATE thread_deliveries SET target_session_id=?,message_id=?,turn_id=? "
                               "WHERE event_id=? AND state='starting' AND turn_id IS NULL",
                               (session_id, message_id, turn_id, event_id)).rowcount != 1:
                raise StoreError('CONFLICT')

    def received(self, event_id, turn_id):
        with self.store._write():
            return self.db.execute("UPDATE thread_deliveries SET state='delivered',final_route='direct' "
                                   "WHERE event_id=? AND turn_id=? AND state='starting'",
                                   (event_id, turn_id)).rowcount == 1

    def block(self, event_id, reason, *, denied=False):
        with self.store._write():
            self.db.execute("UPDATE thread_deliveries SET state='blocked',reason=?,final_route=? "
                            "WHERE event_id=? AND state='starting'",
                            (reason, 'denied' if denied else None, event_id))

    def starting(self):
        with self.store._lock:
            return [row['event_id'] for row in self.db.execute(
                "SELECT event_id FROM thread_deliveries WHERE state='starting'")]
