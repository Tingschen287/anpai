"""Durable bindings between a human Decision, one candidate diff and its P21 batch."""
import re
from pathlib import PurePosixPath

from .memory_batch import MemoryBatches
from .sqlite import StoreError, _json, _now

_FIELDS = 'decision_id,candidate_id,diff_sha256,principal,invocation_id,batch_id,proof_consumed'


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

    def stage(self, batch_id, *, candidate, proposal, decision, invocation, item):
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
                    or len(path.parts) != 3 or path.parts[:2] != ('03.knowledge', 'memory')):
                raise StoreError('HUMAN_PROOF_REQUIRED', 'candidate, diff, Decision and gate must agree')
            now = _now()
            self.db.execute('INSERT INTO memory_batches VALUES(?,?,?,?,?,?,?,?,?)',
                            (batch_id, decision['id'], candidate_id, item['principal'], 'approved', 0, None, now, now))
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

    def complete(self, batch_id):
        with self.store._lock:
            row = self.db.execute('SELECT candidate_id FROM m5_candidate_approvals WHERE batch_id=?',
                                  (batch_id,)).fetchone()
        if row is not None and MemoryBatches(self.store).get(batch_id)['state'] == 'done':
            self.store.m5.transition_candidate(row['candidate_id'], 'accepted')

    def complete_done(self):
        self._ensure()
        with self.store._lock:
            rows = self.db.execute("""SELECT a.batch_id FROM m5_candidate_approvals a
                JOIN memory_batches b ON b.id=a.batch_id
                JOIN knowledge_candidates c ON c.id=a.candidate_id
                WHERE b.state='done' AND c.state='bundled'""").fetchall()
        for row in rows:
            self.complete(row['batch_id'])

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
