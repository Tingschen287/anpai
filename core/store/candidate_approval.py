"""Durable bindings between a human Decision, one candidate diff and its P21 batch."""
import hashlib
import re
import sqlite3
from pathlib import PurePosixPath

from .memory_batch import MemoryBatches
from .sqlite import StoreError, _json, _now

_FIELDS = 'decision_id,candidate_id,diff_sha256,principal,invocation_id,batch_id,proof_consumed'
# Where a proposal may write: the shared memory area and the knowledge proposal directories.
_AREAS = (('03.knowledge', 'memory'), ('03.knowledge', 'lessons'), ('03.knowledge', 'runbooks'))


class CandidateApprovals:
    def __init__(self, store):
        self.store, self.db = store, store._conn

    def _ensure(self):
        MemoryBatches(self.store)._ensure()
        with self.store._write():
            self.db.execute("""CREATE TABLE IF NOT EXISTS m5_candidate_approvals (
                decision_id TEXT PRIMARY KEY REFERENCES decisions(id),
                candidate_id TEXT NOT NULL UNIQUE REFERENCES knowledge_candidates(id),
                diff_sha256 TEXT NOT NULL CHECK(length(diff_sha256)=64),
                principal TEXT NOT NULL,
                invocation_id TEXT NOT NULL REFERENCES action_invocations(id),
                batch_id TEXT NOT NULL UNIQUE REFERENCES memory_batches(id),
                proof_consumed INTEGER NOT NULL CHECK(proof_consumed=1)
            )""")

    def _proposal_under(self, candidate_id, decision, previous, *, state):
        """The bundled candidate and the row still bound to `previous`; both Decisions carry the same action."""
        candidate = self.store.m5.get_candidate(candidate_id)
        action = decision['action'] or {}
        row = self.db.execute('SELECT decision_id FROM m5_candidate_proposals WHERE candidate_id=?',
                              (candidate_id,)).fetchone()
        old = self.store.get_decision(previous['id'])
        if (row is None or row['decision_id'] != previous['id'] or candidate['state'] != 'bundled'
                or old['state'] != state or decision['state'] != 'open'
                or decision.get('action_approve_option') is None or old.get('action') != action
                or action.get('target') != {'kind': 'core'} or action.get('action') != 'accept_candidate'
                or action.get('arguments') != {'candidate_id': candidate_id}):
            raise StoreError('CONFLICT', 'the proposal to replace does not match')
        return action

    def rebind(self, candidate_id, decision, previous, *, diff, source):
        """Replace a legacy open proposal while keeping its original Decision for audit.

        The new source and diff can contain filtered bytes when the old view masked text."""
        self._ensure()
        with self.store._write():
            self._proposal_under(candidate_id, decision, previous, state='open')
            self.store._check_content_ref(source)
            self.db.execute('UPDATE knowledge_candidates SET content_ref=? WHERE id=?', (_json(source), candidate_id))
            self.db.execute('UPDATE m5_candidate_proposals SET decision_id=?,diff=?,diff_sha256=? WHERE candidate_id=?',
                            (decision['id'], diff, hashlib.sha256(diff.encode()).hexdigest(), candidate_id))

    def repropose(self, candidate_id, decision, *, previous, diff, source, invocation):
        """A just-answered approval closes denied; the candidate now carries `source`, the bytes of `diff`.

        The human approved a diff the formal view did not show verbatim, so nothing is written.
        `invocation` is that approval, recorded `allow` a moment ago and still `queued`;
        `previous` keeps its diff for audit and `decision` is the new open proposal."""
        self._ensure()
        with self.store._write():
            self._proposal_under(candidate_id, decision, previous, state='answered')
            self.store._check_content_ref(source)
            closed = self.db.execute('SELECT status,outcome,shadow,executed,decision_id FROM action_invocations WHERE id=?',
                                     (invocation['id'],)).fetchone()
            if closed is None or tuple(closed) != ('queued', 'allow', 0, 0, previous['id']):
                raise StoreError('CONFLICT', 'only the approval being replaced closes here')
            self.store.record_gate_check(invocation['id'], 'deny', shadow=True, decision_id=previous['id'],
                                         decision_proof='approval', status='denied')
            self.db.execute('UPDATE knowledge_candidates SET content_ref=? WHERE id=?', (_json(source), candidate_id))
            self.db.execute('UPDATE m5_candidate_proposals SET decision_id=?,diff=?,diff_sha256=? WHERE candidate_id=?',
                            (decision['id'], diff, hashlib.sha256(diff.encode()).hexdigest(), candidate_id))

    def stage(self, batch_id, *, candidate, proposal, decision, invocation, item, origin=None):
        """Stage exactly the source, path and diff authorized by this answered Decision."""
        self._ensure()
        with self.store._write():
            candidate_id = candidate['id']
            action = decision['action'] or {}
            arguments = action.get('arguments') or {}
            checks = invocation['checks']
            path = PurePosixPath(item['path'])
            if (decision['state'] != 'answered' or decision['answer'] != decision['action_approve_option']
                    or decision['answered_by'] != item['principal']
                    or action.get('target') != {'kind': 'core'} or action.get('action') != 'accept_candidate'
                    or arguments != {'candidate_id': candidate_id}
                    or proposal['decision_id'] != decision['id']
                    or proposal['diff_sha256'] != item['diff_sha256']
                    or candidate['state'] != 'bundled' or candidate['content_ref'] != proposal['source']
                    or candidate['content_ref']['sha256'] != item['sha256']
                    or invocation['decision_id'] != decision['id'] or invocation['effect'] != 'local'
                    or invocation['arguments'] != arguments or len(checks) < 2
                    or checks[-1]['decision_id'] != decision['id']
                    or checks[-1]['decision_proof'] != 'approval' or checks[-1]['outcome'] != 'allow'
                    or not re.fullmatch(r'[0-9a-f]{32}', batch_id)
                    or item['seq'] != 1 or item['item_id'] != item['sha256']
                    or item['source'] != candidate_id or item['kind'] != candidate['target']
                    or item['path'] != proposal['path']
                    or len(path.parts) != 3 or path.parts[:2] not in _AREAS):
                raise StoreError('HUMAN_PROOF_REQUIRED', 'candidate, diff, Decision and gate must agree')
            if origin is not None and (MemoryBatches(self.store).origin('decision', decision['id']) != origin
                                       or origin.get('dev') is None or origin.get('ino') is None):
                raise StoreError('CONFLICT', 'candidate workspace differs from the reviewed workspace')
            now = _now()
            self.db.execute('INSERT INTO memory_batches VALUES(?,?,?,?,?,?,?,?,?)',
                            (batch_id, decision['id'], candidate_id, item['principal'], 'approved', 0, None, now, now))
            if origin is not None:
                MemoryBatches(self.store).bind_origin('batch', batch_id, origin)
            prior = self.db.execute('SELECT * FROM memory_index WHERE path=?', (item['path'],)).fetchone()
            if prior is not None:
                raise StoreError('CONFLICT', 'the candidate target already has an index entry')
            self.db.execute('INSERT INTO memory_batch_items VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                            (batch_id, 1, item['item_id'], item['path'], item['sha256'], item['kind'],
                             candidate_id, 'pending', int(item['existed']), item['prior_sha256'],
                             item['prior_mode'], None, None, None))
            self.db.execute('INSERT INTO m5_candidate_approvals VALUES(?,?,?,?,?,?,1)',
                            (decision['id'], candidate_id, item['diff_sha256'], item['principal'],
                             invocation['id'], batch_id))
            # The durable approval is the claim. The action stays queued until the
            # batch's terminal outcome is known; expiry cannot revoke this receipt.
            current = self.db.execute('SELECT status FROM action_invocations WHERE id=?',
                                      (invocation['id'],)).fetchone()
            if invocation['status'] != 'queued' or current is None or current['status'] != 'queued':
                raise StoreError('CONFLICT', 'approved action is not ready to start')

    def writing_batches(self):
        self._ensure()
        with self.store._lock:
            return [row['batch_id'] for row in self.db.execute("SELECT a.batch_id FROM m5_candidate_approvals a "
                    "JOIN memory_batches b ON b.id=a.batch_id WHERE b.state='writing'")]

    def writing_candidate(self, batch_id):
        """Return only a fully bound, single-item P19 batch eligible for startup inspection."""
        self._ensure()
        with self.store._lock:
            approval = self.db.execute(
                'SELECT * FROM m5_candidate_approvals WHERE batch_id=? AND proof_consumed=1',
                (batch_id,)).fetchone()
            if approval is None or not re.fullmatch(r'[0-9a-f]{32}', batch_id):
                return None
            journal = MemoryBatches(self.store)
            batch = journal.get(batch_id)
            candidate = self.store.m5.get_candidate(approval['candidate_id'])
            proposal = self.store.m5.proposal(approval['candidate_id'])
            decision = self.store.get_decision(approval['decision_id'])
            invocation = self.store.get_action_invocation(approval['invocation_id'])
            human = self.db.execute("SELECT 1 FROM principals WHERE id=? AND kind='human' AND via=?",
                                    (decision['answered_by'], decision['answered_via'])).fetchone()
            action = {'target': {'kind': 'core'}, 'action': 'accept_candidate',
                      'arguments': {'candidate_id': candidate['id']}}
            checks = invocation['checks']
            if (batch['state'] != 'writing' or len(batch['items']) != 1
                    or batch['decision_id'] != approval['decision_id']
                    or batch['preview_id'] != candidate['id'] or batch['principal'] != approval['principal']
                    or candidate['state'] != 'bundled' or proposal['decision_id'] != decision['id']
                    or proposal['diff_sha256'] != approval['diff_sha256']
                    or hashlib.sha256(proposal['diff'].encode()).hexdigest() != approval['diff_sha256']
                    or decision['action'] != action or decision['answer'] is None
                    or decision['answer'] != decision['action_approve_option']
                    or decision['answered_by'] != approval['principal'] or human is None
                    or invocation['decision_id'] != decision['id'] or invocation['target_kind'] != 'core'
                    or invocation['plugin_id'] is not None or invocation['action'] != 'accept_candidate'
                    or invocation['arguments'] != action['arguments'] or invocation['effect'] != 'local'
                    or invocation['outcome'] != 'allow' or invocation['shadow']
                    or invocation['status'] not in ('queued', 'running', 'unknown') or len(checks) < 2
                    or checks[-1]['decision_id'] != decision['id'] or checks[-1]['outcome'] != 'allow'
                    or checks[-1]['decision_proof'] != 'approval' or checks[-1]['shadow']):
                return None
            item = batch['items'][0]
            path = PurePosixPath(item['path'])
            directories = {'memory': 'memory', 'lesson': 'lessons', 'runbook': 'runbooks', 'rule': 'lessons'}
            if (item['seq'] != 1 or item['existed'] or item['prior_sha256'] is not None
                    or item['prior_mode'] is not None or item['prior_index'] is not None
                    or item['source'] != candidate['id'] or item['kind'] != candidate['target']
                    or item['path'] != proposal['path'] or item['item_id'] != item['sha256']
                    or item['sha256'] != candidate['content_ref']['sha256']
                    or len(path.parts) != 3 or path.parts[:2] not in _AREAS
                    or path.parts[1] != directories[candidate['target']]):
                return None
            index = journal.index_row(item['path'])
            if item['state'] == 'pending':
                if item['intent_dev'] is not None or item['intent_ino'] is not None or index is not None:
                    return None
            elif item['state'] == 'written':
                if item['intent_dev'] is None or item['intent_ino'] is None:
                    return None
                if candidate['target'] == 'memory':
                    if (index is None or index['batch_id'] != batch_id or index['sha256'] != item['sha256']
                            or index['item_id'] != item['item_id'] or index['preview_id'] != batch['preview_id']
                            or index['kind'] != item['kind']):
                        return None
                elif index is not None:
                    return None
            else:
                return None
            return batch

    def recover_writing(self, batch_id, *, item_state):
        """Record a P19 recovery already inspected by the caller, with all ledger checks repeated."""
        if item_state not in ('pending', 'written'):
            raise StoreError('INVALID_REQUEST')
        with self.store._write():
            batch = self.writing_candidate(batch_id)
            if batch is None or batch['items'][0]['state'] != item_state:
                raise StoreError('CONFLICT', 'candidate batch no longer matches recovery evidence')
            state = 'approved' if item_state == 'pending' else 'done'
            changed = self.db.execute("UPDATE memory_batches SET state=?,updated_at=? WHERE id=? AND state='writing'",
                                      (state, _now(), batch_id)).rowcount
            if changed != 1:
                raise StoreError('CONFLICT', 'candidate batch changed during recovery')
            if state == 'done':
                self.complete(batch_id)

    def complete(self, batch_id):
        """After the writer's round: the batch's outcome is its action's outcome, and a done batch
        accepts its candidate, both in one transaction. An `approved` or `writing` batch is
        still the writer's; a rolled-back one keeps the outcome it first had."""
        self._ensure()
        with self.store._lock:
            row = self.db.execute('SELECT invocation_id,candidate_id FROM m5_candidate_approvals WHERE batch_id=?',
                                  (batch_id,)).fetchone()
        if row is None:
            return
        state = MemoryBatches(self.store).get(batch_id)['state']
        with self.store._write():
            if state == 'done':
                # The immutable approval and completed batch, not the current TTL state,
                # prove this candidate was approved and its one batch finished.
                authorized = self.db.execute("""SELECT 1 FROM m5_candidate_approvals a
                    JOIN memory_batches b ON b.id=a.batch_id AND b.decision_id=a.decision_id
                    JOIN m5_candidate_proposals p ON p.candidate_id=a.candidate_id
                        AND p.decision_id=a.decision_id AND p.diff_sha256=a.diff_sha256
                    JOIN decisions d ON d.id=a.decision_id
                    JOIN principals h ON h.id=d.answered_by AND h.kind='human' AND h.via=d.answered_via
                    JOIN action_invocations i ON i.id=a.invocation_id AND i.decision_id=d.id
                    WHERE a.batch_id=? AND a.proof_consumed=1 AND b.state='done'
                        AND b.principal=a.principal AND d.answered_by=a.principal
                        AND d.answer=d.action_approve_option AND d.answer IS NOT NULL""", (batch_id,)).fetchone()
                if authorized is None:
                    raise StoreError('HUMAN_PROOF_REQUIRED', 'completed batch has no matching human approval')
                candidate = self.store.m5.get_candidate(row['candidate_id'])
                if candidate['state'] == 'bundled':
                    self.db.execute("UPDATE knowledge_candidates SET state='accepted' WHERE id=? AND state='bundled'",
                                    (row['candidate_id'],))
                elif candidate['state'] != 'accepted':
                    raise StoreError('CONFLICT', 'completed batch candidate has a different state')
                self._finish(row['invocation_id'], 'succeeded')
            elif state in ('failed', 'unknown'):
                self._finish(row['invocation_id'], state)

    def prepare_rollback(self, batch_id):
        """Reconcile an older done batch before allowing its effects to be undone."""
        self._ensure()
        with self.store._write():
            row = self.db.execute("""SELECT b.state FROM m5_candidate_approvals a
                JOIN memory_batches b ON b.id=a.batch_id WHERE a.batch_id=?""", (batch_id,)).fetchone()
            if row is None or row['state'] != 'done':
                return
            self.complete(batch_id)
            settled = self.db.execute("""SELECT c.state AS candidate_state,i.status AS action_status
                FROM m5_candidate_approvals a
                JOIN knowledge_candidates c ON c.id=a.candidate_id
                JOIN action_invocations i ON i.id=a.invocation_id WHERE a.batch_id=?""", (batch_id,)).fetchone()
            if settled is None or (settled['candidate_state'], settled['action_status']) != ('accepted', 'succeeded'):
                raise StoreError('CONFLICT', 'completed candidate must be accounted before rollback')

    def finish(self, invocation_id, status):
        """Close an approved candidate's action with its batch's outcome; no new gate check.

        The approval check (allow, not shadowed, bound to the answered Decision) is what the
        schema requires to start; the terminal status only records how that run ended."""
        self._ensure()
        with self.store._write():
            self._finish(invocation_id, status)

    def _finish(self, invocation_id, status):
        if status not in ('succeeded', 'failed', 'unknown'):
            raise StoreError('INVALID_REQUEST', 'unknown terminal action status')
        row = self.db.execute('SELECT status FROM action_invocations WHERE id=?', (invocation_id,)).fetchone()
        if row is None:
            raise StoreError('NOT_FOUND')
        if row['status'] in ('queued', 'unknown') and status in ('succeeded', 'failed'):
            # Older P19 versions could leave a queued action after its Decision expired,
            # or generic recovery could fence it as unknown. The normal action trigger
            # cannot move either state to a known terminal state. Reconcile only if the
            # immutable human approval, last gate check and terminal batch all agree.
            expected = 'done' if status == 'succeeded' else 'failed'
            proof = self.db.execute("""SELECT 1 FROM m5_candidate_approvals a
                JOIN memory_batches b ON b.id=a.batch_id AND b.decision_id=a.decision_id
                JOIN m5_candidate_proposals p ON p.candidate_id=a.candidate_id
                    AND p.decision_id=a.decision_id AND p.diff_sha256=a.diff_sha256
                JOIN decisions d ON d.id=a.decision_id
                JOIN principals h ON h.id=d.answered_by AND h.kind='human' AND h.via=d.answered_via
                JOIN action_invocations i ON i.id=a.invocation_id AND i.decision_id=d.id
                    AND i.effect='local' AND i.outcome='allow' AND i.shadow=0
                JOIN action_gate_checks g ON g.invocation_id=i.id
                    AND g.seq=(SELECT max(seq) FROM action_gate_checks WHERE invocation_id=i.id)
                WHERE i.id=? AND a.proof_consumed=1 AND b.state=? AND b.principal=a.principal
                    AND d.answered_by=a.principal AND d.answer=d.action_approve_option AND d.answer IS NOT NULL
                    AND g.decision_id=d.id AND g.decision_proof='approval' AND g.outcome='allow' AND g.shadow=0""",
                (invocation_id, expected)).fetchone()
            if proof is None:
                raise StoreError('HUMAN_PROOF_REQUIRED', 'terminal reconciliation requires the approved batch')
            # The store's migration already uses this connection-scoped switch for
            # immutable legacy rows. Hold the write lock and restore it immediately.
            option = sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER
            enabled = self.db.getconfig(option)
            try:
                self.db.setconfig(option, False)
                self.db.execute('UPDATE action_invocations SET status=?,executed=1 WHERE id=?', (status, invocation_id))
            finally:
                self.db.setconfig(option, enabled)
            return
        if row['status'] not in ('queued', 'running'):
            return  # already closed, or never approved for a run
        self.db.execute('UPDATE action_invocations SET status=? WHERE id=?', (status, invocation_id))

    def complete_done(self):
        """Startup: fill in what a crash left between the batch journal and the candidate or the action."""
        self._ensure()
        with self.store._lock:
            rows = self.db.execute("""SELECT a.batch_id FROM m5_candidate_approvals a
                JOIN memory_batches b ON b.id=a.batch_id
                JOIN knowledge_candidates c ON c.id=a.candidate_id
                JOIN action_invocations i ON i.id=a.invocation_id
                WHERE (b.state='done' AND c.state='bundled') OR i.status IN ('queued','running')
                    OR (b.state IN ('done','failed') AND i.status='unknown')""").fetchall()
        for row in rows:
            self.complete(row['batch_id'])

    def mark_display_changed(self, decision_id):
        """Once a different formal view has been delivered, this Decision cannot authorize a write."""
        self.store.execute_idempotent('@anpai-review-display', 'INTERNAL', '/knowledge/view-changed',
                                      decision_id, {}, lambda: (200, {'changed': True}),
                                      expires_at='9999-12-31T23:59:59Z')

    def display_changed(self, decision_id):
        with self.store._lock:
            return self.db.execute("SELECT 1 FROM idempotency WHERE principal=? AND method=? AND path=? AND key=?",
                ('@anpai-review-display', 'INTERNAL', '/knowledge/view-changed', decision_id)).fetchone() is not None

    def list(self, *, decision_id=None):
        self._ensure()
        with self.store._lock:
            rows = self.db.execute(f'SELECT {_FIELDS} FROM m5_candidate_approvals '
                                   'WHERE (? IS NULL OR decision_id=?) ORDER BY rowid',
                                   (decision_id, decision_id)).fetchall()
        return [{**dict(row), 'proof_consumed': bool(row['proof_consumed'])} for row in rows]

    def replace_input(self, candidate_id, ref):
        """Test-control source replacement; the proposal's immutable snapshot stays unchanged."""
        self.store._check_content_ref(ref)
        with self.store._write():
            candidate = self.store.m5.get_candidate(candidate_id)
            if candidate['state'] != 'bundled':
                raise StoreError('CONFLICT')
            self.db.execute('UPDATE knowledge_candidates SET content_ref=? WHERE id=?',
                            (_json(ref), candidate_id))
        return self.store.m5.get_candidate(candidate_id)
