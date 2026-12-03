"""One independently asserted end-to-end case for each Python review finding.

The two Swift findings live in ConversationTests.  Test names identify the
review round and finding; the fixture helpers use real local service routes.
"""
import ast
import hashlib
import inspect
from pathlib import Path
import sqlite3
import sys
import textwrap
import threading
import time
import unittest
from unittest.mock import patch
import uuid

import test_candidate_approval as fixture

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend.decisions import expire_decision
from core.backend.registry import LOCAL
from core.identity import ProofAuthority
from core.lines_knowledge import candidate_approval, review_proposals
from core.memory import batch
from core.store import StoreError
from core.store.candidate_approval import CandidateApprovals
from core.store.memory_batch import MemoryBatches

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'memory'))
import test_p21_batch as p21  # noqa: E402


class CandidateReviewRegressions(unittest.TestCase):
    setUp = fixture.CandidateApprovalTests.setUp
    open_backend = fixture.CandidateApprovalTests.open_backend
    call = fixture.CandidateApprovalTests.call
    get = fixture.CandidateApprovalTests.get
    candidate = fixture.CandidateApprovalTests.candidate
    bundled = fixture.CandidateApprovalTests.bundled
    answer = fixture.CandidateApprovalTests.answer
    policy = fixture.CandidateApprovalTests.policy
    shown = fixture.CandidateApprovalTests.shown
    settled = fixture.CandidateApprovalTests.settled
    action = fixture.CandidateApprovalTests.action
    legacy = fixture.CandidateApprovalTests.legacy
    legacy_action_state = fixture.CandidateApprovalTests.legacy_action_state

    def restart_persisted(self):
        """Close and reopen both the SQLite connection and the local service."""
        self.service.close()
        self.backend.close()
        self.store.close()
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)
        self.proofs = ProofAuthority(self.store, LOCAL, b'k' * 32)
        self.backend = Backend(self.store, self.data, proofs=self.proofs,
                               m3_config={'plugin_dir': self.root / 'plugins'})
        self.addCleanup(self.backend.close)
        self.service = LocalService(self.data, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)
        self.backend.start()

    def test_review_1_finding_1_masked_sha_requires_a_new_approval(self):
        digest = hashlib.sha256(b'review-1-synthetic').hexdigest()
        candidate, proposal = self.bundled('r1-sha', 'Checksum: ' + digest + '\n')
        self.assertNotEqual(self.shown(proposal['decision_id'])['context'].split('\n\n', 1)[1], proposal['diff'])
        with patch.object(batch, 'write_one', wraps=batch.write_one) as writes:
            self.assertEqual(self.answer(proposal, key='r1-first')[0], 201)
            self.settled()
            self.assertEqual((writes.call_count, list(self.shared.iterdir()), CandidateApprovals(self.store).list()),
                             (0, [], []))
            new = review_proposals.get(self.store, candidate['id'])
            self.assertNotEqual(new['decision_id'], proposal['decision_id'])
            self.assertEqual(self.shown(new['decision_id'])['context'].split('\n\n', 1)[1], new['diff'])
            self.assertNotIn(digest, new['diff'])
            self.assertEqual(self.answer(new, key='r1-again')[0], 201)
            self.settled()
            path = self.root / 'workspace' / new['path']
            self.assertEqual(review_proposals.added_diff(new['path'], path.read_text()), new['diff'])
            receipt, = CandidateApprovals(self.store).list()
            self.assertEqual(receipt['diff_sha256'], hashlib.sha256(new['diff'].encode()).hexdigest())
            self.assertEqual(writes.call_count, 1)

    def test_review_1_finding_2_p15_policy_tightening_stops_write(self):
        self.policy('answer')
        candidate, proposal = self.bundled('r1-tightened')
        self.policy('shadow')
        self.assertEqual(self.answer(proposal, key='r1-tightened-answer')[0], 403)
        self.settled()
        self.assertEqual(CandidateApprovals(self.store).list(decision_id=proposal['decision_id']), [])
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
        self.assertEqual(list(self.shared.iterdir()), [])
        self.assertEqual([check['outcome'] for check in self.action(proposal['decision_id'])['checks']], ['decision'])

    def test_review_1_finding_3_all_candidate_targets_use_proposed_paths(self):
        for target, folder in (('lesson', 'lessons'), ('runbook', 'runbooks'), ('rule', 'lessons')):
            with self.subTest(target=target):
                candidate, proposal = self.bundled('r1-' + target, target=target)
                self.assertTrue(proposal['path'].startswith('03.knowledge/' + folder + '/'))
                self.assertEqual(self.answer(proposal, key='r1-answer-' + target)[0], 201)
                self.settled()
                path = self.root / 'workspace' / proposal['path']
                self.assertEqual(path.read_text(), 'Synthetic approved r1-' + target + '\n')
                self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
                self.assertEqual(self.action(proposal['decision_id'])['status'], 'succeeded')
                self.assertEqual(MemoryBatches(self.store).index_entries(), [])
        self.assertEqual(list(self.shared.iterdir()), [])
        self.assertFalse(any(row['action'] == 'set_gate_policy'
                             for row in self.store.list_action_invocations()['items']))

    def test_review_1_finding_4_completed_write_closes_original_action(self):
        candidate, proposal = self.bundled('r1-accounted')
        with patch.object(batch, 'write_one', wraps=batch.write_one) as writes:
            self.assertEqual(self.answer(proposal, key='r1-accounted-answer')[0], 201)
            self.settled()
            receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
            path = self.root / 'workspace' / proposal['path']
            inode = path.stat().st_ino
            self.assertEqual((MemoryBatches(self.store).get(receipt['batch_id'])['state'],
                              self.store.m5.get_candidate(candidate['id'])['state'],
                              self.action(proposal['decision_id'])['status']), ('done', 'accepted', 'succeeded'))
            self.restart_persisted()
            self.settled()
            self.assertEqual((self.action(proposal['decision_id'])['status'],
                              self.action(proposal['decision_id'])['executed']), ('succeeded', True))
            self.assertEqual((writes.call_count, path.stat().st_ino), (1, inode))

    def test_review_2_finding_1_changed_display_filter_requires_reissue(self):
        hidden = 'synthetic-filter-for-review'
        with patch.object(self.backend, 'redaction_values', return_value=(hidden,)):
            candidate, proposal = self.bundled('r2-filter', 'Review ' + hidden + '\n')
            seen = self.shown(proposal['decision_id'])['context'].split('\n\n', 1)[1]
            self.assertNotEqual(seen, proposal['diff'])
        self.assertEqual(self.answer(proposal, key='r2-old-filter')[0], 201)
        self.settled()
        self.assertFalse((self.root / 'workspace' / proposal['path']).exists())
        self.assertEqual(CandidateApprovals(self.store).list(), [])
        new = review_proposals.get(self.store, candidate['id'])
        self.assertNotEqual(new['decision_id'], proposal['decision_id'])
        self.assertEqual(self.shown(new['decision_id'])['context'].split('\n\n', 1)[1], new['diff'])
        self.assertEqual(self.answer(new, key='r2-new-filter')[0], 201)
        self.settled()
        self.assertEqual((self.root / 'workspace' / new['path']).read_text(), 'Review ' + hidden + '\n')

    def test_review_2_finding_2_legacy_sha_and_isolated_migration_retry(self):
        digest = hashlib.sha256(b'review-2-legacy').hexdigest()
        bad, old_bad, old_bad_diff = self.legacy('r2-bad-legacy', 'Synthetic retry\n')
        good, old_good, old_good_diff = self.legacy('r2-sha-legacy', 'Old checksum ' + digest + '\n')
        original = review_proposals.reissue

        def fail_one(backend, candidate, proposal, **kwargs):
            result = original(backend, candidate, proposal, **kwargs)
            if candidate['id'] == bad['id']:
                raise StoreError('CONFLICT', 'synthetic migration error')
            return result

        with patch.object(review_proposals, 'reissue', new=fail_one):
            self.restart_persisted()
        self.assertEqual(review_proposals.get(self.store, bad['id'])['decision_id'], old_bad['id'])
        self.assertEqual(self.store.get_decision(old_bad['id'])['state'], 'open')
        self.assertIn(old_bad_diff, self.store.get_decision(old_bad['id'])['context'])
        new = review_proposals.get(self.store, good['id'])
        self.assertNotEqual(new['decision_id'], old_good['id'])
        self.assertEqual(self.store.get_decision(old_good['id'])['state'], 'expired')
        self.assertIn(old_good_diff, self.store.get_decision(old_good['id'])['context'])
        self.assertNotIn(digest, new['diff'])
        self.assertEqual(self.shown(new['decision_id'])['context'].split('\n\n', 1)[1], new['diff'])
        candidate_approval.startup(self.backend)
        self.assertNotEqual(review_proposals.get(self.store, bad['id'])['decision_id'], old_bad['id'])
        self.assertEqual(self.answer(new, key='r2-legacy-approve')[0], 201)
        self.settled()
        path = self.root / 'workspace' / new['path']
        self.assertEqual(review_proposals.added_diff(new['path'], path.read_text()), new['diff'])

    def test_review_2_finding_3_expiry_after_approval_preserves_completion(self):
        candidate, proposal = self.bundled('r2-expired')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='r2-expire-answer')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'approved')
        expire_decision(self.backend, proposal['decision_id'])
        self.restart_persisted()
        self.settled()
        self.assertEqual((MemoryBatches(self.store).get(receipt['batch_id'])['state'],
                          self.store.m5.get_candidate(candidate['id'])['state'],
                          self.action(proposal['decision_id'])['status']), ('done', 'accepted', 'succeeded'))
        self.assertTrue((self.root / 'workspace' / proposal['path']).is_file())

    def test_review_2_finding_4_unknown_action_recovers_from_approved_batch(self):
        candidate, proposal = self.bundled('r2-unknown')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='r2-unknown-answer')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        self.legacy_action_state(receipt['invocation_id'], 'unknown')
        self.assertEqual((self.action(proposal['decision_id'])['status'],
                          self.action(proposal['decision_id'])['executed']), ('unknown', False))
        self.restart_persisted()
        self.settled()
        self.assertEqual((MemoryBatches(self.store).get(receipt['batch_id'])['state'],
                          self.store.m5.get_candidate(candidate['id'])['state'],
                          self.action(proposal['decision_id'])['status'],
                          self.action(proposal['decision_id'])['executed']), ('done', 'accepted', 'succeeded', True))

    def test_review_2_finding_5_rollback_uses_each_original_directory(self):
        for target, folder in (('memory', 'memory'), ('lesson', 'lessons'), ('runbook', 'runbooks'), ('rule', 'lessons')):
            with self.subTest(target=target):
                _, proposal = self.bundled('r2-rollback-' + target, target=target)
                self.assertEqual(self.answer(proposal, key='r2-approve-' + target)[0], 201)
                self.settled()
                path = self.root / 'workspace' / proposal['path']
                self.assertEqual(path.parent.name, folder)
                self.assertTrue(path.is_file())
                receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
                request = {'target': {'kind': 'core'}, 'action': 'memory_rollback',
                           'arguments': {'batch_id': receipt['batch_id']}}
                status, action = self.call('/v1/actions', request, 'r2-rollback-' + target)
                self.assertEqual((status, action['status']), (201, 'succeeded'))
                self.assertFalse(path.exists())
                self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'rolled_back')
                self.assertIsNone(MemoryBatches(self.store).index_row(proposal['path']))

    def test_review_3_finding_2_immediate_rollback_preserves_result(self):
        candidate, proposal = self.bundled('r3-rollback', target='lesson')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='r3-rollback-answer')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        journal = MemoryBatches(self.store)
        reached, proceed = threading.Event(), threading.Event()
        original = CandidateApprovals.complete

        def pause_at_done(approvals, batch_id):
            if batch_id == receipt['batch_id'] and journal.get(batch_id)['state'] == 'done' and not self.store._conn.in_transaction:
                reached.set()
                if not proceed.wait(10):
                    raise AssertionError('rollback did not finish')
            return original(approvals, batch_id)

        request = {'target': {'kind': 'core'}, 'action': 'memory_rollback',
                   'arguments': {'batch_id': receipt['batch_id']}}
        with patch.object(CandidateApprovals, 'complete', new=pause_at_done):
            worker = threading.Thread(target=self.backend.memory_writer.write, args=(receipt['batch_id'],))
            worker.start()
            try:
                self.assertTrue(reached.wait(10), 'writer did not reach the first externally visible done state')
                status, result = self.call('/v1/actions', request, 'r3-immediate-rollback')
                self.assertEqual((status, result['status']), (201, 'succeeded'))
            finally:
                proceed.set()
                worker.join(10)
            self.assertFalse(worker.is_alive())
        self.restart_persisted()
        self.assertFalse((self.root / 'workspace' / proposal['path']).exists())
        self.assertEqual((MemoryBatches(self.store).get(receipt['batch_id'])['state'],
                          self.store.m5.get_candidate(candidate['id'])['state'],
                          self.action(proposal['decision_id'])['status'],
                          self.action(proposal['decision_id'])['executed']), ('rolled_back', 'accepted', 'succeeded', True))

    def test_review_3_finding_3_original_recovery_assertions(self):
        # Freeze the three pre-existing assertions as syntax, as well as testing
        # their actual behavior below; editing the old test cannot weaken this case.
        source = inspect.getsource(fixture.CandidateApprovalTests.test_a_finished_batch_closes_its_action_now_and_after_a_restart)
        tree = ast.parse(textwrap.dedent(source))
        actual = {ast.dump(node, include_attributes=False) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
        for expected in (
            "self.assertEqual((self.store.m5.get_candidate(candidate['id'])['state'], self.action(proposal['decision_id'])['status']), ('accepted', 'queued'))",
            "self.assertEqual((self.store.m5.get_candidate(candidate['id'])['state'], self.action(proposal['decision_id'])['status']), ('bundled', 'queued'))",
            "self.assertEqual((action['status'], action['executed'], action['outcome']), ('unknown', False, 'allow'))",
        ):
            self.assertIn(ast.dump(ast.parse(expected).body[0], include_attributes=False), actual)
        candidate, proposal = self.bundled('r3-original-one')
        with patch.object(CandidateApprovals, '_finish', return_value=None):
            self.assertEqual(self.answer(proposal, key='r3-original-one-answer')[0], 201)
            self.settled()
        self.assertEqual((self.store.m5.get_candidate(candidate['id'])['state'],
                          self.action(proposal['decision_id'])['status']), ('accepted', 'queued'))
        candidate, proposal = self.bundled('r3-original-two')
        with patch.object(CandidateApprovals, 'complete', return_value=None):
            self.assertEqual(self.answer(proposal, key='r3-original-two-answer')[0], 201)
            self.settled()
        self.assertEqual((self.store.m5.get_candidate(candidate['id'])['state'],
                          self.action(proposal['decision_id'])['status']), ('bundled', 'queued'))
        candidate, proposal = self.bundled('r3-original-three')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='r3-original-three-answer')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        journal = MemoryBatches(self.store)
        journal.start(receipt['batch_id'])
        journal.recover()
        self.restart_persisted()
        action = self.action(proposal['decision_id'])
        self.assertEqual((action['status'], action['executed'], action['outcome']), ('unknown', False, 'allow'))
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')

    def test_review_4_finding_1_transient_accounting_error_recovers_without_rewrite(self):
        candidate, proposal = self.bundled('review4-accounting')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='review4-accounting-answer')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        journal = MemoryBatches(self.store)
        original = CandidateApprovals.complete
        faults = []

        def one_transient(approvals, batch_id):
            if not faults and journal.get(batch_id)['state'] == 'done':
                faults.append(batch_id)
                raise sqlite3.OperationalError('synthetic temporary database error')
            return original(approvals, batch_id)

        with patch.object(CandidateApprovals, 'complete', new=one_transient), \
             patch.object(batch, 'write_one', wraps=batch.write_one) as writes:
            self.backend.memory_writer.write(receipt['batch_id'])
            item, = journal.items(receipt['batch_id'])
            path = self.root / 'workspace' / proposal['path']
            inode = path.stat().st_ino
            self.assertEqual(faults, [receipt['batch_id']])
            self.assertEqual((journal.get(receipt['batch_id'])['state'], item['state']), ('writing', 'written'))
            self.assertEqual((self.store.m5.get_candidate(candidate['id'])['state'],
                              self.action(proposal['decision_id'])['status']), ('bundled', 'queued'))
            self.restart_persisted()
            self.settled()
            journal = MemoryBatches(self.store)
            self.assertEqual((journal.get(receipt['batch_id'])['state'],
                              self.store.m5.get_candidate(candidate['id'])['state'],
                              self.action(proposal['decision_id'])['status']), ('done', 'accepted', 'succeeded'))
            self.assertEqual(path.read_text(), 'Synthetic approved review4-accounting\n')
            self.assertEqual((writes.call_count, path.stat().st_ino), (1, inode))
            self.restart_persisted()
            self.settled()
            self.assertEqual((writes.call_count, path.stat().st_ino), (1, inode))

    def test_review_5_finding_1_only_candidate_batches_defer_accounting(self):
        # Fifth review, finding 1: the same SQLite failure must preserve P19
        # recovery while leaving ordinary P21 batches immediately rollbackable.
        faults = []
        original_finish = MemoryBatches.finish

        def failing_finish(journal, batch_id, state, **kwargs):
            try:
                return original_finish(journal, batch_id, state, **kwargs)
            except sqlite3.IntegrityError as error:
                faults.append((batch_id, str(error)))
                raise

        def interrupt_accounting(batch_id):
            with self.store._write():
                self.store._conn.execute("""CREATE TEMP TRIGGER review5_accounting_fault
                    BEFORE UPDATE OF state ON memory_batches WHEN NEW.state='done'
                    BEGIN SELECT RAISE(ABORT, 'synthetic sqlite accounting failure'); END""")
            try:
                with patch.object(MemoryBatches, 'finish', new=failing_finish):
                    self.backend.memory_writer.write(batch_id)
            finally:
                with self.store._write():
                    self.store._conn.execute('DROP TRIGGER review5_accounting_fault')

        candidate, proposal = self.bundled('review5-candidate', target='lesson')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='review5-candidate-answer')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        candidate_batch = receipt['batch_id']
        with patch.object(batch, 'write_one', wraps=batch.write_one) as writes:
            interrupt_accounting(candidate_batch)
            journal = MemoryBatches(self.store)
            item, = journal.items(candidate_batch)
            path = self.root / 'workspace' / proposal['path']
            inode = path.stat().st_ino
            self.assertEqual((journal.get(candidate_batch)['state'], item['state']), ('writing', 'written'))
            self.assertEqual((self.store.m5.get_candidate(candidate['id'])['state'],
                              self.action(proposal['decision_id'])['status']), ('bundled', 'queued'))
            self.restart_persisted()
            self.settled()
            self.assertEqual((MemoryBatches(self.store).get(candidate_batch)['state'],
                              self.store.m5.get_candidate(candidate['id'])['state'],
                              self.action(proposal['decision_id'])['status']), ('done', 'accepted', 'succeeded'))
            self.assertEqual(path.read_text(), 'Synthetic approved review5-candidate\n')
            self.assertEqual(hashlib.sha256(review_proposals.added_diff(proposal['path'], path.read_text())
                                            .encode()).hexdigest(), receipt['diff_sha256'])
            self.assertEqual((writes.call_count, path.stat().st_ino), (1, inode))

            # Reuse the same service and database, which now contain a P19
            # approval, to exercise a separately approved ordinary P21 batch.
            ordinary = p21.BatchTests()
            ordinary.root, ordinary.data, ordinary.shared = self.root, self.data, self.shared
            ordinary.store, ordinary.backend, ordinary.service = self.store, self.backend, self.service
            ordinary.source = self.root / 'source/claude-cache'
            p21.cache(ordinary.source)
            document = ordinary.preview('review5-ordinary')
            action, items = ordinary.propose(document, ('preference',), 'review5-ordinary')
            self.backend.memory_writer.drain = lambda: None
            self.assertEqual(ordinary.answer(action['decision_id'], key='review5-ordinary-answer')[0], 201)
            ordinary_batch, = MemoryBatches(self.store).by_decision(action['decision_id'])
            ordinary_id = ordinary_batch['id']
            self.assertEqual(CandidateApprovals(self.store).list(decision_id=action['decision_id']), [])
            interrupt_accounting(ordinary_id)
            journal = MemoryBatches(self.store)
            written, = journal.items(ordinary_id)
            ordinary_path = self.root / 'workspace' / items[0]['path']
            self.assertEqual(faults, [(candidate_batch, 'synthetic sqlite accounting failure'),
                                      (ordinary_id, 'synthetic sqlite accounting failure')])
            self.assertEqual((journal.get(ordinary_id)['state'], written['state']), ('failed', 'written'))
            self.assertTrue(ordinary_path.is_file())
            self.assertIsNotNone(journal.index_row(items[0]['path']))
            status, rollback = ordinary.action('memory_rollback', {'batch_id': ordinary_id}, 'review5-rollback')
            self.assertEqual((status, rollback['status']), (201, 'succeeded'))
            self.assertEqual(journal.get(ordinary_id)['state'], 'rolled_back')
            self.assertFalse(ordinary_path.exists())
            self.assertIsNone(journal.index_row(items[0]['path']))
            self.assertEqual((writes.call_count, path.stat().st_ino), (2, inode))


