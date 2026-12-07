"""Candidate approval and crash recovery stay in the reviewed workspace."""
import sqlite3
import unittest
from unittest.mock import patch

import test_candidate_approval as fixture

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend.registry import LOCAL
from core.identity import ProofAuthority
from core.store.candidate_approval import CandidateApprovals
from core.store.memory_batch import MemoryBatches


class CandidateWorkspaceOriginTests(unittest.TestCase):
    setUp = fixture.CandidateApprovalTests.setUp
    call = fixture.CandidateApprovalTests.call
    candidate = fixture.CandidateApprovalTests.candidate
    bundled = fixture.CandidateApprovalTests.bundled
    answer = fixture.CandidateApprovalTests.answer
    settled = fixture.CandidateApprovalTests.settled
    action = fixture.CandidateApprovalTests.action

    def open_backend(self):
        return Backend(self.store, self.data, proofs=self.proofs).start()

    def mount_other(self):
        other = self.root / 'other-workspace'
        other.mkdir()
        body = {'target': {'kind': 'plugin', 'plugin_id': 'workspace'}, 'action': 'mount',
                'arguments': {'path': str(other)}}
        status, action = self.call('/v1/plugins/workspace/actions/mount', body, 'mount-other')
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        return other

    def restart(self):
        self.service.close()
        self.backend.close()
        self.store.close()
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)
        self.proofs = ProofAuthority(self.store, LOCAL, b'k' * 32)
        self.backend = Backend(self.store, self.data, proofs=self.proofs)
        self.service = LocalService(self.data, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)
        self.backend.start()

    def test_candidate_approval_after_switch_uses_reviewed_workspace(self):
        candidate, proposal = self.bundled('candidate-switch', target='lesson')
        other = self.mount_other()
        self.assertEqual(self.answer(proposal, key='answer-after-switch')[0], 201)
        self.settled()
        self.assertTrue((self.root / 'workspace' / proposal['path']).is_file())
        self.assertFalse((other / proposal['path']).exists())
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')

    def test_candidate_pending_write_and_rollback_use_original_workspace(self):
        candidate, proposal = self.bundled('candidate-pending')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='pending-answer')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        other = self.mount_other()
        self.restart()
        self.settled()
        original = self.root / 'workspace' / proposal['path']
        self.assertTrue(original.is_file())
        self.assertFalse((other / proposal['path']).exists())
        request = {'target': {'kind': 'core'}, 'action': 'memory_rollback',
                   'arguments': {'batch_id': receipt['batch_id']}}
        status, result = self.call('/v1/actions', request, 'candidate-rollback')
        self.assertEqual((status, result['status']), (201, 'succeeded'))
        self.assertFalse(original.exists())
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'rolled_back')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')

    def interrupted_candidate(self, key):
        candidate, proposal = self.bundled(key)
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key=key + '-answer')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        batch_id = receipt['batch_id']
        original_complete = CandidateApprovals.complete
        hit = []

        def interrupt(approvals, current_id):
            if not hit and current_id == batch_id and MemoryBatches(self.store).get(batch_id)['state'] == 'done':
                hit.append(True)
                raise sqlite3.OperationalError('synthetic accounting interruption')
            return original_complete(approvals, current_id)

        with patch.object(CandidateApprovals, 'complete', new=interrupt):
            self.backend.memory_writer.write(batch_id)
        self.assertEqual(hit, [True])
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'writing')
        return candidate, proposal, batch_id

    def test_interrupted_candidate_recovers_using_original_workspace(self):
        candidate, proposal, batch_id = self.interrupted_candidate('candidate-recovery')
        original = self.root / 'workspace' / proposal['path']
        inode = original.stat().st_ino
        other = self.mount_other()
        self.restart()
        self.settled()
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'done')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        self.assertEqual(original.stat().st_ino, inode)
        self.assertFalse((other / proposal['path']).exists())

    def test_unprovable_legacy_candidate_recovery_stays_unknown(self):
        candidate, proposal, batch_id = self.interrupted_candidate('candidate-legacy')
        with self.store._write():
            self.store._conn.execute("DELETE FROM memory_workspace_origins WHERE owner_type='batch' AND owner_id=?",
                                     (batch_id,))
        relocated = self.root / 'relocated-workspace'
        (self.root / 'workspace').rename(relocated)
        original = relocated / proposal['path']
        index = MemoryBatches(self.store).index_entries()
        other = self.mount_other()
        self.restart()
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'unknown')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
        self.assertEqual(MemoryBatches(self.store).index_entries(), index)
        self.assertTrue(original.is_file())
        self.assertFalse((other / proposal['path']).exists())

    def test_legacy_proposal_without_origin_gets_a_new_review(self):
        candidate, proposal = self.bundled('candidate-unbound')
        with self.store._write():
            self.store._conn.execute("DELETE FROM memory_workspace_origins WHERE owner_type='decision' AND owner_id=?",
                                     (proposal['decision_id'],))
        other = self.mount_other()
        self.assertEqual(self.answer(proposal, key='answer-unbound')[0], 201)
        self.settled()
        self.assertFalse((self.root / 'workspace' / proposal['path']).exists())
        self.assertFalse((other / proposal['path']).exists())
        new = fixture.review_proposals.get(self.store, candidate['id'])
        self.assertNotEqual(new['decision_id'], proposal['decision_id'])
        self.assertEqual(self.answer(new, key='answer-reissued')[0], 201)
        self.settled()
        self.assertTrue((other / proposal['path']).is_file())
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')

    def test_candidate_store_refuses_forged_workspace_binding(self):
        from core.memory.workspace import capture
        candidate, proposal = self.bundled('candidate-forged-origin')
        other = self.root / 'other-workspace'
        other.mkdir()
        stage = CandidateApprovals.stage

        def forge(approvals, batch_id, **kwargs):
            kwargs['origin'] = capture(other)
            return stage(approvals, batch_id, **kwargs)

        with patch.object(CandidateApprovals, 'stage', new=forge):
            status, body, _ = self.answer(proposal, key='answer-forged-origin')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual(CandidateApprovals(self.store).list(), [])
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
        self.assertFalse((self.root / 'workspace' / proposal['path']).exists())
        self.assertFalse((other / proposal['path']).exists())

    def test_preview_without_workspace_is_reissued_after_setup(self):
        (self.root / 'workspace').rename(self.root / 'old-workspace')
        candidate, proposal = self.bundled('candidate-before-setup')
        workspace = self.root / 'workspace'
        workspace.mkdir()
        status, body, _ = self.answer(proposal, key='answer-before-setup')
        self.assertEqual(status, 201, body)
        new = fixture.review_proposals.get(self.store, candidate['id'])
        self.assertNotEqual(new['decision_id'], proposal['decision_id'])
        self.assertFalse((workspace / proposal['path']).exists())
        self.assertEqual(self.answer(new, key='answer-after-setup')[0], 201)
        self.settled()
        self.assertTrue((workspace / proposal['path']).is_file())

    def test_previewed_workspace_replaced_requires_a_new_review(self):
        candidate, proposal = self.bundled('candidate-replaced')
        (self.root / 'workspace').rename(self.root / 'old-workspace')
        other = self.mount_other()
        status, body, _ = self.answer(proposal, key='answer-replaced')
        self.assertEqual(status, 201, body)
        new = fixture.review_proposals.get(self.store, candidate['id'])
        self.assertNotEqual(new['decision_id'], proposal['decision_id'])
        self.assertFalse((other / proposal['path']).exists())
        self.assertEqual(self.answer(new, key='answer-replaced-new')[0], 201)
        self.settled()
        self.assertTrue((other / proposal['path']).is_file())
