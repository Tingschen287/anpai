"""The owner's own acceptance verdict: signed window only, handed-back tasks only, recorded as a person."""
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

    def handed_back(self, change=True):
        """A task whose executor finished a run and handed back; nothing is running."""
        owner, worker = self.bot('owner'), self.bot('worker')
        worker_session, _ = self.session(worker)
        task = self.patch_task(self.task(owner, change=change), {'state': 'running'})
        self.settle(self.make_run(task, worker_session))
        return task

    def proof(self, task, verdict='accept', reason='', **overrides):
        fields = {'task_id': task['id'], 'revision': task['revision'], 'verdict': verdict, 'reason': reason}
        return self.proofs.issue_owner_review(b'fixture', uuid.uuid4().hex, **{**fields, **overrides})['proof']

    def submit(self, task, verdict='accept', reason='', *, key=None, proof=None, headers=None):
        body = {'revision': task['revision'], 'verdict': verdict, 'reason': reason,
                'proof': self.proof(task, verdict, reason) if proof is None else proof}
        return self.call('post_task_owner_review', body, key=key, headers=headers, id=task['id'])

    def records(self, task):
        return self.call('get_task_owner_reviews', id=task['id'])[1]['items']

    def awaiting(self, task):
        return self.call('get_task_owner_reviews', id=task['id'])[1]['awaiting']

    def test_window_identity_is_required(self):
        task = self.handed_back()
        body = {'revision': task['revision'], 'verdict': 'accept', 'reason': ''}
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

    def test_only_a_handed_back_open_task_can_be_concluded(self):
        owner, worker = self.bot('owner'), self.bot('worker')
        worker_session, _ = self.session(worker)
        # Nothing has been handed back yet.
        fresh = self.patch_task(self.task(owner), {'state': 'running'})
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    {'revision': fresh['revision'], 'verdict': 'accept', 'reason': '',
                                     'proof': 'a' * 64}, id=fresh['id']), 409)
        # The executor is still running.
        running = self.patch_task(self.task(owner), {'state': 'running'})
        active = self.make_run(running, worker_session)
        self.assertEqual(self.error('REVIEW_REQUIRED', 'post_task_owner_review',
                                    {'revision': running['revision'], 'verdict': 'accept', 'reason': '',
                                     'proof': 'a' * 64}, id=running['id']), 422)
        self.settle(active, 'failed')  # frees the working directory for the next case
        # A concluded task and a stale revision are refused.
        done = self.handed_back(change=False)
        self.patch_task(done, {'state': 'dropped'})
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    {'revision': done['revision'], 'verdict': 'accept', 'reason': '',
                                     'proof': 'a' * 64}, id=done['id']), 409)
        task = self.handed_back()
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    {'revision': task['revision'] + 1, 'verdict': 'accept', 'reason': '',
                                     'proof': 'a' * 64}, id=task['id']), 409)
        self.assertEqual(self.records(task), [])

    def test_an_unknown_run_is_not_a_hand_back(self):
        # Its own ledger: an unknown run keeps the working directory occupied for every later run.
        owner, worker = self.bot('owner'), self.bot('worker')
        worker_session, _ = self.session(worker)
        task = self.patch_task(self.task(owner), {'state': 'running'})
        self.settle(self.make_run(task, worker_session), 'unknown')
        self.assertEqual(self.error('REVIEW_REQUIRED', 'post_task_owner_review',
                                    {'revision': task['revision'], 'verdict': 'accept', 'reason': '',
                                     'proof': 'a' * 64}, id=task['id']), 422)
        self.assertEqual(self.records(task), [])

    def test_rework_needs_a_reason_and_unknown_fields_are_refused(self):
        task = self.handed_back()
        for body in ({'revision': task['revision'], 'verdict': 'rework', 'reason': '   ', 'proof': 'a' * 64},
                     {'revision': task['revision'], 'verdict': 'rework', 'proof': 'a' * 64},
                     {'revision': task['revision'], 'verdict': 'fail', 'reason': '不行', 'proof': 'a' * 64},
                     {'revision': task['revision'], 'verdict': 'accept', 'reason': '', 'proof': 'a' * 64,
                      'reviewer': 'owner'}):
            self.assertEqual(self.error('INVALID_REQUEST', 'post_task_owner_review', body, id=task['id']), 400)
        self.assertEqual(self.records(task), [])
        status, receipt = self.submit(task, 'rework', '交回缺一份核对记录')
        self.assertEqual((status, receipt['verdict'], receipt['reason']), (201, 'rework', '交回缺一份核对记录'))

    def test_verdict_is_recorded_as_the_owner_and_replay_is_idempotent(self):
        task = self.handed_back()
        body = {'revision': task['revision'], 'verdict': 'accept', 'reason': '', 'proof': self.proof(task)}
        status, receipt = self.call('post_task_owner_review', body, key='owner-accept', id=task['id'])
        self.assertEqual(status, 201)
        self.assertEqual((receipt['reviewer'], receipt['task_id'], receipt['revision']), ('owner', task['id'], task['revision']))
        self.assertEqual(receipt['decided_by'], LOCAL)
        self.assertGreater(receipt['run_watermark'], 0)
        # The same key and body replays the original receipt; nothing is recorded twice.
        self.assertEqual(self.call('post_task_owner_review', body, key='owner-accept', id=task['id']),
                         (201, receipt))
        # A second conclusion for the same hand-back is refused, whatever the key.
        self.assertEqual(self.error('CONFLICT', 'post_task_owner_review',
                                    {'revision': task['revision'], 'verdict': 'rework', 'reason': '重来',
                                     'proof': self.proof(task, 'rework', '重来')}, id=task['id'], key='second'), 409)
        self.assertEqual(self.records(task), [receipt])
        self.assertFalse(self.awaiting(task))
        # The task itself is untouched: closing it still goes through the ledger's own rules.
        self.assertEqual(self.store.get_task(task['id'])['state'], 'running')

    def test_reviewer_bot_path_is_unchanged_and_stays_separate(self):
        owner, worker, reviewer = self.bot('owner'), self.bot('worker'), self.bot('reviewer', kind='reviewer')
        worker_session, _ = self.session(worker)
        _, reviewer_headers = self.session(reviewer)
        task = self.patch_task(self.task(owner), {'state': 'running'})
        self.settle(self.make_run(task, worker_session))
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
