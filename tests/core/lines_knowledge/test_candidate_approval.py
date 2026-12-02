"""Candidate Decisions bind one human proof, one immutable diff and one physical write."""
import hashlib
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend.registry import LOCAL
from core.backend.sessions import save_text
from core.identity import ProofAuthority
from core.lines_knowledge import review_proposals, weekly_review
from core.store.candidate_approval import CandidateApprovals
from core.testing.m5_approvals import replace_input
from core.testing.m5_candidates import task_source

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'api'))
from test_service import request  # noqa: E402


class CandidateApprovalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='p19-', dir='/private/tmp')))
        self.data = self.root / 'data'
        self.shared = self.root / 'workspace/03.knowledge/memory'
        self.shared.mkdir(parents=True)
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)
        self.store.register_principal(LOCAL, 'human', 'mac_signed')
        self.store.register_owner(LOCAL)
        self.proofs = ProofAuthority(self.store, LOCAL, b'k' * 32)
        self.backend = Backend(self.store, self.data, proofs=self.proofs,
                               m3_config={'plugin_dir': self.root / 'plugins'})
        self.addCleanup(self.backend.close)
        self.backend.start()
        self.service = LocalService(self.data, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)

    def call(self, path, body, key):
        return request(self.service, 'POST', path, body, headers={'Idempotency-Key': key})[:2]

    def bundled(self, key='one'):
        source = task_source(self.backend, key, 'owner')
        body = {**source, 'target': 'memory', 'dedupe_key': key,
                'content_ref': save_text(self.backend, 'Synthetic approved ' + key + '\n', LOCAL)}
        status, candidate = self.call('/v1/memory', body, 'candidate-' + key)
        self.assertEqual(status, 201)
        weekly_review.consume_schedule(self.backend.m3, {'id': 'week-' + key}, {'kind': 'weekly'})
        proposal = review_proposals.get(self.store, candidate['id'])
        return candidate, proposal

    def answer(self, proposal, answer='批准', key='answer'):
        decision_id = proposal['decision_id']
        proof = self.proofs.issue(b'p19', uuid.uuid4().hex, decision_id, answer)['proof']
        body = {'answer': answer, 'proof': proof}
        status, response = self.call(f'/v1/decisions/{decision_id}/answer', body, key)
        return status, response, body

    def settled(self):
        deadline = time.monotonic() + 5
        while not self.backend.memory_writer.idle():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)

    def test_valid_answer_binds_diff_and_replay_never_rewrites(self):
        candidate, proposal = self.bundled()
        from core.memory import batch
        original = batch.write_one
        writes = []

        def counted(*args):
            writes.append(args[1])
            return original(*args)

        with patch.object(batch, 'write_one', side_effect=counted):
            status, _, body = self.answer(proposal)
            self.assertEqual(status, 201)
            self.settled()
            path = self.root / 'workspace' / proposal['path']
            self.assertEqual(path.read_text(), 'Synthetic approved one\n')
            self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
            receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
            self.assertEqual((receipt['candidate_id'], receipt['diff_sha256'], receipt['proof_consumed']),
                             (candidate['id'], hashlib.sha256(proposal['diff'].encode()).hexdigest(), True))
            action = self.store.get_action_invocation(receipt['invocation_id'])
            self.assertEqual([row['outcome'] for row in action['checks']], ['decision', 'allow'])
            inode = path.stat().st_ino
            self.assertEqual(self.call(f"/v1/decisions/{proposal['decision_id']}/answer", body, 'answer')[0], 201)
            self.assertEqual((writes, path.stat().st_ino), ([receipt['batch_id']], inode))

    def test_changed_source_and_tightened_rule_leave_the_decision_unexecuted(self):
        for mode in ('changed', 'tightened'):
            with self.subTest(mode=mode):
                candidate, proposal = self.bundled(mode)
                if mode == 'changed':
                    replace_input(self.backend, candidate['id'], 'tampered synthetic payload')
                else:
                    self.backend.action_gate.set_outcome(('core', None, 'accept_candidate'), 'deny')
                status, _, _ = self.answer(proposal, key='answer-' + mode)
                self.assertIn(status, (403, 409))
                self.assertEqual(self.store.get_decision(proposal['decision_id'])['state'], 'open')
                self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
                self.assertEqual(CandidateApprovals(self.store).list(), [])
                self.assertEqual(list(self.shared.iterdir()), [])
                if mode == 'tightened':
                    self.backend.action_gate.set_outcome(('core', None, 'accept_candidate'), 'decision')

    def test_rejection_is_durable_and_stages_no_batch(self):
        candidate, proposal = self.bundled('reject')
        status, _, _ = self.answer(proposal, '拒绝')
        self.assertEqual(status, 201)
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'rejected')
        self.assertEqual(CandidateApprovals(self.store).list(), [])
        self.assertEqual(list(self.shared.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
