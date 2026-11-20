"""Durable references and launch fencing for the backend's inbox."""
import sqlite3
import uuid
from pathlib import Path

from .sqlite import StoreError, _now


def _id():
    return uuid.uuid4().hex


def owner_recovery(store, principal, bot):
    with store._lock:
        record = store._conn.execute(
            "SELECT r.id,r.service_generation,r.state FROM inbox_recoveries r "
            "JOIN owner_principals o ON o.principal_id=? JOIN principals p ON p.id=o.principal_id "
            "WHERE p.kind='human' AND r.recipient_bot_id=? ORDER BY r.rowid DESC LIMIT 1",
            (principal, bot)).fetchone()
    return tuple(record) if record else None


class InboxLedger:
    def __init__(self, store):
        self.store = store
        script = Path(__file__).with_name('inbox.sql').read_text(encoding='utf-8')
        with store._write():
            statement = ''
            for line in script.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    store._conn.execute(statement)
                    statement = ''

    def _execute(self, sql, *params):
        return self.store._conn.execute(sql, params)

    def _rows(self, sql, *params):
        with self.store._lock:
            return [dict(row) for row in self._execute(sql, *params)]

    def _one(self, sql, *params):
        found = self._rows(sql, *params)
        return found[0] if found else None

    def locate(self, session_id, *, capture_turn=True):
        session = self.store.get_session(session_id)
        if session['origin'] == 'event':
            return None
        link = self._one('SELECT conversation_id FROM inbox_conversations WHERE session_id=?', session_id)
        turn = self._one("SELECT id FROM session_turns WHERE session_id=? AND state='running'",
                         session_id) if capture_turn else None
        return {'recipient_bot_id': session['bot_id'], 'conversation_id': link['conversation_id'] if link else session_id,
                'origin_session_id': session_id, 'origin_turn_id': turn['id'] if turn else None}

    def link_session(self, previous, session_id):
        with self.store._write():
            self._execute('INSERT INTO inbox_conversations VALUES(?,?,?)',
                          session_id, self.locate(previous)['conversation_id'], previous)

    def session(self, conversation_id):
        link = self._one('SELECT session_id FROM inbox_conversations WHERE conversation_id=? ORDER BY rowid DESC LIMIT 1',
                         conversation_id)
        return self.store.get_session(link['session_id'] if link else conversation_id)

    def link_origin(self, kind, source_id, source_session_id):
        if not source_session_id:
            return
        with self.store._write():
            origin = self.locate(source_session_id)
            if not origin:
                return
            run_id = None
            if kind == 'decision_answer' and origin['origin_turn_id']:
                active_run = self._one('SELECT id FROM runs WHERE id=? AND session_id=?',
                                       origin['origin_turn_id'], source_session_id)
                if active_run:
                    run_id = active_run['id']
                    origin = self.origin('run_outcome', run_id) or origin
            self._execute('INSERT INTO inbox_origins VALUES(?,?,?,?,?,?,?)', kind, source_id,
                          origin['recipient_bot_id'], origin['conversation_id'], origin['origin_session_id'],
                          origin['origin_turn_id'], run_id)

    def origin(self, kind, source_id):
        return self._one('SELECT * FROM inbox_origins WHERE source_kind=? AND source_id=?', kind, source_id)

    def enqueue(self, kind, source_id, origin, *, envelope_mid=None):
        if not origin:
            return None
        bot = origin['recipient_bot_id']
        with self.store._write():
            existing = self.find(bot, kind, source_id)
            if existing:
                if existing['conversation_id'] != origin['conversation_id']:
                    raise StoreError('CONFLICT', '待收来源已关联另一个对话')
                return existing['id']
            self._execute('INSERT OR IGNORE INTO inbox_queues(recipient_bot_id) VALUES(?)', bot)
            seq = self._execute('UPDATE inbox_queues SET next_enqueue_seq=next_enqueue_seq+1 '
                                'WHERE recipient_bot_id=? RETURNING next_enqueue_seq-1', bot).fetchone()[0]
            item_id = _id()
            self._execute('INSERT INTO inbox_items VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                          item_id, bot, origin['conversation_id'], origin['origin_session_id'], origin['origin_turn_id'],
                          kind, source_id, envelope_mid, seq, 'queued', None, _now())
            return item_id

    def find(self, bot, kind, source_id):
        return self._one('SELECT * FROM inbox_items WHERE recipient_bot_id=? AND source_kind=? AND source_id=?',
                         bot, kind, source_id)

    def source_mid(self, mid):
        alias = self._one('SELECT source_mid FROM inbox_forwards WHERE mid=?', mid)
        return alias['source_mid'] if alias else mid

    def message(self, mid):
        return self._one('SELECT * FROM messages WHERE mid=?', mid)

    def forward(self, mid, receipt, sender_session_id):
        if not receipt['fresh']:
            return
        with self.store._write():
            mid = self.source_mid(mid)
            if self.message(mid)['kind'] != 'handoff':
                return
            message = receipt['message']
            self._execute('INSERT INTO inbox_forwards VALUES(?,?,?)', message['mid'], mid, sender_session_id)
            if message['kind'] == 'handoff':
                target = self.locate(receipt['session_id'], capture_turn=False)
                sender = self.locate(sender_session_id)
                if target and sender:
                    origin = {**target, 'origin_session_id': sender_session_id,
                              'origin_turn_id': sender['origin_turn_id']}
                    self.enqueue('handoff', mid, origin, envelope_mid=message['mid'])

    def forward_principal(self, mid, sender):
        forward = self._one('SELECT sender_session_id FROM inbox_forwards WHERE mid=?', mid)
        return 'session:' + forward['sender_session_id'] if forward else sender

    def decision_for_run(self, run_id):
        return self._one("SELECT d.id FROM inbox_origins o JOIN decisions d ON d.id=o.source_id "
                         "WHERE o.asking_run_id=? AND d.state='open' ORDER BY o.rowid LIMIT 1", run_id)

    def handoff(self, turn_id, message, state):
        origin = self.origin('run_outcome', turn_id)
        if (origin and origin['recipient_bot_id'] == message['to']
                and (state != 'succeeded' or not self.decision_for_run(turn_id))):
            self.enqueue('handoff', message['mid'], origin, envelope_mid=message['mid'])
            return True
        return False

    def outcome(self, run):
        with self.store._write():
            turn = self._one('SELECT id FROM session_turns WHERE id=?', run['id'])
            turn_id = turn['id'] if turn else None
            handoff = self._one("SELECT m.mid FROM messages m JOIN idempotency i ON i.key=m.mid "
                                "WHERE m.kind='handoff' AND i.principal='@anpai-turns' AND i.method='INTERNAL' "
                                "AND i.path='/messages/turn' AND json_extract(i.response,'$.turn_id')=?",
                                turn_id) if turn_id else None
            handoff_mid = handoff['mid'] if handoff else None
            cause = 'run.status:' + run['status']
            exists = self._one('SELECT id FROM run_outcomes WHERE run_id=? AND cause_ref=?', run['id'], cause)
            if exists:
                return
            decision = self.decision_for_run(run['id'])
            if run['status'] == 'done' and decision:
                kind = 'needs_decision'
            elif run['status'] != 'done' or handoff_mid:
                kind = 'result'
            else:
                kind = 'silent'
            outcome_id = _id()
            self._execute('INSERT INTO run_outcomes VALUES(?,?,?,?,?,?,?,?)',
                          outcome_id, run['id'], turn_id, cause, kind, handoff_mid,
                          decision['id'] if kind == 'needs_decision' else None, _now())
            origin = self.origin('run_outcome', run['id'])
            if not origin or kind == 'silent':
                return
            if kind == 'result' and handoff_mid:
                self.enqueue('handoff', handoff_mid, origin, envelope_mid=handoff_mid)
            else:
                self.enqueue('run_outcome', outcome_id, origin)

    def inherit_origin(self, run_id, previous):
        self._execute("INSERT INTO inbox_origins SELECT source_kind,?,recipient_bot_id,conversation_id,"
                      "origin_session_id,origin_turn_id,NULL FROM inbox_origins "
                      "WHERE source_kind='run_outcome' AND source_id=?", run_id, previous)

    def get_outcome(self, outcome_id):
        return self._one('SELECT * FROM run_outcomes WHERE id=?', outcome_id)

    def recovery(self, bot):
        return self._one('SELECT * FROM inbox_recoveries WHERE recipient_bot_id=? ORDER BY rowid DESC LIMIT 1', bot)

    def recover(self, generation):
        with self.store._write():
            bots = self._rows("SELECT DISTINCT recipient_bot_id FROM inbox_items WHERE state!='delivered'")
            for bot in bots:
                self._execute("INSERT INTO inbox_recoveries VALUES(?,?,?,'pending',NULL,NULL)",
                              _id(), bot['recipient_bot_id'], generation)
            self._execute("UPDATE inbox_starts SET state='not_started' WHERE state='reserved'")
            self._execute("UPDATE inbox_items SET state='blocked', blocked_reason=CASE WHEN EXISTS "
                          "(SELECT 1 FROM inbox_starts a WHERE a.item_id=inbox_items.id AND a.state='unconfirmed') "
                          "THEN 'START_UNCONFIRMED' ELSE 'RECOVERY_REQUIRED' END WHERE state!='delivered'")

    def confirm(self, recovery_id, principal):
        with self.store._write():
            changed = self._execute("UPDATE inbox_recoveries SET state='confirmed',confirmed_at=?,confirmed_by=?"
                                    " WHERE id=? AND state='pending'", _now(), principal, recovery_id)
            if changed.rowcount != 1:
                raise StoreError('CONFLICT')
            record = self._one('SELECT * FROM inbox_recoveries WHERE id=?', recovery_id)
            self._execute("UPDATE inbox_items SET state='queued',blocked_reason=NULL WHERE recipient_bot_id=? "
                          "AND blocked_reason='RECOVERY_REQUIRED'", record['recipient_bot_id'])
            return record

    def page(self, bot, after, limit, conversation_id=None):
        with self.store._lock:
            where = ' AND conversation_id=?' if conversation_id else ''
            params = (bot, after, conversation_id, limit + 1) if conversation_id else (bot, after, limit + 1)
            items = self._rows('SELECT * FROM inbox_items WHERE recipient_bot_id=? AND enqueue_seq>?' + where +
                               ' ORDER BY enqueue_seq LIMIT ?', *params)
            for item in items[:limit]:
                item.pop('envelope_mid')
                receipt = self._one('SELECT * FROM inbox_receipts WHERE item_id=?', item['id'])
                item['receipt_id'] = receipt['id'] if receipt else None
                item['receipt'] = receipt
                if item['blocked_reason'] == 'START_UNCONFIRMED':
                    item['display_status'] = '待核查'
                    item['start'] = self.start_intent(item['id'])
            return {'items': items[:limit], 'next_after': items[limit - 1]['enqueue_seq'] if len(items) > limit else None,
                    'recovery': self.recovery(bot)}

    def heads(self):
        return self._rows("SELECT i.* FROM inbox_items i WHERE (i.state='queued' OR "
                          "(i.state='blocked' AND i.blocked_reason IN ('SESSION_RESUME_REQUIRED','AUTHORIZATION_REQUIRED'))) "
                          "AND i.enqueue_seq=(SELECT MIN(h.enqueue_seq) FROM inbox_items h "
                          "WHERE h.recipient_bot_id=i.recipient_bot_id AND h.state!='delivered') "
                          "AND NOT EXISTS (SELECT 1 FROM inbox_recoveries r WHERE r.recipient_bot_id=i.recipient_bot_id "
                          "AND r.state='pending' AND r.rowid=(SELECT MAX(x.rowid) FROM inbox_recoveries x "
                          "WHERE x.recipient_bot_id=i.recipient_bot_id))")

    def reserving(self, bot):
        return self._one("SELECT i.id FROM inbox_items i JOIN inbox_starts a ON a.item_id=i.id "
                         "WHERE i.recipient_bot_id=? AND i.state='starting' AND a.state='reserved' LIMIT 1", bot)

    def busy(self, bot):
        return self._one("SELECT t.id FROM sessions s JOIN session_turns t ON t.session_id=s.id "
                         "WHERE s.bot_id=? AND (t.state IN ('running','cancel_pending') OR "
                         "(t.state='unknown' AND NOT EXISTS (SELECT 1 FROM turn_unknown_resolutions r "
                         "JOIN turn_stop_evidence e ON e.turn_id=r.turn_id WHERE r.turn_id=t.id))) LIMIT 1", bot)

    def reserve(self, item, session_id):
        with self.store._write():
            item_id = item['id']
            self._execute("INSERT INTO inbox_starts VALUES(?,?,?,?,'reserved') "
                          "ON CONFLICT(item_id) DO UPDATE SET state='reserved',target_session_id=excluded.target_session_id "
                          "WHERE inbox_starts.state='not_started'", item_id, session_id, _id(), _id())
            self._execute("UPDATE inbox_items SET state='starting',blocked_reason=NULL WHERE id=?", item_id)
            return self.start_intent(item_id)

    def start_intent(self, item_id):
        return self._one('SELECT * FROM inbox_starts WHERE item_id=?', item_id)

    def armed(self, item_id):
        self._execute("UPDATE inbox_starts SET state='unconfirmed' WHERE item_id=? AND state='reserved'", item_id)

    def block(self, item_id, reason, *, not_started=False, queued=False):
        with self.store._write():
            if not_started:
                self._execute("UPDATE inbox_starts SET state='not_started' WHERE item_id=? AND state='reserved'", item_id)
            self._execute("UPDATE inbox_items SET state=?,blocked_reason=? WHERE id=? AND state!='delivered'",
                          'queued' if queued else 'blocked', reason, item_id)

    def received(self, item_id, turn_id):
        with self.store._write():
            changed = self._execute("UPDATE inbox_starts SET state='started' WHERE item_id=? AND turn_id=? "
                                    "AND state='unconfirmed'", item_id, turn_id)
            if not changed.rowcount:
                return False
            self._execute('INSERT INTO inbox_receipts SELECT ?,item_id,target_session_id,message_id,turn_id,? '
                          'FROM inbox_starts WHERE item_id=?', _id(), _now(), item_id)
            self._execute("UPDATE inbox_items SET state='delivered',blocked_reason=NULL WHERE id=?", item_id)
            return True
