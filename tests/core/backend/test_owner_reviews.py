"""The owner's own acceptance verdict: signed window only, a real hand-back only, one verdict per hand-back."""
import uuid

from core.api import APIError
from core.backend import Backend, ledger
from core.backend.registry import LOCAL
from core.identity import ProofAuthority, ProofError

from test_tasks import FakeConnector, TaskFixture, close_dispatch_fixture


class OwnerReviewTests(TaskFixture):
    def open_backend(self):
        self.store = ledger(self.directory)
        self.addCleanup(self.store.close)
        self.store.register_principal(LOCAL, 'human', 'mac_signed')
        self.store.register_owner(LOCAL)
        self.proofs = ProofAuthority(self.store, LOCAL, b'k' * 32)
        self.backend = Backend(self.store, self.directory, {'fake': FakeConnector()}, proofs=self.proofs)
        close_dispatch_fixture(self, self.backend)

    def handoff(self, task, run):
        """The executor's real hand-back for this run's turn, linked the way the product links it."""
        self.store.append_message(run['session_id'], {
            'mid': 'handoff-' + run['id'], 'thread': task['id'], 'from': run['executor'], 'to': task['owner_bot'],
            'kind': 'handoff', 'trust': 'owner', 'hop': 0, 'body_ref': self.content('交回')}, turn_id=run['id'])

    def run_once(self, task, *, hand_back=True, status='done'):
        worker_session, _ = self.session(self.bot('worker'))
        run = self.make_run(task, worker_session)
        if hand_back:
            self.handoff(task, run)
        self.settle(run, status)
        return run

    def handed_back(self, change=True):
        """A task whose newest run really handed back; nothing is running."""
        owner = self.bot('owner')
        task = self.patch_task(self.task(owner, change=change), {'state': 'running'})
        self.run_once(task)
        return task

    def page(self, task):
        return self.call('get_task_owner_reviews', id=task['id'])[1]

    def records(self, task):
        return self.page(task)['items']

    def awaiting(self, task):
        return self.page(task)['awaiting']

    def proof(self, task, verdict='accept', reason='', watermark=None, **overrides):
        fields = {'task_id': task['id'], 'revision': task['revision'], 'verdict': verdict, 'reason': reason,
                  'run_watermark': self.page(task)['run_watermark'] if watermark is None else watermark}
        return self.proofs.issue_owner_review(b'fixture', uuid.uuid4().hex, **{**fields, **overrides})['proof']

    def body(self, task, verdict='accept', reason='', *, proof=None, watermark=None):
        mark = self.page(task)['run_watermark'] if watermark is None else watermark
        return {'revision': task['revision'], 'verdict': verdict, 'reason': reason, 'run_watermark': mark,
                'proof': self.proof(task, verdict, reason, mark) if proof is None else proof}

    def submit(self, task, verdict='accept', reason='', *, key=None, headers=None):
        return self.call('post_task_owner_review', self.body(task, verdict, reason), key=key,
                         headers=headers, id=task['id'])

    def test_window_identity_is_required(self):
        task = self.handed_back()
        mark = self.page(task)['run_watermark']
        body = {'revision': task['revision'], 'verdict': 'accept', 'reason': '', 'run_watermark': mark}
        # The window bearer alone is not a signed owner.
        self.assertEqual(self.error('HUMAN_PROOF_REQUIRED', 'post_task_owner_review',
                                    {**body, 'proof': 'a' * 64}, id=task['id']), 403)
        # A bot session credential never inherits the window's right.
        _, headers = self.session(self.bot('reviewer', kind='reviewer'))
        self.assertEqual(self.error('HUMAN_PROOF_REQUIRED', 'post_task_owner_review', {**body, 'proof': 'a' * 64},
                                    id=task['id'], headers=headers), 403)
        # A proof signed for another task, verdict or reason does not carry over.
        other = self.handed_back()
        for proof in (self.proof(other), self.proof(task, 'rework', '换个做法')):
            self.assertEqual(self.error('HUMAN_PROOF_REQUIRED', 'post_task_owner_review',
                                        {**body, 'proof': proof}, id=task['id']), 403)
        # A stale revision is never signed in the first place.
        with self.assertRaises(ProofError) as refused:
            self.proof(task, 'accept', '', revision=task['revision'] + 1)
        self.assertEqual(refused.exception.code, 'CONFLICT')
        self.assertEqual(self.records(task), [])
        self.assertTrue(self.awaiting(task))
        self.assertEqual(self.submit(task)[0], 201)

    def test_a_stopped_run_without_a_hand_back_is_not_awaiting(self):
        owner = self.bot('owner')
        # The only run failed to start: nothing was handed back.
        task = self.patch_task(self.task(owner), {'state': 'running'})
        self.run_once(task, hand_back=False, status='failed')
        self.assertFalse(self.awaiting(task))
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    self.body(task, proof='a' * 64), id=task['id']), 409)
        self.assertEqual(self.records(task), [])
        # A newer run that has not handed back supersedes an older hand-back.
        earlier = self.handed_back()
        self.assertTrue(self.awaiting(earlier))
        self.run_once(earlier, hand_back=False, status='failed')
        self.assertFalse(self.awaiting(earlier))
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    self.body(earlier, proof='a' * 64), id=earlier['id']), 409)
        self.assertEqual(self.records(earlier), [])

    def test_a_verdict_binds_to_the_hand_back_the_window_confirmed(self):
        task = self.handed_back()
        first = self.page(task)['run_watermark']
        stale = self.proof(task, 'accept', '', first)
        # The executor runs again and hands back a second time at the same revision.
        self.run_once(task)
        second = self.page(task)['run_watermark']
        self.assertGreater(second, first)
        # The proof signed for the first hand-back cannot conclude the second one.
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    self.body(task, proof=stale, watermark=first), id=task['id']), 409)
        self.assertEqual(self.error('HUMAN_PROOF_REQUIRED', 'post_task_owner_review',
                                    self.body(task, proof=stale, watermark=second), id=task['id']), 403)
        # And the bridge refuses to sign a proof for a hand-back that is no longer current.
        with self.assertRaises(ProofError) as refused:
            self.proof(task, 'accept', '', first)
        self.assertEqual(refused.exception.code, 'CONFLICT')
        self.assertEqual(self.records(task), [])
        self.assertTrue(self.awaiting(task))
        receipt = self.submit(task)[1]
        self.assertEqual(receipt['run_watermark'], second)

    def test_only_a_handed_back_open_task_can_be_concluded(self):
        owner = self.bot('owner')
        # Nothing has been handed back yet.
        fresh = self.patch_task(self.task(owner), {'state': 'running'})
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    self.body(fresh, proof='a' * 64), id=fresh['id']), 409)
        # The executor is still running.
        running = self.patch_task(self.task(owner), {'state': 'running'})
        worker_session, _ = self.session(self.bot('worker'))
        active = self.make_run(running, worker_session)
        self.assertEqual(self.error('REVIEW_REQUIRED', 'post_task_owner_review',
                                    self.body(running, proof='a' * 64), id=running['id']), 422)
        self.settle(active, 'failed')  # frees the working directory for the next case
        # A concluded task and a stale revision are refused.
        done = self.handed_back(change=False)
        self.patch_task(done, {'state': 'dropped'})
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    self.body(done, proof='a' * 64), id=done['id']), 409)
        task = self.handed_back()
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    self.body(task, proof='a' * 64) | {'revision': task['revision'] + 1},
                                    id=task['id']), 409)
        self.assertEqual(self.records(task), [])

    def test_an_unknown_run_is_not_a_hand_back(self):
        # Its own ledger: an unknown run keeps the working directory occupied for every later run.
        owner = self.bot('owner')
        task = self.patch_task(self.task(owner), {'state': 'running'})
        self.run_once(task, hand_back=False, status='unknown')
        self.assertEqual(self.error('REVIEW_REQUIRED', 'post_task_owner_review',
                                    self.body(task, proof='a' * 64), id=task['id']), 422)
        self.assertFalse(self.awaiting(task))
        self.assertEqual(self.records(task), [])

    def test_rework_needs_a_reason_and_unknown_fields_are_refused(self):
        task = self.handed_back()
        mark = self.page(task)['run_watermark']
        base = {'revision': task['revision'], 'run_watermark': mark, 'proof': 'a' * 64}
        for body in ({**base, 'verdict': 'rework', 'reason': '   '},
                     {**base, 'verdict': 'rework'},
                     {**base, 'verdict': 'fail', 'reason': '不行'},
                     {**base, 'verdict': 'accept', 'reason': '', 'reviewer': 'owner'},
                     {**base, 'verdict': 'accept', 'reason': '', 'run_watermark': -1},
                     {'revision': task['revision'], 'verdict': 'accept', 'reason': '', 'proof': 'a' * 64}):
            self.assertEqual(self.error('INVALID_REQUEST', 'post_task_owner_review', body, id=task['id']), 400)
        self.assertEqual(self.records(task), [])
        status, receipt = self.submit(task, 'rework', '交回缺一份核对记录')
        self.assertEqual((status, receipt['verdict'], receipt['reason']), (201, 'rework', '交回缺一份核对记录'))

    def test_verdict_is_recorded_as_the_owner_and_replay_is_idempotent(self):
        task = self.handed_back()
        body = self.body(task)
        status, receipt = self.call('post_task_owner_review', body, key='owner-accept', id=task['id'])
        self.assertEqual(status, 201)
        self.assertEqual((receipt['reviewer'], receipt['task_id'], receipt['revision']),
                         ('owner', task['id'], task['revision']))
        self.assertEqual(receipt['decided_by'], LOCAL)
        self.assertGreater(receipt['run_watermark'], 0)
        # The same key and body replays the original receipt; nothing is recorded twice.
        self.assertEqual(self.call('post_task_owner_review', body, key='owner-accept', id=task['id']),
                         (201, receipt))
        # A second conclusion for the same hand-back is refused, whatever the key.
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    self.body(task, 'rework', '重来'), id=task['id'], key='second'), 409)
        self.assertEqual(self.records(task), [receipt])
        self.assertFalse(self.awaiting(task))
        # The task itself is untouched: closing it still goes through the ledger's own rules.
        self.assertEqual(self.store.get_task(task['id'])['state'], 'running')

    def test_reading_owner_reviews_needs_the_signed_window(self):
        task = self.handed_back()
        self.submit(task, 'rework', '交回缺一份核对记录')
        _, headers = self.session(self.bot('reviewer', kind='reviewer'))
        for refused in ({'Origin': 'http://127.0.0.1:18761'}, headers):
            with self.assertRaises(APIError) as caught:
                self.call('get_task_owner_reviews', id=task['id'], headers=refused)
            self.assertEqual((caught.exception.status, caught.exception.code), (403, 'HUMAN_PROOF_REQUIRED'))
        records = self.records(task)
        self.assertEqual([(r['reviewer'], r['verdict'], r['reason']) for r in records],
                         [('owner', 'rework', '交回缺一份核对记录')])

    def test_reviewer_bot_path_is_unchanged_and_stays_separate(self):
        owner, worker, reviewer = self.bot('owner'), self.bot('worker'), self.bot('reviewer', kind='reviewer')
        worker_session, _ = self.session(worker)
        _, reviewer_headers = self.session(reviewer)
        task = self.patch_task(self.task(owner), {'state': 'running'})
        run = self.make_run(task, worker_session)
        self.handoff(task, run)
        self.settle(run)
        accepted = self.review(task, reviewer_headers)
        self.assertEqual(accepted['reviewer_bot'], reviewer['id'])
        self.assertNotIn('reviewer', accepted)
        # A reviewer bot's record never appears among the owner's, and the window still cannot use the bot path.
        self.assertEqual(self.records(task), [])
        self.assertEqual(self.error('FORBIDDEN', 'post_reviews',
                                    {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass',
                                     'notes_ref': self.content()}), 403)
        self.assertEqual(self.submit(task)[1]['reviewer'], 'owner')


if __name__ == '__main__':
    import unittest
    unittest.main()
