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
        self.service.close()
        self.backend.close()
        self.backend = Backend(self.store, self.data, proofs=self.proofs,
                               m3_config={'plugin_dir': self.root / 'plugins'})
        # Production starts the listener and its redaction identity before backend hooks.
        self.service = LocalService(self.data, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)
        self.backend.start()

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

    def test_changed_display_filter_requires_a_fresh_decision(self):
        """The exact formal view and its filtering configuration are part of the approval."""
        hidden = 'synthetic-mask-value'
        with patch.object(self.backend, 'redaction_values', return_value=(hidden,)):
            candidate, proposal = self.bundled('filter', 'Review ' + hidden + ' here\n')
            displayed = self.shown(proposal['decision_id'])['context'].split('\n\n', 1)[1]
            self.assertNotEqual(displayed, proposal['diff'])
        status, _, _ = self.answer(proposal, key='answer-filter')
        self.assertEqual(status, 201)
        self.settled()
        self.assertEqual(CandidateApprovals(self.store).list(), [])
        self.assertFalse((self.root / 'workspace' / proposal['path']).exists())
        self.assertEqual(self.action(proposal['decision_id'])['status'], 'denied')
        fresh = review_proposals.get(self.store, candidate['id'])
        self.assertNotEqual(fresh['decision_id'], proposal['decision_id'])
        self.assertEqual(self.shown(fresh['decision_id'])['context'].split('\n\n', 1)[1], fresh['diff'])
        self.assertEqual(self.answer(fresh, key='answer-filter-fresh')[0], 201)
        self.settled()
        self.assertEqual((self.root / 'workspace' / fresh['path']).read_text(), 'Review ' + hidden + ' here\n')
        receipt, = CandidateApprovals(self.store).list()
        self.assertEqual(receipt['diff_sha256'], hashlib.sha256(fresh['diff'].encode()).hexdigest())

    def test_display_change_then_filter_restore_still_requires_new_decision(self):
        hidden = 'synthetic-transient-filter'
        candidate, proposal = self.bundled('filter-restored', 'Review ' + hidden + ' here\n')
        with patch.object(self.backend, 'redaction_values', return_value=(hidden,)):
            shown = self.shown(proposal['decision_id'])['context'].split('\n\n', 1)[1]
            self.assertNotEqual(shown, proposal['diff'])
        self.assertEqual(self.answer(proposal, key='answer-filter-restored')[0], 201)
        self.settled()
        self.assertEqual(CandidateApprovals(self.store).list(), [])
        self.assertFalse((self.root / 'workspace' / proposal['path']).exists())
        self.assertNotEqual(review_proposals.get(self.store, candidate['id'])['decision_id'], proposal['decision_id'])

    def test_masked_action_name_cannot_hide_a_changed_formal_view(self):
        hidden = 'synthetic-body-to-mask'
        candidate, proposal = self.bundled('masked-action', 'Review ' + hidden + ' here\n')
        with patch.object(self.backend, 'redaction_values', return_value=(hidden, 'accept_candidate')):
            view = self.shown(proposal['decision_id'])
            self.assertEqual(view['action']['action'], '[REDACTED]')
            self.assertNotIn(hidden, view['context'])
        self.assertEqual(self.answer(proposal, key='answer-masked-action')[0], 201)
        self.settled()
        self.assertEqual(CandidateApprovals(self.store).list(), [])
        self.assertFalse((self.root / 'workspace' / proposal['path']).exists())
        self.assertNotEqual(review_proposals.get(self.store, candidate['id'])['decision_id'], proposal['decision_id'])

    def test_streamed_display_change_then_restore_requires_new_decision(self):
        for kind in ('snapshot', 'page'):
            with self.subTest(kind=kind):
                hidden = 'synthetic-stream-filter-' + kind
                candidate, proposal = self.bundled('stream-' + kind, 'Review ' + hidden + ' here\n')
                with patch.object(self.backend.events, 'redaction_values', return_value=(hidden,)):
                    if kind == 'snapshot':
                        decisions = self.backend.events.snapshot()['objects']['decisions']
                    else:
                        events = self.backend.events.page(limit=100)['items']
                        decisions = [event['data'] for event in events if event['type'] == 'decision.created']
                    shown = single([item for item in decisions if item['id'] == proposal['decision_id']])
                    self.assertNotIn(hidden, shown['context'])
                self.assertEqual(self.answer(proposal, key='answer-stream-' + kind)[0], 201)
                self.settled()
                self.assertEqual(CandidateApprovals(self.store).list(decision_id=proposal['decision_id']), [])
                self.assertFalse((self.root / 'workspace' / proposal['path']).exists())
                self.assertNotEqual(review_proposals.get(self.store, candidate['id'])['decision_id'], proposal['decision_id'])

    def test_filter_configuration_change_requires_reissue_even_if_diff_is_unchanged(self):
        with patch.object(self.backend, 'redaction_values', return_value=('synthetic-unused-filter',)):
            candidate, proposal = self.bundled('filter-unused')
            self.assertEqual(self.shown(proposal['decision_id'])['context'].split('\n\n', 1)[1], proposal['diff'])
        self.assertEqual(self.answer(proposal, key='answer-filter-unused')[0], 201)
        self.settled()
        self.assertEqual(CandidateApprovals(self.store).list(), [])
        fresh = review_proposals.get(self.store, candidate['id'])
        self.assertNotEqual(fresh['decision_id'], proposal['decision_id'])
        self.assertFalse((self.root / 'workspace' / proposal['path']).exists())

    def legacy(self, key, text):
        candidate = self.candidate(key, text)
        path = f"03.knowledge/memory/{hashlib.sha256(candidate['id'].encode()).hexdigest()[:32]}.md"
        diff = review_proposals.added_diff(path, text)
        decision = create_decision(self.backend, 'P18 context\n\n' + diff,
            [review_proposals.APPROVE, review_proposals.REJECT], review_proposals.REJECT,
            action={'target': {'kind': 'core'}, 'action': review_proposals.ACTION,
                    'arguments': {'candidate_id': candidate['id']}}, action_approve_option=review_proposals.APPROVE)
        snapshot = {'source': candidate['content_ref'], 'origin_trust': candidate['origin_trust']}
        self.store.execute_idempotent(*review_proposals._SNAPSHOT, candidate['id'], {}, lambda: (201, snapshot))
        self.store.m5.bundle_candidate(candidate['id'], decision['id'], path, diff)
        return candidate, decision, diff

    def test_legacy_sha_proposal_survives_restart_and_is_reissued_verbatim(self):
        digest = hashlib.sha256(b'legacy synthetic').hexdigest()
        text = 'Previous checksum: ' + digest + '\n'
        candidate, old, old_diff = self.legacy('legacy-sha', text)
        self.restart()
        fresh = review_proposals.get(self.store, candidate['id'])
        self.assertNotEqual(fresh['decision_id'], old['id'])
        self.assertEqual(self.store.get_decision(old['id'])['state'], 'expired')
        self.assertIn(old_diff, self.store.get_decision(old['id'])['context'])
        self.assertIn('[REDACTED]', fresh['diff'])
        self.assertEqual(self.shown(fresh['decision_id'])['context'].split('\n\n', 1)[1], fresh['diff'])
        self.assertEqual(self.answer(fresh, key='answer-legacy-sha')[0], 201)
        self.settled()
        self.assertEqual((self.root / 'workspace' / fresh['path']).read_text(), 'Previous checksum: 8[REDACTED]\n')

    def test_one_legacy_migration_failure_is_isolated_and_retried(self):
        bad, old, old_diff = self.legacy('legacy-failure', 'Synthetic retry\n')
        good, good_old, _ = self.legacy('legacy-good', 'Synthetic good\n')
        original = review_proposals.reissue
        def fail_one(backend, candidate, proposal, **kwargs):
            result = original(backend, candidate, proposal, **kwargs)
            if candidate['id'] == bad['id']:
                raise StoreError('CONFLICT', 'synthetic migration fault after reissue')
            return result
        with patch.object(review_proposals, 'reissue', side_effect=fail_one):
            candidate_approval.startup(self.backend)
        self.assertEqual(review_proposals.get(self.store, bad['id'])['decision_id'], old['id'])
        self.assertEqual(self.store.get_decision(old['id'])['state'], 'open')
        self.assertIn(old_diff, self.store.get_decision(old['id'])['context'])
        self.assertNotEqual(review_proposals.get(self.store, good['id'])['decision_id'], good_old['id'])
        candidate_approval.startup(self.backend)
        self.assertNotEqual(review_proposals.get(self.store, bad['id'])['decision_id'], old['id'])

    def test_expired_answered_decision_does_not_lose_completed_batch(self):
        from core.backend.decisions import expire_decision
        candidate, proposal = self.bundled('expired')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='answer-expired')[0], 201)
        receipt, = CandidateApprovals(self.store).list()
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'approved')
        expire_decision(self.backend, proposal['decision_id'])
        self.backend.memory_writer.write(receipt['batch_id'])
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'done')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        self.assertEqual((self.action(proposal['decision_id'])['status'], self.action(proposal['decision_id'])['executed']),
                         ('succeeded', True))
        self.restart()
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        self.assertEqual(self.action(proposal['decision_id'])['status'], 'succeeded')
        self.assertTrue((self.root / 'workspace' / proposal['path']).is_file())

    def test_expired_finished_batch_completes_accounting_on_restart(self):
        from core.backend.decisions import expire_decision
        candidate, proposal = self.bundled('expired-crash')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='answer-expired-crash')[0], 201)
        receipt, = CandidateApprovals(self.store).list()
        expire_decision(self.backend, proposal['decision_id'])
        with patch.object(CandidateApprovals, 'complete', return_value=None):
            self.backend.memory_writer.write(receipt['batch_id'])
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'done')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
        self.restart()
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        action = self.action(proposal['decision_id'])
        self.assertEqual((action['status'], action['executed']), ('succeeded', True))
        self.assertTrue((self.root / 'workspace' / proposal['path']).is_file())

    def test_approved_batch_recovers_after_restart_before_writing(self):
        candidate, proposal = self.bundled('restart-approved')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='answer-restart-approved')[0], 201)
        receipt, = CandidateApprovals(self.store).list()
        batch_id = receipt['batch_id']
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'approved')
        self.restart()
        self.settled()
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'done')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        action = self.action(proposal['decision_id'])
        self.assertEqual((action['status'], action['executed']), ('succeeded', True))
        self.assertEqual((self.root / 'workspace' / proposal['path']).read_text(), 'Synthetic approved restart-approved\n')

    def test_started_candidate_without_file_recovers_once_after_restart(self):
        from core.memory import batch
        candidate, proposal = self.bundled('started-no-file')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='answer-started-no-file')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        journal = MemoryBatches(self.store)
        journal.start(receipt['batch_id'])
        item, = journal.items(receipt['batch_id'])
        path = self.root / 'workspace' / proposal['path']
        self.assertEqual((item['state'], item['intent_ino'], path.exists()), ('pending', None, False))
        with patch.object(batch, 'write_one', wraps=batch.write_one) as writes:
            self.restart()
            self.settled()
            self.assertEqual(journal.get(receipt['batch_id'])['state'], 'done')
            self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
            self.assertEqual((self.action(proposal['decision_id'])['status'],
                              self.action(proposal['decision_id'])['executed']), ('succeeded', True))
            self.assertEqual(path.read_text(), 'Synthetic approved started-no-file\n')
            inode = path.stat().st_ino
            self.restart()
            self.settled()
            self.assertEqual((writes.call_count, path.stat().st_ino), (1, inode))

    def test_journaled_candidate_finishes_without_rewriting_after_restart(self):
        from core.memory import batch
        for target in ('memory', 'lesson', 'runbook', 'rule'):
            with self.subTest(target=target):
                candidate, proposal = self.bundled('written-' + target, target=target)
                self.backend.memory_writer.drain = lambda: None
                self.assertEqual(self.answer(proposal, key='answer-written-' + target)[0], 201)
                receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
                journal = MemoryBatches(self.store)
                journal.start(receipt['batch_id'])
                items = journal.items(receipt['batch_id'])
                folder = batch.area(self.root / 'workspace', create=True, path=items[0]['path'])
                batch.write_all(folder, receipt['batch_id'], items, journal, self.backend.memory_writer._content)
                path = self.root / 'workspace' / proposal['path']
                inode = path.stat().st_ino
                self.assertEqual((journal.get(receipt['batch_id'])['state'], journal.items(receipt['batch_id'])[0]['state']),
                                 ('writing', 'written'))
                with patch.object(batch, 'write_one', side_effect=AssertionError('must not rewrite')) as writes:
                    self.restart()
                    self.settled()
                    self.assertEqual(journal.get(receipt['batch_id'])['state'], 'done')
                    self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
                    self.assertEqual((self.action(proposal['decision_id'])['status'],
                                      self.action(proposal['decision_id'])['executed']), ('succeeded', True))
                    self.assertEqual((path.stat().st_ino, path.read_text()),
                                     (inode, 'Synthetic approved written-' + target + '\n'))
                    index = journal.index_row(proposal['path'])
                    if target == 'memory':
                        self.assertEqual((index['batch_id'], index['sha256']),
                                         (receipt['batch_id'], items[0]['sha256']))
                    else:
                        self.assertIsNone(index)
                    self.restart()
                    self.settled()
                    self.assertEqual((writes.call_count, path.stat().st_ino), (0, inode))

    def test_interrupted_candidate_with_unproven_ownership_stays_unknown(self):
        from core.memory import batch
        for kind in ('target', 'temporary', 'unjournaled', 'replaced', 'index'):
            with self.subTest(kind=kind):
                candidate, proposal = self.bundled('uncertain-' + kind)
                self.backend.memory_writer.drain = lambda: None
                self.assertEqual(self.answer(proposal, key='answer-uncertain-' + kind)[0], 201)
                receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
                journal = MemoryBatches(self.store)
                journal.start(receipt['batch_id'])
                items = journal.items(receipt['batch_id'])
                folder = batch.area(self.root / 'workspace', create=True, path=items[0]['path'])
                path = self.root / 'workspace' / proposal['path']
                temporary = folder / f"{batch.TEMP_PREFIX}{receipt['batch_id']}-1"
                if kind == 'target':
                    path.write_text('other synthetic content\n')
                elif kind == 'temporary':
                    temporary.write_text('unowned synthetic temporary\n')
                elif kind == 'unjournaled':
                    def interrupt(_):
                        raise batch.Interrupted()
                    with self.assertRaises(batch.Interrupted):
                        batch.write_all(folder, receipt['batch_id'], items, journal,
                                        self.backend.memory_writer._content, interrupt)
                else:
                    batch.write_all(folder, receipt['batch_id'], items, journal, self.backend.memory_writer._content)
                    if kind == 'replaced':
                        replacement = folder / 'synthetic-replacement'
                        replacement.write_bytes(path.read_bytes())
                        self.assertNotEqual(replacement.stat().st_ino, path.stat().st_ino)
                        replacement.replace(path)
                existing = path if path.exists() else temporary
                old_bytes, old_inode = existing.read_bytes(), existing.stat().st_ino
                original_index = MemoryBatches.index_row
                def inspect_index(store, item_path):
                    row = original_index(store, item_path)
                    return {**row, 'batch_id': '0' * 32} if kind == 'index' and row else row
                with patch.object(MemoryBatches, 'index_row', new=inspect_index), \
                        patch.object(batch, 'write_one', side_effect=AssertionError('must not rewrite')) as writes:
                    self.restart()
                    self.settled()
                    self.assertEqual(journal.get(receipt['batch_id'])['state'], 'unknown')
                    self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
                    self.assertEqual(self.action(proposal['decision_id'])['status'], 'unknown')
                    self.assertEqual((existing.read_bytes(), existing.stat().st_ino), (old_bytes, old_inode))
                    self.assertEqual(writes.call_count, 0)

    def legacy_action_state(self, invocation_id, status):
        """Install an action row left by the previous P19 version, preserving its batch and proof."""
        import sqlite3
        db = self.store._conn
        option = sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER
        with self.store._write():
            previous = db.getconfig(option)
            try:
                db.setconfig(option, False)
                db.execute('UPDATE action_invocations SET status=?,executed=0 WHERE id=?', (status, invocation_id))
            finally:
                db.setconfig(option, previous)

    def test_legacy_queued_approval_survives_expiry_and_restart(self):
        from core.backend.decisions import expire_decision
        candidate, proposal = self.bundled('legacy-expired-batch')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='answer-legacy-expired-batch')[0], 201)
        receipt, = CandidateApprovals(self.store).list()
        self.legacy_action_state(receipt['invocation_id'], 'queued')
        expire_decision(self.backend, proposal['decision_id'])
        self.restart()
        self.settled()
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'done')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        action = self.action(proposal['decision_id'])
        self.assertEqual((action['status'], action['executed']), ('succeeded', True))

    def test_legacy_unknown_action_follows_proven_done_batch(self):
        candidate, proposal = self.bundled('legacy-unknown-batch')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='answer-legacy-unknown-batch')[0], 201)
        receipt, = CandidateApprovals(self.store).list()
        self.legacy_action_state(receipt['invocation_id'], 'unknown')
        self.restart()
        self.settled()
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'done')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        action = self.action(proposal['decision_id'])
        self.assertEqual((action['status'], action['executed']), ('succeeded', True))

    def test_legacy_reconciliation_rejects_an_action_without_an_approved_batch(self):
        import sqlite3
        action = self.store.create_action_invocation(uuid.uuid4().hex, LOCAL, {'kind': 'core'},
            'unrelated_fixture', {}, effect='local', outcome='allow', status='queued', shadow=False)
        self.store.finish_local_action(action['id'], 'unknown')
        with self.assertRaises(StoreError) as rejected:
            CandidateApprovals(self.store).finish(action['id'], 'succeeded')
        self.assertEqual(rejected.exception.code, 'HUMAN_PROOF_REQUIRED')
        self.assertEqual(self.store.get_action_invocation(action['id'])['status'], 'unknown')
        self.assertTrue(self.store._conn.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER))

    def test_immediate_lesson_rollback_keeps_the_completed_execution(self):
        import threading
        candidate, proposal = self.bundled('immediate-rollback', target='lesson')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='approve-immediate-rollback')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        journal = MemoryBatches(self.store)
        reached_gap, proceed = threading.Event(), threading.Event()
        original = CandidateApprovals.complete

        def pause_if_visible_gap(approvals, batch_id):
            if (batch_id == receipt['batch_id'] and journal.get(batch_id)['state'] == 'done'
                    and not self.store._conn.in_transaction):
                reached_gap.set()
                if not proceed.wait(10):
                    raise AssertionError('rollback did not finish')
            return original(approvals, batch_id)

        body = {'target': {'kind': 'core'}, 'action': 'memory_rollback',
                'arguments': {'batch_id': receipt['batch_id']}}
        with patch.object(CandidateApprovals, 'complete', new=pause_if_visible_gap):
            worker = threading.Thread(target=self.backend.memory_writer.write, args=(receipt['batch_id'],))
            worker.start()
            try:
                deadline = time.monotonic() + 10
                while worker.is_alive() and not reached_gap.wait(.01):
                    self.assertLess(time.monotonic(), deadline)
                status, action = self.call('/v1/actions', body, 'immediate-rollback')
                self.assertEqual((status, action.get('status')), (201, 'succeeded'))
            finally:
                proceed.set()
                worker.join(10)
            self.assertFalse(worker.is_alive())
        path = self.root / 'workspace' / proposal['path']
        self.assertFalse(path.exists())
        self.assertEqual(journal.get(receipt['batch_id'])['state'], 'rolled_back')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        self.assertEqual((self.action(proposal['decision_id'])['status'], self.action(proposal['decision_id'])['executed']),
                         ('succeeded', True))
        self.restart()
        self.assertEqual(journal.get(receipt['batch_id'])['state'], 'rolled_back')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        self.assertEqual((self.action(proposal['decision_id'])['status'], self.action(proposal['decision_id'])['executed']),
                         ('succeeded', True))

    def test_stale_action_state_cannot_stage_a_candidate(self):
        candidate, proposal = self.bundled('stale-stage')
        self.backend.memory_writer.drain = lambda: None
        original = CandidateApprovals.stage

        def change_action_after_gate(approvals, batch_id, **arguments):
            # The gate's snapshot still says queued; the ledger has since changed.
            self.legacy_action_state(arguments['invocation']['id'], 'unknown')
            return original(approvals, batch_id, **arguments)

        with patch.object(CandidateApprovals, 'stage', new=change_action_after_gate):
            status, _, _ = self.answer(proposal, key='answer-stale-stage')
        self.assertEqual(status, 409)
        self.assertEqual(CandidateApprovals(self.store).list(decision_id=proposal['decision_id']), [])
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
        self.assertFalse((self.root / 'workspace' / proposal['path']).exists())

    def test_interrupted_completion_does_not_commit_done_or_candidate(self):
        candidate, proposal = self.bundled('completion-failure', target='lesson')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='approve-completion-failure')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        original = CandidateApprovals._finish

        def fail_success(approvals, invocation_id, status):
            if status == 'succeeded':
                raise StoreError('CONFLICT', 'synthetic completion fault')
            return original(approvals, invocation_id, status)

        with patch.object(CandidateApprovals, '_finish', new=fail_success):
            self.backend.memory_writer.write(receipt['batch_id'])
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'writing')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
        self.assertEqual(self.action(proposal['decision_id'])['status'], 'queued')
        self.restart()
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'done')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        self.assertEqual(self.action(proposal['decision_id'])['status'], 'succeeded')

    def test_legacy_done_lesson_is_accounted_before_rollback(self):
        candidate, proposal = self.bundled('old-done-rollback', target='lesson')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal, key='approve-old-done-rollback')[0], 201)
        receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
        with patch.object(CandidateApprovals, 'complete', return_value=None):
            self.backend.memory_writer.write(receipt['batch_id'])
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'done')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
        self.assertEqual(self.action(proposal['decision_id'])['status'], 'queued')
        body = {'target': {'kind': 'core'}, 'action': 'memory_rollback',
                'arguments': {'batch_id': receipt['batch_id']}}
        status, rollback = self.call('/v1/actions', body, 'old-done-rollback')
        self.assertEqual((status, rollback.get('status')), (201, 'succeeded'))
        self.restart()
        self.assertFalse((self.root / 'workspace' / proposal['path']).exists())
        self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'rolled_back')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        self.assertEqual((self.action(proposal['decision_id'])['status'], self.action(proposal['decision_id'])['executed']),
                         ('succeeded', True))

    def test_rollback_uses_each_approved_candidate_directory(self):
        for target, folder in (('lesson', 'lessons'), ('runbook', 'runbooks'), ('rule', 'lessons'), ('memory', 'memory')):
            with self.subTest(target=target):
                candidate, proposal = self.bundled('rollback-' + target, target=target)
                self.assertEqual(self.answer(proposal, key='approve-rollback-' + target)[0], 201)
                self.settled()
                path = self.root / 'workspace' / proposal['path']
                self.assertEqual(path.parent.name, folder)
                self.assertTrue(path.is_file())
                receipt, = CandidateApprovals(self.store).list(decision_id=proposal['decision_id'])
                body = {'target': {'kind': 'core'}, 'action': 'memory_rollback',
                        'arguments': {'batch_id': receipt['batch_id']}}
                status, action = self.call('/v1/actions', body, 'rollback-' + target)
                self.assertEqual((status, action.get('status')), (201, 'succeeded'))
                self.assertFalse(path.exists())
                self.assertEqual(MemoryBatches(self.store).get(receipt['batch_id'])['state'], 'rolled_back')
                self.assertFalse(any(row['path'] == proposal['path'] for row in MemoryBatches(self.store).index_entries()))

    def test_only_actual_bound_diff_gets_render_marker_on_every_formal_view(self):
        marker = candidate_approval._BOUND_DIFF
        _, proposal = self.bundled('render-attestation')
        bound = self.store.get_decision(proposal['decision_id'])
        forged_action = {**bound['action'], 'arguments': {**bound['action']['arguments'], marker: True}}
        status, forged = self.call('/v1/decisions', {
            'context': bound['context'], 'options': ['批准', '拒绝'], 'recommend': '拒绝',
            'action': forged_action, 'action_approve_option': '批准',
        }, 'forged-render-attestation')
        self.assertEqual(status, 201)
        self.assertNotIn(marker, forged['action']['arguments'])
        self.assertTrue(self.shown(bound['id'])['action']['arguments'][marker])
        self.assertNotIn(marker, self.shown(forged['id'])['action']['arguments'])
        snapshot = self.backend.events.snapshot()['objects']['decisions']
        events = self.backend.events.page(limit=100)['items']
        event_decisions = [event['data'] for event in events if event['type'] == 'decision.created']
        for decisions in (snapshot, event_decisions):
            actual = single([item for item in decisions if item['id'] == bound['id']])
            fake = single([item for item in decisions if item['id'] == forged['id']])
            self.assertTrue(actual['action']['arguments'][marker])
            self.assertNotIn(marker, fake['action']['arguments'])
        # Redaction changed the displayed diff, so it is not the bound bytes.
        with patch.object(self.backend, 'redaction_values', return_value=('Synthetic approved',)):
            self.assertNotIn(marker, self.shown(bound['id'])['action']['arguments'])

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
