"""Owner Run verdicts preserve independent stop, proof and task gates."""
from concurrent.futures import ThreadPoolExecutor
import json
import socket
import uuid
from pathlib import Path

from core.api import APIError
from core.backend import scorecard
from core.backend.events import rows
from core.backend.sessions import save_text
from core.identity import ProofAuthority
from core.identity.bridge import HumanProofBridge

from test_tasks import TaskFixture


class RunResolutionTests(TaskFixture):
    def setUp(self):
        super().setUp()
        self.time = 100
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.authority = self.backend.proofs = ProofAuthority(
            self.store, 'local', b'a' * 32, clock=lambda: self.time)
        owner = self.bot('owner', kind='supervisor')
        worker = self.bot('worker')
        self.session_row, self.worker_headers = self.session(worker)
        self.task_row = self.task(owner)
        self.run_id = 'old-run'
        self.store.create_run(self.run_id, self.run_input(self.task_row, self.session_row),
                              status='running', workspace=self.directory.parent / 'workspace')
        self.store.create_turn(self.run_id, self.session_row['id'])
        self.store.transition_turn(self.run_id, 'unknown')
        self.store.transition_session(self.session_row['id'], 'unknown')
        self.store.transition_run(self.run_id, 'unknown')

    def view(self):
        return self.call('get_run_resolution', id=self.run_id)[1]

    def payload(self, view, choice='failed', note='synthetic reason'):
        body = {'view_id': view['view_id'], 'choice': choice, 'note': note}
        issued = self.authority.issue_run_resolution(b'verified-peer', uuid.uuid4().hex, self.run_id, **body)
        return {**body, 'confirm': True, 'proof': issued['proof']}

    def decide(self, request, key=None):
        return self.call('post_run_resolution', request, id=self.run_id, key=key)[1]

    def stop_evidence(self, **payload):
        ref = save_text(self.backend, json.dumps(payload), 'connector')
        self.store.add_turn_stop_evidence(self.run_id, 'execution_stopped', ref)
        return self.directory / Path(ref['path'])

    def test_owner_and_proof_binding_expiry_and_idempotency(self):
        self.error('HUMAN_PROOF_REQUIRED', 'get_run_resolution', id=self.run_id, headers=self.worker_headers)
        self.error('HUMAN_PROOF_REQUIRED', 'get_run_resolution', id=self.run_id, headers={'Origin': 'null'})
        view = self.view()
        payload = self.payload(view, 'keep_unknown')
        for change in ({'choice': 'failed'}, {'note': 'other reason'}, {'proof': '0' * 64}):
            self.error('HUMAN_PROOF_REQUIRED', 'post_run_resolution', payload | change, id=self.run_id)
        self.time += 60
        self.error('HUMAN_PROOF_REQUIRED', 'post_run_resolution', payload, id=self.run_id)
        payload = self.payload(view, 'keep_unknown')
        self.assertEqual(self.decide(payload, 'kept')['applied_status'], 'unknown')
        self.assertEqual(self.decide(payload, 'kept')['choice'], 'keep_unknown')
        self.error('IDEMPOTENCY_CONFLICT', 'post_run_resolution', payload | {'note': 'different'},
                   id=self.run_id, key='kept')
        self.error('CONFLICT', 'post_run_resolution', payload, id=self.run_id)
        self.assertNotEqual(self.view()['view_id'], view['view_id'])

    def test_bridge_signs_run_purpose_and_audit_filters_notes(self):
        bridge = HumanProofBridge(self.directory / 'run', self.authority, lambda _: b'verified-peer').start()
        self.addCleanup(bridge.close)
        self.store.create_decision('question', 'synthetic', ['yes', 'no'], 'yes')
        view = self.view()
        body = {'view_id': view['view_id'], 'choice': 'keep_unknown', 'note': 'password=synthetic'}
        request = {'type': 'issue_run_resolution', 'request_id': uuid.uuid4().hex, 'run_id': self.run_id, **body}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(4)
            connection.connect(str(bridge.path))
            connection.sendall(json.dumps(request).encode() + b'\n')
            with connection.makefile('rb') as reply:
                proof = json.loads(reply.readline())['proof']
        decision = self.authority.issue(b'verified-peer', uuid.uuid4().hex, 'question', 'yes')['proof']
        self.error('HUMAN_PROOF_REQUIRED', 'post_run_resolution',
                   {**body, 'confirm': True, 'proof': decision}, id=self.run_id)
        self.assertEqual(self.decide({**body, 'confirm': True, 'proof': proof})['applied_status'], 'unknown')
        self.assertEqual(self.view()['resolution']['note'], 'password=[REDACTED]')

    def test_same_snapshot_concurrent_verdicts_and_independent_review(self):
        self.stop_evidence(started=False, code='NOT_STARTED')
        view = self.view()
        self.assertEqual(view['stop_status'], 'verified')
        requests = [self.payload(view), self.payload(view, 'keep_unknown')]

        def submit(body):
            try:
                return self.decide(body, body['choice'])['applied_status']
            except APIError as error:
                return error.status

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(submit, requests))
        self.assertIn(409, results)
        self.assertEqual(len(rows(self.store, 'SELECT id FROM run_resolutions')), 1)
        if self.view()['run']['status'] == 'unknown':
            self.assertEqual(self.decide(self.payload(self.view()))['applied_status'], 'failed')
        self.assertEqual(self.view()['turn']['state'], 'unknown')
        self.assertEqual(rows(self.store, 'SELECT * FROM turn_unknown_resolutions'), [])
        self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'}, id=self.task_row['id'],
                   headers={'If-Match': f'"{self.task_row["revision"]}"'})

    def test_root_exit_is_weak_and_missing_evidence_invalidates_view(self):
        self.stop_evidence(source='process_exited', pid=123, pgid=123, started_at='synthetic')
        view = self.view()
        self.assertEqual(view['stop_status'], 'insufficient')
        self.assertEqual(self.decide(self.payload(view))['applied_status'], 'unknown')
        self.assertEqual(self.view()['resolution']['stop_status'], 'insufficient')

    def test_preexisting_touched_file_is_not_completion_evidence(self):
        workdir = self.directory.parent / 'workspace' / 'test'
        before = workdir / 'preexisting.txt'
        before.write_text('same bytes')
        initial = scorecard.snapshot(self.backend, self.session_row)
        before.touch()
        changed = workdir / 'new.txt'
        changed.write_text('run output')
        self.backend.run_resolution.observe(self.run_id, 'artifacts', scorecard.capture(self.backend, initial))
        view = self.view()
        self.assertEqual([row['path'] for row in view['artifacts']], ['test/new.txt'])
        changed.unlink()
        self.assertEqual(self.view()['artifacts'], [])

    def test_evidence_must_still_be_readable_on_submit(self):
        path = self.stop_evidence(started=False, code='NOT_STARTED')
        view = self.view()
        request = self.payload(view)
        path.unlink()
        self.error('CONFLICT', 'post_run_resolution', request, id=self.run_id)
        self.assertEqual(self.view()['run']['status'], 'unknown')
        self.assertEqual(rows(self.store, 'SELECT id FROM run_resolutions'), [])
