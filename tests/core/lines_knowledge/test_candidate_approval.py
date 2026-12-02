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
from core.backend.decisions import create_decision
from core.backend.registry import LOCAL
from core.backend.sessions import save_text
from core.identity import ProofAuthority
from core.lines_knowledge import candidate_approval, review_proposals, weekly_review
from core.store import StoreError
from core.store.candidate_approval import CandidateApprovals
from core.store.memory_batch import MemoryBatches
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
        self.backend = self.open_backend()
        self.addCleanup(lambda: self.backend.close())
        self.service = LocalService(self.data, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)
        self.counter = 0

    def open_backend(self):
        return Backend(self.store, self.data, proofs=self.proofs,
                       m3_config={'plugin_dir': self.root / 'plugins'}).start()

    def restart(self):
        """A graceful restart on the same ledger: startup hooks run again before any request."""
        self.backend.close()
        self.backend = self.open_backend()

    def call(self, path, body, key):
        return request(self.service, 'POST', path, body, headers={'Idempotency-Key': key})[:2]

    def get(self, path):
        return request(self.service, 'GET', path, None)[:2]

    def candidate(self, key, text, target='memory'):
        source = task_source(self.backend, key, 'owner')
        body = {**source, 'target': target, 'dedupe_key': key, 'content_ref': save_text(self.backend, text, LOCAL)}
        status, candidate = self.call('/v1/memory', body, 'candidate-' + key)
        self.assertEqual(status, 201, candidate)
        return candidate

    def bundled(self, key='one', text=None, target='memory'):
        text = 'Synthetic approved ' + key + '\n' if text is None else text
        candidate = self.candidate(key, text, target)
        weekly_review.consume_schedule(self.backend.m3, {'id': 'week-' + key}, {'kind': 'weekly'})
        return candidate, review_proposals.get(self.store, candidate['id'])

    def answer(self, proposal, answer='批准', key='answer'):
        decision_id = proposal['decision_id'] if isinstance(proposal, dict) else proposal
        proof = self.proofs.issue(b'p19', uuid.uuid4().hex, decision_id, answer)['proof']
        body = {'answer': answer, 'proof': proof}
        status, response = self.call(f'/v1/decisions/{decision_id}/answer', body, key)
        return status, response, body

    def policy(self, stage, **extra):
        """The formal P15 path: a `set_gate_policy` action, then its signed approval."""
        self.counter += 1
        body = {'target': {'kind': 'core'}, 'action': 'set_gate_policy', 'arguments': {'stage': stage, **extra}}
        status, action = self.call('/v1/actions', body, f'policy-{self.counter}')
        self.assertEqual((status, action.get('outcome')), (201, 'decision'), action)
        self.assertEqual(self.answer(action['decision_id'], key=f'policy-answer-{self.counter}')[0], 201)

    def shown(self, decision_id):
        """The Decision as the formal list view publishes it."""
        status, listing = self.get('/v1/decisions')
        self.assertEqual(status, 200)
        return single([item for item in listing['items'] if item['id'] == decision_id])

    def settled(self):
        deadline = time.monotonic() + 5
        while not self.backend.memory_writer.idle():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)

    def action(self, decision_id):
        return self.store.get_action_invocation(decision_id=decision_id)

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
            self.assertEqual((action['status'], action['executed']), ('succeeded', True))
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

    def test_p15_policy_tightened_while_pending_writes_nothing(self):
        """The P15 recheck compares the policy at proposal time with the one at answer time."""
        for present in ({'stage': 'shadow'}, {'stage': 'answer', 'deny_small': True}):
            with self.subTest(present=present):
                self.policy('answer')
                candidate, proposal = self.bundled(f"tight-{self.counter}")
                self.policy(**present)
                status, _, _ = self.answer(proposal, key=f'answer-tight-{self.counter}')
                self.assertEqual(status, 403)
                self.settled()
                self.assertEqual(self.store.get_decision(proposal['decision_id'])['state'], 'open')
                pending = self.action(proposal['decision_id'])
                self.assertEqual((pending['status'], [row['outcome'] for row in pending['checks']]),
                                 ('awaiting_decision', ['decision']))
                self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
                self.assertEqual(CandidateApprovals(self.store).list(), [])
                self.assertEqual(list(self.shared.iterdir()), [])
        # A looser policy is not a tightening: the same approval writes once.
        self.policy('answer')
        candidate, proposal = self.bundled('loose')
        self.policy('read')
        status, _, _ = self.answer(proposal, key='answer-loose')
        self.assertEqual(status, 201)
        self.settled()
        self.assertEqual((self.root / 'workspace' / proposal['path']).read_text(), 'Synthetic approved loose\n')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')

    def test_a_diff_the_view_masks_is_never_written_and_comes_back_verifiable(self):
        """A SHA-256 in the body is masked in the formal view; the hash covers what the human saw."""
        digest = hashlib.sha256(b'p19').hexdigest()
        text = 'Checksum of the fixture: ' + digest + '\n'
        candidate, proposal = self.bundled('sha', text)
        self.assertIn(digest, proposal['diff'])
        self.assertNotIn(digest, self.shown(proposal['decision_id'])['context'])
        from core.memory import batch
        original = batch.write_one
        writes = []

        def counted(*args):
            writes.append(args[1])
            return original(*args)

        with patch.object(batch, 'write_one', side_effect=counted):
            status, answered, _ = self.answer(proposal)
            self.assertEqual((status, answered['state'], answered['answer']), (201, 'answered', '批准'))
            self.settled()
            self.assertEqual((writes, list(self.shared.iterdir()), CandidateApprovals(self.store).list()), ([], [], []))
            self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
            closed = self.action(proposal['decision_id'])
            self.assertEqual((closed['status'], closed['executed'], [row['outcome'] for row in closed['checks']]),
                             ('denied', False, ['decision', 'allow', 'deny']))
            again = review_proposals.get(self.store, candidate['id'])
            self.assertNotEqual(again['decision_id'], proposal['decision_id'])
            self.assertEqual(again['path'], proposal['path'])
            self.assertIn('[REDACTED]', again['diff'])
            self.assertNotIn(digest, again['diff'])
            self.assertEqual(self.store.m5.get_candidate(candidate['id'])['content_ref'], again['source'])
            pending = self.action(again['decision_id'])
            self.assertEqual((pending['status'], [row['outcome'] for row in pending['checks']]),
                             ('awaiting_decision', ['decision']))
            # The formal view shows the new proposal verbatim, and its hash is of the bytes to write.
            self.assertEqual(self.shown(again['decision_id'])['context'].split('\n\n', 1)[1], again['diff'])
            self.assertEqual(review_proposals.added_diff(again['path'], 'Checksum of the fixture: [REDACTED]\n'),
                             again['diff'])
            status, _, _ = self.answer(again, key='answer-sha-again')
            self.assertEqual(status, 201)
            self.settled()
            path = self.root / 'workspace' / again['path']
            self.assertEqual(path.read_text(), 'Checksum of the fixture: [REDACTED]\n')
            self.assertEqual(len(writes), 1)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), again['source']['sha256'])
            self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
            receipt, = CandidateApprovals(self.store).list()
            self.assertEqual((receipt['decision_id'], receipt['diff_sha256']),
                             (again['decision_id'], hashlib.sha256(again['diff'].encode()).hexdigest()))
            self.assertEqual((self.action(again['decision_id'])['status'],), ('succeeded',))

    def test_each_target_writes_into_its_own_proposal_directory(self):
        """lesson, runbook and rule candidates are written where their proposal says; a rule stays a
        saved suggestion. Only the memory area is a readable index."""
        for target, folder in (('lesson', 'lessons'), ('runbook', 'runbooks'), ('rule', 'lessons'), ('memory', 'memory')):
            with self.subTest(target=target):
                candidate, proposal = self.bundled(target, target=target)
                self.assertEqual(proposal['path'], f'03.knowledge/{folder}/{proposal["path"].rsplit("/", 1)[1]}')
                status, _, _ = self.answer(proposal, key='answer-' + target)
                self.assertEqual(status, 201)
                self.settled()
                path = self.root / 'workspace' / proposal['path']
                self.assertEqual(path.read_text(), 'Synthetic approved ' + target + '\n')
                self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
                self.assertEqual(self.action(proposal['decision_id'])['status'], 'succeeded')
                entries = MemoryBatches(self.store).index_entries()
                self.assertEqual([entry['path'] for entry in entries], [proposal['path']] if target == 'memory' else [])
        self.assertEqual([path.name for path in sorted(self.shared.iterdir())],
                         [proposal['path'].rsplit('/', 1)[1]])
        self.assertEqual({'set_gate_policy', 'guarded_tool'} & {row['action'] for row in self.store.list_action_invocations()['items']}, set())

    def test_a_finished_batch_closes_its_action_now_and_after_a_restart(self):
        candidate, proposal = self.bundled('done')
        with patch.object(CandidateApprovals, '_finish', return_value=None):  # a crash after the candidate moved on
            status, _, _ = self.answer(proposal)
            self.assertEqual(status, 201)
            self.settled()
        self.assertEqual((self.store.m5.get_candidate(candidate['id'])['state'], self.action(proposal['decision_id'])['status']),
                         ('accepted', 'queued'))
        CandidateApprovals(self.store).complete_done()
        action = self.action(proposal['decision_id'])
        self.assertEqual((action['status'], action['executed'], [row['outcome'] for row in action['checks']]),
                         ('succeeded', True, ['decision', 'allow']))

        candidate, proposal = self.bundled('crash')
        with patch.object(CandidateApprovals, 'complete', return_value=None):  # a crash after the batch finished
            status, _, _ = self.answer(proposal, key='answer-crash')
            self.assertEqual(status, 201)
            self.settled()
        self.assertEqual((self.store.m5.get_candidate(candidate['id'])['state'], self.action(proposal['decision_id'])['status']),
                         ('bundled', 'queued'))
        self.restart()
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        action = self.action(proposal['decision_id'])
        self.assertEqual((action['status'], action['executed']), ('succeeded', True))
        self.assertEqual(len(list(self.shared.iterdir())), 2)

        candidate, proposal = self.bundled('interrupted')
        self.backend.memory_writer.drain = lambda: None  # the writer never picks this batch up
        try:
            status, _, _ = self.answer(proposal, key='answer-interrupted')
            self.assertEqual(status, 201)
            batch_id, = [row['batch_id'] for row in CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])]
            journal = MemoryBatches(self.store)
            journal.start(batch_id)
            journal.recover()  # what startup does to a batch a crash left `writing`
            self.assertEqual(journal.get(batch_id)['state'], 'unknown')
        finally:
            del self.backend.memory_writer.drain
        self.restart()
        action = self.action(proposal['decision_id'])
        self.assertEqual((action['status'], action['executed'], action['outcome']), ('unknown', False, 'allow'))
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')

    def test_a_proposal_from_before_action_records_gets_a_new_decision_at_startup(self):
        """P18's bundle: a Decision and the proposal row, no action record to answer into."""
        text = 'Synthetic legacy proposal\n'
        candidate = self.candidate('legacy', text)
        path = f"03.knowledge/memory/{hashlib.sha256(candidate['id'].encode()).hexdigest()[:32]}.md"
        diff = review_proposals.added_diff(path, text)
        decision = create_decision(self.backend, 'P18 context\n\n' + diff, [review_proposals.APPROVE, review_proposals.REJECT],
            review_proposals.REJECT, action={'target': {'kind': 'core'}, 'action': review_proposals.ACTION,
                                             'arguments': {'candidate_id': candidate['id']}},
            action_approve_option=review_proposals.APPROVE)
        snapshot = {'source': candidate['content_ref'], 'origin_trust': candidate['origin_trust']}
        self.store.execute_idempotent(*review_proposals._SNAPSHOT, candidate['id'], {}, lambda: (201, snapshot))
        proposal = self.store.m5.bundle_candidate(candidate['id'], decision['id'], path, diff)
        with self.assertRaises(StoreError) as missing:
            self.action(decision['id'])
        self.assertEqual(missing.exception.code, 'NOT_FOUND')
        self.assertEqual(self.answer(decision['id'], key='answer-legacy-old')[0], 403)

        candidate_approval.startup(self.backend)
        again = review_proposals.get(self.store, candidate['id'])
        self.assertNotEqual(again['decision_id'], decision['id'])
        self.assertEqual((again['diff'], again['diff_sha256'], again['path'], again['source']),
                         (diff, proposal['diff_sha256'], path, candidate['content_ref']))
        self.assertEqual(self.store.get_decision(decision['id'])['state'], 'expired')
        pending = self.action(again['decision_id'])
        self.assertEqual((pending['status'], [row['outcome'] for row in pending['checks']]), ('awaiting_decision', ['decision']))
        self.assertEqual(self.shown(again['decision_id'])['context'].split('\n\n', 1)[1], diff)
        candidate_approval.startup(self.backend)  # idempotent: the second startup re-issues nothing
        self.assertEqual(review_proposals.get(self.store, candidate['id'])['decision_id'], again['decision_id'])
        status, _, _ = self.answer(again, key='answer-legacy')
        self.assertEqual(status, 201)
        self.settled()
        self.assertEqual((self.root / 'workspace' / path).read_text(), text)
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        self.assertEqual(len(list(self.shared.iterdir())), 1)

    def test_rejection_is_durable_and_stages_no_batch(self):
        candidate, proposal = self.bundled('reject')
        status, _, _ = self.answer(proposal, '拒绝')
        self.assertEqual(status, 201)
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'rejected')
        self.assertEqual(CandidateApprovals(self.store).list(), [])
        self.assertEqual(list(self.shared.iterdir()), [])


def single(rows):
    assert len(rows) == 1, rows
    return rows[0]


if __name__ == '__main__':
    unittest.main()