class BatchReviewRegressions(unittest.TestCase):
    setUp = p21.BatchTests.setUp
    open_store = p21.BatchTests.open_store
    open_backend = p21.BatchTests.open_backend
    open_service = p21.BatchTests.open_service
    call = p21.BatchTests.call
    action = p21.BatchTests.action
    content = p21.BatchTests.content
    preview = p21.BatchTests.preview
    propose = p21.BatchTests.propose
    answer = p21.BatchTests.answer
    settled = p21.BatchTests.settled
    observe = p21.BatchTests.observe
    entries = p21.BatchTests.entries

    def test_review_1_finding_5_unapproved_p21_write_is_refused(self):
        # The later owner authorization permits 201 after a human approves;
        # the original safety condition still forbids an unapproved batch.
        from core.memory.batch_actions import _selection, _targets
        document = self.preview('review-one-five')
        action, _ = self.propose(document, ('preference',), 'review-one-five')
        self.backend.memory_writer.wake()
        self.settled()
        self.assertEqual((self.observe('batches'), self.entries(), list(self.shared.iterdir())), ([], {}, []))
        arguments = self.store.get_action_invocation(action['id'])['arguments']
        items = _targets(self.backend, _selection(self.backend, arguments))
        with self.assertRaises(StoreError) as refused:
            MemoryBatches(self.store).stage(uuid.uuid4().hex, decision_id=action['decision_id'],
                                            preview_id=arguments['preview_id'], principal=LOCAL, items=items)
        self.assertEqual(refused.exception.code, 'HUMAN_PROOF_REQUIRED')
        self.assertEqual(self.answer(action['decision_id'], '拒绝', 'review-one-five-reject')[0], 201)
        self.settled()
        self.assertEqual((self.observe('batches'), list(self.shared.iterdir())), ([], []))
