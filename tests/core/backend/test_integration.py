"""I1 wiring over real loopback HTTP: Claude connector (synthetic CLI), ANPAI_SESSION, decisions
answered with bridge proofs, the shadow gate, signed resume and history turn ids."""
import http.client
import errno
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend.decisions import expire_due
from core.backend.dispatching import _usage
from core.backend.events import rows
from core.backend.registry import LOCAL
from core.backend.sessions import Turn
from core.connectors._environment import child_environment
from core.connectors.service import ClaudeCode
from core.identity import ProofAuthority
from core.identity.bridge import HumanProofBridge, load_key

from core.testing.safe_temp import test_directory

ROOT = Path(__file__).resolve().parents[3]
BOT = {'name': 'lead', 'avatar': 'L', 'type': 'lead', 'mode': 'resident', 'studio': 'studio', 'brief': 'b.md',
       'executors': [{'cli': 'claude-code', 'model': 'claude-haiku-4-5', 'effort': 'low'}],
       'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
ASK = {'context': 'pick', 'options': ['yes', 'no'], 'recommend': 'yes'}


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('CI', None)
        tmp = tempfile.TemporaryDirectory(dir=test_directory('/private/tmp' if sys.platform == 'darwin' else None))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'ws/studio').mkdir(parents=True)
        (self.root / 'ws' / BOT['brief']).write_text('Synthetic job brief', encoding='utf-8')
        self.service = LocalService(self.root / 'data', port=0).start()
        self.addCleanup(self.service.close)
        self.store = ledger(self.service.data_dir)
        self.addCleanup(self.store.close)
        self.store.register_principal(LOCAL, 'human', 'mac_signed')  # what core.api's startup does
        self.store.register_owner(LOCAL)
        run = self.service.data_dir / 'run'
        authority = ProofAuthority(self.store, LOCAL, load_key(run))
        cli = self.root / 'claude'
        fixture = ROOT / 'tests/core/connectors/fake_cli.py'
        cli.write_text(f'#!{sys.executable} -B\nimport runpy\nrunpy.run_path({str(fixture)!r}, run_name="__main__")\n')
        cli.chmod(0o700)
        (self.root / 'home').mkdir()
        os.environ['HOME'] = str(self.root / 'home')
        claude = ClaudeCode(self.store, self.root / 'ws', allowed_tools=('Bash(anpai:*)',), turn_timeout=10,
                            cancel_timeout=2, command=(str(cli),))
        # No pinned capability: the lead sessions below are admitted because the fake CLI's
        # own --help lists every switch of the restricted launch (see test_supervisor_launch).
        self.backend = Backend(self.store, self.service.data_dir, {'claude-code': claude}, authority)
        self.addCleanup(self.backend.close)
        self.backend.callback = {'ANPAI_BASE_URL': 'http://%s:%d' % self.service.address,
                                 'ANPAI_TOKEN_FILE': str(run / 'token'),
                                 'ANPAI_PYTHON': sys.executable,
                                 'PATH': os.pathsep.join([str(ROOT / 'bin'), os.environ['PATH']])}
        self.service.backend, self.service.events = self.backend, self.backend.events
        self.backend.start()
        # Test-only peer check; the service uses MacSignedPeer (signed App, same OS user).
        self.bridge = HumanProofBridge(run, authority, lambda connection: b'test-peer').start()
        self.addCleanup(self.bridge.close)
        self.token = self.service.token

    def http(self, method, path, body=None, expected=200, headers=None):
        status, value = self.request(method, path, body, headers)
        self.assertEqual(status, expected, value)
        return value

    def request(self, method, path, body, headers):
        conn = http.client.HTTPConnection(*self.service.address, timeout=10)
        h = {'Authorization': 'Bearer ' + self.token, **({} if method == 'GET' else {'Idempotency-Key': uuid.uuid4().hex})}
        try:
            conn.request(method, path, None if body is None else json.dumps(body).encode(), {**h, **(headers or {})})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def proof(self, **request):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(str(self.bridge.path))
            client.sendall(json.dumps({'request_id': uuid.uuid4().hex, **request}).encode() + b'\n')
            return json.loads(client.makefile('rb').readline())

    def session(self, **bot):
        s = self.http('POST', '/v1/sessions', {'bot_id': self.http('POST', '/v1/bots', BOT | bot, 201)['id'],
                                               'workdir': 'studio'}, 201)
        lease = self.http('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': 'window'}, 201)
        return s, {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}

    def callback(self, session):
        token = self.backend.identities.token(session['id'])
        return {'Authorization': 'Bearer ' + token, 'X-Anpai-Session': token}

    def send(self, s, fence, request):
        ref = self.http('POST', '/v1/content', {'text': json.dumps(request), 'media_type': 'text/plain'}, 201)
        return self.http('POST', f'/v1/sessions/{s["id"]}/messages', {'mid': uuid.uuid4().hex, 'thread': s['id'],
                         'to': s['bot_id'], 'kind': 'question', 'body_ref': ref}, 201, fence)

    def settle(self, s, receipt):
        for _ in range(400):
            state = self.http('GET', f'/v1/sessions/{s["id"]}/turns/{receipt["turn"]["id"]}')['state']
            if state not in ('running', 'cancel_pending'):
                return state
            time.sleep(.025)
        self.fail('turn did not settle')

    def calls(self):
        return [json.loads(line) for line in (self.root / 'ws/studio/fake-calls.jsonl').read_text().splitlines()]

    def wait_background_usage(self, turn_id):
        for _ in range(300):
            if rows(self.store, "SELECT seq FROM turn_events WHERE turn_id=? AND kind='usage'", turn_id):
                return
            time.sleep(.01)
        self.fail('first background usage was not recorded')

    def refuse_deferred_interrupt_with_new_fence(self, s, fence, key):
        class Deferred:
            def defer(self, function, *args):
                self.pending = function, args
                return True

            def hold(self):
                pass

            def reached(self, boundary):
                pass

        probe = self.backend.probe = Deferred()
        try:
            first = self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201,
                              fence | {'Idempotency-Key': key})
        finally:
            self.backend.probe = None
        self.http('POST', f'/v1/sessions/{s["id"]}/lease/release',
                  {'lease_id': fence['X-Anpai-Lease'], 'generation': int(fence['X-Anpai-Fence'])}, 201)
        lease = self.http('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': 'window'}, 201)
        new = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        function, args = probe.pending
        function(*args)  # Real lease validation rejects the old fence before sending a signal.
        return first, new

    def assert_background_events(self, turn_id, *, interrupted):
        events = rows(self.store, 'SELECT turn_id,kind,late,payload FROM turn_events WHERE turn_id=? ORDER BY seq', turn_id)
        kinds = [event['kind'] for event in events]
        self.assertEqual(kinds, ['tool_call', 'tool_result', 'text', 'usage'] +
                         ([] if interrupted else ['error']) + ['text', 'usage'] + ([] if interrupted else ['done']))
        self.assertTrue(all(event['turn_id'] == turn_id for event in events))
        payloads = [json.loads(event['payload']) for event in events]
        self.assertEqual(payloads[0]['input'], {'command': 'sleep 30', 'run_in_background': True})
        self.assertIn('background', payloads[1]['content'])
        text = ''.join(payload['chunk'] for event, payload in zip(events, payloads) if event['kind'] == 'text')
        self.assertEqual(text, '后台任务已开始。' + ('收到打断，后台任务已停止。' if interrupted else '中文，后台任务结束。'))
        usage = [(payload['input_tokens'], payload['output_tokens']) for event, payload in zip(events, payloads)
                 if event['kind'] == 'usage']
        self.assertEqual(usage, [(7, 3), (11, 5)])
        self.assertEqual([bool(e['late']) for e in events if e['kind'] == 'usage'], [False, interrupted])
        self.assertEqual(_usage(self.store, turn_id), (7, 3) if interrupted else (11, 5))
        evidence = rows(self.store, 'SELECT kind FROM turn_stop_evidence WHERE turn_id=?', turn_id)
        self.assertEqual(evidence, [{'kind': 'cancel_receipt'}] if interrupted else [])
        self.assertEqual(kinds.count('done'), 0 if interrupted else 1)

    def test_expiry_reclaim_at_cli_boundary_records_failure_and_keeps_unknown_gate(self):
        clock = [datetime(2030, 1, 1, tzinfo=timezone.utc)]
        formatted = lambda value: value.isoformat().replace('+00:00', 'Z')
        adapter = self.backend.connectors['claude-code']
        gate, selected, resume, finished = adapter.claude.gate, threading.Event(), threading.Event(), threading.Event()
        write, pump = gate.write, adapter._pump

        def pause(*args, **kwargs):
            selected.set()
            if not resume.wait(5):
                raise TimeoutError('input boundary was not released')
            return write(*args, **kwargs)

        def finish(*args):
            try:
                pump(*args)
            finally:
                finished.set()

        with patch('core.store.sqlite._now', side_effect=lambda: formatted(clock[0])), \
             patch('core.backend.sessions.now', side_effect=lambda seconds=0: formatted(clock[0] + timedelta(seconds=seconds))), \
             patch.object(gate, 'write', side_effect=pause), patch.object(adapter, '_pump', side_effect=finish):
            s, old = self.session()
            try:
                receipt = self.send(s, old, {'remember': 'must not arrive'})
                self.assertTrue(selected.wait(5))
                clock[0] += timedelta(seconds=30)
                new = self.http('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': 'window'}, 201)
                self.assertEqual(new['generation'], int(old['X-Anpai-Fence']) + 1)
            finally:
                resume.set()
            self.assertTrue(finished.wait(5))
            self.assertEqual(self.http('GET', f'/v1/sessions/{s["id"]}/turns/{receipt["turn"]["id"]}')['state'], 'unknown')
            self.assertFalse((self.root / 'ws/studio/fake-calls.jsonl').exists())
            events = self.backend.events.page(0, 100)['items']
            self.assertTrue(any(e['type'] == 'session.turn_event' and e['data']['kind'] == 'error'
                                and e['data']['payload'].get('code') == 'LEASE_REVOKED' for e in events))
            fence = {'X-Anpai-Lease': new['lease_id'], 'X-Anpai-Fence': str(new['generation'])}
            ref = self.http('POST', '/v1/content', {'text': 'blocked', 'media_type': 'text/plain'}, 201)
            body = {'mid': uuid.uuid4().hex, 'thread': s['id'], 'to': s['bot_id'],
                    'kind': 'question', 'body_ref': ref}
            result = self.http('POST', f'/v1/sessions/{s["id"]}/messages', body, 409, fence)
            self.assertEqual(result['error']['code'], 'TURN_STOP_UNCONFIRMED')

    def test_turns_identity_cli_decisions_proofs_and_expiry(self):
        s, fence = self.session()
        self.assertEqual([c['id'] for c in self.http('GET', '/v1/status')['connectors']], ['claude-code'])
        first, second = self.send(s, fence, {'remember': 'marker'}), None
        self.assertEqual(self.settle(s, first), 'succeeded')
        second = self.send(s, fence, {'recall': True})
        self.assertEqual(self.settle(s, second), 'succeeded')
        calls = self.calls()
        self.assertEqual(calls[0]['args'][-2:], ['--session-id', s['cli_session_id']])
        self.assertEqual(calls[1]['args'][-2:], ['--resume', s['cli_session_id']])
        args = calls[0]['args']
        self.assertIn('Bash(anpai ask:*)', args[args.index('--allowedTools') + 1].split(','))
        self.assertEqual(args[args.index('--permission-prompts') + 1], 'none')
        history = self.http('GET', f'/v1/sessions/{s["id"]}/messages')['items']
        self.assertEqual([h.get('turn_id') for h in history], [first['turn']['id']] * 2 + [second['turn']['id']] * 2)
        env, token = calls[0]['env'], calls[0]['session']
        self.assertEqual((calls[1]['session'], env['ANPAI_BASE_URL']), (token, 'http://%s:%d' % self.service.address))
        self.assertEqual(env['ANPAI_SESSION_AUTH'], '1')
        self.assertNotIn('ANPAI_TOKEN_FILE', env)
        self.assertEqual(shutil.which('anpai', path=env['PATH']), str(ROOT / 'bin/anpai'))
        active = self.send(s, fence, {'mode': 'cancel'})
        # What the supervisor's tool call runs: bin/anpai with only the injected variables.
        child = {k: v for k, v in os.environ.items() if not k.startswith('ANPAI_')} | env
        run = subprocess.run(['anpai', 'ask', '--context', 'from-cli', '--option', 'a', '--option', 'b',
                              '--recommend', 'a'], env=child, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stdout)
        asked, bot = json.loads(run.stdout), {'X-Anpai-Session': token}
        d = self.http('POST', '/v1/decisions', ASK, 201, bot)
        self.assertEqual(self.http('GET', '/v1/decisions', headers=bot)['items'], [asked, d])
        self.http('GET', '/v1/decisions', expected=403, headers=bot)
        self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, fence)
        self.assertEqual(self.settle(s, active), 'interrupted')
        for path in ('/v1/snapshot', '/v1/sessions', '/v1/stream/events'):
            self.http('GET', path, expected=403, headers=bot)
        self.http('GET', '/v1/status', expected=403, headers={'X-Anpai-Session': 'forged'})
        other, other_fence = self.session()
        active = self.send(other, other_fence, {'mode': 'cancel'})
        self.assertEqual(self.http('GET', '/v1/decisions', headers={'X-Anpai-Session': self.backend.identities.token(
            other['id'])})['items'], [])
        native = self.backend.connectors['claude-code'].sessions[other['id']]
        for _ in range(100):
            if native.turn and native.turn.offset:
                break
            time.sleep(.01)
        self.assertTrue(native.turn and native.turn.offset)
        self.http('POST', f'/v1/sessions/{other["id"]}/interrupt', None, 201, other_fence)
        self.assertEqual(self.settle(other, active), 'interrupted')
        answer = {'answer': 'yes', 'proof': self.proof(type='issue', decision_id=d['id'], answer='yes')['proof']}
        self.http('POST', f'/v1/decisions/{d["id"]}/answer', answer, 403, bot)
        self.http('POST', f'/v1/decisions/{d["id"]}/answer', answer | {'answer': 'no'}, 403)
        done = self.http('POST', f'/v1/decisions/{d["id"]}/answer', answer, 201)
        self.assertEqual((done['answer'], done['answered_by'], done['answered_via']), ('yes', LOCAL, 'mac_signed'))
        self.http('POST', f'/v1/decisions/{d["id"]}/answer', answer, 409)
        self.assertEqual(len(expire_due(self.backend, 3600)), 0)
        self.assertEqual(len(expire_due(self.backend, 0)), 2)
        states = {x['id']: x for x in self.http('GET', '/v1/decisions')['items']}
        self.assertEqual((states[asked['id']]['state'], states[asked['id']]['answer']), ('expired', None))
        self.assertEqual((states[d['id']]['state'], states[d['id']]['answer']), ('expired', 'yes'))
        self.assertEqual(self.proof(type='issue', decision_id=asked['id'], answer='a')['code'], 'CONFLICT')

    def test_worker_callback_never_exports_window_credential(self):
        for cli, family in (('claude-code', 'claude'), ('acp', 'acp'), ('codex', 'codex'), ('grok', 'grok')):
            with self.subTest(cli=cli):
                sid = 'worker-' + cli
                self.store.create_bot(sid, sid, {'type': 'worker', 'trust': 'owner'})
                self.store.create_session(sid, sid, cli, 'human', 'studio')
                token = self.backend.identities.issue(sid, sid, 'owner')
                with patch.dict(os.environ, {'ANPAI_TOKEN_FILE': '/parent/window-token',
                                             'ANPAI_SESSION': 'stale-parent-session'}):
                    env = child_environment(family, self.backend.environment(sid))
                self.assertFalse('ANPAI_TOKEN_FILE' in env)
                self.assertEqual(env.get('ANPAI_SESSION_AUTH'), '1')
                self.assertTrue(env.get('ANPAI_SESSION') == token)

    def test_worker_callback_is_bound_to_its_session_and_operations(self):
        s, _ = self.session(type='worker')
        other = self.http('POST', '/v1/sessions', {'bot_id': s['bot_id'], 'workdir': 'studio'}, 201)
        token = self.backend.identities.token(s['id'])
        bearer = {'Authorization': 'Bearer ' + token}
        callback = bearer | {'X-Anpai-Session': token}
        self.http('POST', '/v1/decisions', ASK, 201, {
            'X-Anpai-Session': self.backend.identities.token(other['id'])})

        self.http('GET', '/v1/status', headers=callback)
        child = {k: v for k, v in os.environ.items() if not k.startswith('ANPAI_')}
        child.update(self.backend.environment(s['id']))
        run = subprocess.run(['anpai', 'status'], env=child, capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertEqual(json.loads(run.stdout)['service'], 'anpai')
        decision = self.http('POST', '/v1/decisions', ASK, 201, callback)
        self.assertEqual(self.http('GET', '/v1/decisions', headers=callback | {
            'X-Anpai-Wait': decision['id']})['items'], [decision])
        self.http('GET', '/v1/status', expected=401, headers=bearer)
        self.http('GET', '/v1/status', expected=401, headers=bearer | {
            'X-Anpai-Session': self.backend.identities.token(other['id'])})
        self.http('POST', '/v1/limits/reset', {'scope': 'global', 'key': '*'}, 403, callback)
        self.http('PUT', '/v1/dispatch/rules', {'roles': {}, 'rules': []}, 403,
                  callback | {'If-Match': '"0"'})
        self.http('POST', '/v1/bots', BOT, 403, callback)
        self.http('GET', '/v1/tasks', expected=403, headers=callback)
        self.http('GET', '/v1/snapshot', expected=403, headers=callback)
        self.http('POST', '/v1/auth/browser', {}, 403, callback | {'Origin': self.service.origin})
        self.http('GET', '/v1/stream?after=0&epoch=fixture', expected=401, headers=callback)

    def test_worker_status_only_describes_the_bound_session(self):
        worker, _ = self.session(type='worker')
        supervisor, _ = self.session()
        self.store.transition_session(worker['id'], 'busy')
        self.store.create_turn('supervisor-status-turn', supervisor['id'])
        host = self.backend.m3.host
        with patch.object(host, 'connections', {'fixture-plugin': object()}), \
                patch.object(host, 'status', return_value={'state': 'running'}), \
                patch.object(self.backend.quota, 'global_tripped', return_value=True):
            window = self.http('GET', '/v1/status')
            self.assertEqual(window['plugins'], ['fixture-plugin'])
            self.assertIs(window['tripped'], True)
            self.assertEqual(self.http('GET', '/v1/status', headers=self.callback(supervisor)), window)
            status = self.http('GET', '/v1/status', headers=self.callback(worker))
        self.assertEqual(status, {'service': 'anpai', 'contract_version': window['contract_version'],
                                  'session_id': worker['id'], 'state': 'busy'})

    def test_old_worker_callback_cannot_gain_supervisor_access_after_promotion(self):
        for method, path, body in (('GET', '/v1/status', None),
                                   ('POST', '/v1/supervisor/tools', {'tool': 'status'})):
            with self.subTest(path=path):
                worker, _ = self.session(type='worker')
                callback = self.callback(worker)
                self.store.create_turn(uuid.uuid4().hex, worker['id'])
                if method == 'GET':
                    self.assertEqual(self.http(method, path, headers=callback)['session_id'], worker['id'])
                else:
                    self.http(method, path, body, 403, callback)
                self.http('PUT', '/v1/bots/' + worker['bot_id'], BOT | {'type': 'supervisor'},
                          200, {'If-Match': '"1"'})
                error = self.http(method, path, body, 403, callback)['error']
                self.assertEqual(error['code'], 'FORBIDDEN')
                self.assertIn('新建会话', error['message'])

    def test_downgraded_bot_cannot_write_with_its_issued_owner_credential(self):
        owner, _ = self.session(type='worker')
        task = self.http('POST', '/v1/tasks', {'owner_bot': owner['bot_id'], 'title': 'review',
                                              'change': False}, 201)
        notes = self.http('POST', '/v1/content', {'text': 'review notes', 'media_type': 'text/plain'}, 201)
        review = {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass', 'notes_ref': notes}
        for role, path, body in (('worker', '/v1/decisions', ASK), ('reviewer', '/v1/reviews', review)):
            with self.subTest(path=path):
                session, _ = self.session(type=role)
                callback = self.callback(session)
                replay = callback | {'Idempotency-Key': uuid.uuid4().hex}
                self.http('POST', path, body, 201, replay)
                self.http('PUT', '/v1/bots/' + session['bot_id'], BOT | {'type': role, 'trust': 'external'},
                          200, {'If-Match': '"1"'})
                for label, headers in (('fresh', callback), ('replay', replay)):
                    with self.subTest(write=label):
                        self.http('POST', path, body, 403, headers)

    def test_reviewer_callback_retains_review_tools(self):
        worker, _ = self.session(type='worker')
        reviewer, _ = self.session(type='reviewer')
        task = self.http('POST', '/v1/tasks', {'owner_bot': worker['bot_id'], 'title': 'review',
                                              'change': True}, 201)
        notes = self.http('POST', '/v1/content', {'text': 'review notes', 'media_type': 'text/plain'}, 201)
        body = {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass', 'notes_ref': notes}

        callback = self.callback(reviewer)
        self.assertEqual(self.http('GET', '/v1/tasks', headers=callback)['items'], [task])
        run = self.store.create_run('review-run', {'task_id': task['id'], 'session_id': worker['id'],
                                    'executor': worker['bot_id'], 'bot_version': worker['bot_version'],
                                    'task_revision': task['revision'], 'model': BOT['executors'][0]['model'],
                                    'effort': 'low'}, workspace=self.root / 'ws')
        self.store.transition_run(run['id'], 'running')
        run = self.store.transition_run(run['id'], 'done')
        review = self.http('POST', '/v1/reviews', body, 201, callback)
        self.assertEqual(review['reviewer_bot'], reviewer['bot_id'])
        self.http('POST', '/v1/reviews', body, 403, self.callback(worker))
        task_path = '/v1/tasks/' + task['id']
        scorecard_path = '/v1/runs/' + run['id'] + '/scorecard'
        for path, expected in ((task_path, self.store.get_task(task['id'])), ('/v1/runs/' + run['id'], run),
                               (task_path + '/runs', {'items': [run], 'next_after': None}),
                               (task_path + '/reviews', {'items': [review], 'next_after': None}),
                               (scorecard_path, self.http('GET', scorecard_path))):
            with self.subTest(path=path.rsplit('/', 1)[-1]):
                self.assertEqual(self.http('GET', path, headers=callback), expected)
                self.http('GET', path, expected=403, headers=self.callback(worker))

        external, _ = self.session(type='reviewer', trust='external')
        self.assertEqual(self.http('GET', '/v1/tasks', headers=self.callback(external))['items'], [])
        for path in (task_path, '/v1/runs/' + run['id'], task_path + '/runs', task_path + '/reviews', scorecard_path):
            with self.subTest(external_path=path.rsplit('/', 1)[-1]):
                self.http('GET', path, expected=403, headers=self.callback(external))

    def test_decision_and_review_reject_issued_credentials_in_idempotency_keys(self):
        worker, _ = self.session(type='worker')
        reviewer, _ = self.session(type='reviewer')
        task = self.http('POST', '/v1/tasks', {'owner_bot': worker['bot_id'], 'title': 'review',
                                              'change': False}, 201)
        notes = self.http('POST', '/v1/content', {'text': 'review notes', 'media_type': 'text/plain'}, 201)
        review = {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass', 'notes_ref': notes}
        credential = self.callback(worker)['X-Anpai-Session']
        for path, body, session, key in (('/v1/decisions', ASK, worker, credential),
                                         ('/v1/reviews', review, reviewer, 'review-' + credential)):
            headers = self.callback(session) | {'Idempotency-Key': key}
            status, value = self.request('POST', path, body, headers)
            with self.subTest(path=path, check='ledger'):
                self.assertFalse(rows(self.store, 'SELECT 1 FROM idempotency WHERE path=? AND '
                                      '(instr(key, ?) > 0 OR instr(response, ?) > 0)', path, credential, credential),
                                 'issued credential reached the idempotency ledger')
            with self.subTest(path=path, check='response'):
                self.assertFalse(credential in json.dumps(value), 'issued credential reached the response')
                self.assertEqual(status, 400)
                self.assertTrue(value.get('error', {}).get('code') == 'INVALID_REQUEST')

    def test_issued_credential_is_masked_before_turn_publish_and_persistence(self):
        credential = 'fixture-' + 'a' * 35
        lookalike = 'fixture-' + 'b' * 35
        with patch('core.identity.sessions.secrets.token_urlsafe', return_value=credential):
            worker, _ = self.session(type='worker')
        raw = f'example {lookalike} value={credential}'
        filtered = f'example {lookalike} value=[REDACTED]'
        turn_id = 'redaction-turn'
        self.store.create_turn(turn_id, worker['id'])
        turn = Turn(self.backend, worker, turn_id, None, include_tool_results=True)
        turn.output(raw[:-12])
        self.assertFalse(rows(self.store, 'SELECT 1 FROM turn_events WHERE turn_id=?', turn_id))
        turn.output(raw[-12:] + '\n')
        turn.event('tool_result', {'content': raw, 'nested': [{credential: credential}]})
        tool = {'content': filtered, 'nested': [{'[REDACTED]': '[REDACTED]'}]}
        stored = rows(self.store, 'SELECT payload FROM turn_events WHERE turn_id=? ORDER BY seq', turn_id)
        stream = self.http('GET', '/v1/stream/events?after=0')['items']
        output = next(event for event in stream if event['type'] == 'session.output')
        result = next(event for event in stream if event['type'] == 'session.turn_event')
        content = self.http('POST', '/v1/content', {'text': raw, 'media_type': 'text/plain'}, 201)
        saved = self.http('GET', '/v1/content/' + content['sha256'])['text']
        decision = self.http('POST', '/v1/decisions', ASK | {'context': raw}, 201, self.callback(worker))
        decision_event = next(event for event in self.http('GET', '/v1/stream/events?after=0')['items']
                              if event['type'] == 'decision.created')
        for where, actual, expected in (
            ('turn text', json.loads(stored[0]['payload']), {'chunk': filtered + '\n', 'offset': 0}),
            ('turn tool result', json.loads(stored[1]['payload']), tool),
            ('stream text', output['data']['chunk'], filtered + '\n'),
            ('stream tool result', result['data']['payload'], tool),
            ('saved content', saved, filtered),
            ('decision response', decision['context'], filtered),
            ('decision ledger', self.store.get_decision(decision['id'])['context'], filtered),
            ('decision stream', decision_event['data']['context'], filtered),
        ):
            with self.subTest(where=where):
                self.assertTrue(actual == expected, 'expected only the issued credential to be masked')

    def test_action_answers_pass_the_shadow_gate(self):
        action = {'target': {'kind': 'core'}, 'action': 'notify', 'arguments': {'text': '中文'}}
        for answer, status, proof in (('yes', 'shadowed', 'approval'), ('no', 'denied', 'denial')):
            d = self.http('POST', '/v1/decisions', ASK | {'action': action, 'action_approve_option': 'yes'}, 201)
            issued = self.proof(type='issue', decision_id=d['id'], answer=answer)
            self.http('POST', f'/v1/decisions/{d["id"]}/answer', {'answer': answer, 'proof': issued['proof']}, 201)
            invocation = self.store.get_action_invocation(decision_id=d['id'])
            self.assertEqual((invocation['status'], invocation['executed'], invocation['shadow']), (status, 0, 1))
            self.assertEqual([(c['seq'], c['decision_proof']) for c in invocation['checks']], [(1, None), (2, proof)])

    def test_interrupt_and_unknown_turn_resume_with_signed_proof(self):
        s, fence = self.session()
        stopped = self.send(s, fence, {'mode': 'cancel'})
        native = self.backend.connectors['claude-code'].sessions[s['id']]
        while not (native.turn and native.turn.offset):  # the CLI is up and streaming
            time.sleep(.025)
        self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, fence)
        self.assertEqual(self.settle(s, stopped), 'interrupted')
        self.assertEqual(self.settle(s, self.send(s, fence, {'remember': 'kept'})), 'succeeded')
        self.assertEqual(self.settle(s, self.send(s, fence, {'mode': 'die'})), 'unknown')
        handle = {'lease_id': fence['X-Anpai-Lease'], 'generation': int(fence['X-Anpai-Fence'])}
        body = handle | {'confirm': True, 'proof': 'f' * 64}
        self.http('POST', f'/v1/sessions/{s["id"]}/resume', body, 403)
        self.assertEqual(self.proof(type='issue_resume', session_id=s['id'], **handle | {'generation': 99})['code'],
                         'CONFLICT')
        body['proof'] = self.proof(type='issue_resume', session_id=s['id'], **handle)['proof']
        resumed = self.http('POST', f'/v1/sessions/{s["id"]}/resume', body, 201)
        self.http('POST', f'/v1/sessions/{s["id"]}/resume', body, 403)  # consumed
        self.assertEqual((resumed['cli_session_id'], self.http('GET', '/v1/sessions')['items'][0]['state']),
                         (s['cli_session_id'], 'unknown'))
        recalled = self.send(resumed, fence, {'recall': True})
        self.assertEqual(self.settle(resumed, recalled), 'succeeded')
        last = self.calls()[-1]
        self.assertEqual(last['args'][-2:], ['--resume', s['cli_session_id']])
        self.assertNotEqual(last['session'], self.calls()[0]['session'])
        reply = self.http('GET', f'/v1/sessions/{resumed["id"]}/messages')['items'][-1]
        self.assertEqual(reply['turn_id'], recalled['turn']['id'])
        self.assertIn('kept', self.http('GET', '/v1/content/' + reply['message']['body_ref']['sha256'])['text'])
        # A lease carried across resume and renewed during a two-stage turn must
        # still authorize an interrupt against the new session.
        next_turn = self.send(resumed, fence, {'mode': 'two_stage'})
        current = self.backend.connectors['claude-code'].sessions[resumed['id']].turn
        for _ in range(200):
            if current.result_seen:
                break
            time.sleep(.01)
        self.assertTrue(current.result_seen)
        self.http('POST', f'/v1/sessions/{resumed["id"]}/lease/renew', handle, 201)
        self.http('POST', f'/v1/sessions/{resumed["id"]}/interrupt', None, 201, fence)
        self.assertEqual(self.settle(resumed, next_turn), 'interrupted')

    def test_interrupt_after_intermediate_result_uses_replacement_lease(self):
        s, old = self.session()
        receipt = self.send(s, old, {'mode': 'two_stage'})
        adapter = self.backend.connectors['claude-code']
        current = adapter.sessions[s['id']].turn
        self.addCleanup(lambda: adapter.claude._kill(current) if not current.drained.is_set() else None)
        for _ in range(200):
            if current.result_seen:
                break
            time.sleep(.01)
        self.assertTrue(current.result_seen)
        self.http('POST', f'/v1/sessions/{s["id"]}/lease/release',
                  {'lease_id': old['X-Anpai-Lease'], 'generation': int(old['X-Anpai-Fence'])}, 201)
        lease = self.http('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': 'window'}, 201)
        new = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 409, old)
        self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, new)
        self.assertEqual(self.settle(s, receipt), 'interrupted')

    def test_rejected_interrupt_keeps_running_then_cli_succeeds(self):
        s, fence = self.session()
        receipt = self.send(s, fence, {'mode': 'two_stage'})
        adapter = self.backend.connectors['claude-code']
        current = adapter.sessions[s['id']].turn
        self.addCleanup(lambda: adapter.claude._kill(current) if not current.drained.is_set() else None)
        for _ in range(200):
            if current.result_seen:
                break
            time.sleep(.01)
        self.assertTrue(current.result_seen)
        self.wait_background_usage(receipt['turn']['id'])
        self.refuse_deferred_interrupt_with_new_fence(s, fence, 'scene-refused')
        self.assertIsNone(current.cancel_at)
        state = self.http('GET', f'/v1/sessions/{s["id"]}/turns/{receipt["turn"]["id"]}')
        self.assertEqual(state['state'], 'running')
        errors = [e['data']['payload'] for e in self.backend.events.page(0, 100)['items']
                  if e['type'] == 'session.turn_event' and e['data']['kind'] == 'error']
        self.assertIn({'code': 'INTERRUPT_NOT_DISPATCHED', 'reason': 'CONFLICT'}, errors)
        (self.root / 'ws/studio/continue-two-stage').touch()
        self.assertEqual(self.settle(s, receipt), 'succeeded')
        self.assert_background_events(receipt['turn']['id'], interrupted=False)
        sessions = self.http('GET', '/v1/sessions')['items']
        self.assertEqual(next(item for item in sessions if item['id'] == s['id'])['state'], 'idle')

    def test_background_sequence_delivered_interrupt_has_one_terminal(self):
        s, fence = self.session()
        receipt = self.send(s, fence, {'mode': 'two_stage'})
        adapter = self.backend.connectors['claude-code']
        current = adapter.sessions[s['id']].turn
        self.addCleanup(lambda: adapter.claude._kill(current) if not current.drained.is_set() else None)
        self.wait_background_usage(receipt['turn']['id'])
        self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, fence)
        self.assertEqual(self.settle(s, receipt), 'interrupted')
        self.assert_background_events(receipt['turn']['id'], interrupted=True)

    def test_background_interrupt_without_receipt_keeps_output_and_session_writable(self):
        s, fence = self.session()
        receipt = self.send(s, fence, {'mode': 'two_stage_exit_on_interrupt'})
        adapter = self.backend.connectors['claude-code']
        current = adapter.sessions[s['id']].turn
        self.addCleanup(lambda: adapter.claude._kill(current) if not current.drained.is_set() else None)
        self.wait_background_usage(receipt['turn']['id'])
        self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, fence)
        self.assertEqual(self.settle(s, receipt), 'interrupted')
        self.assertEqual(self.store.get_session(s['id'])['state'], 'idle')
        events = rows(self.store, 'SELECT kind,payload FROM turn_events WHERE turn_id=? ORDER BY seq',
                      receipt['turn']['id'])
        self.assertEqual([e['kind'] for e in events], ['tool_call', 'tool_result', 'text', 'usage'])
        self.assertIn('后台任务已开始', ''.join(json.loads(e['payload']).get('chunk', '') for e in events))
        evidence = rows(self.store, 'SELECT kind,evidence_ref FROM turn_stop_evidence WHERE turn_id=?',
                        receipt['turn']['id'])
        self.assertEqual(evidence[0]['kind'], 'execution_stopped')
        ref = json.loads(evidence[0]['evidence_ref'])
        proof = json.loads((self.root / 'data' / ref['path']).read_text())
        self.assertTrue(proof['interrupt_dispatched'] and proof['exited_before_cleanup']
                        and proof['process_group_stopped'])
        self.assertIn(current.process.pid, proof['observed_pids'])
        self.assertIn(current.process.pid, proof['observed_groups'])
        self.assertEqual(self.settle(s, self.send(s, fence, {'remember': 'continued'})), 'succeeded')

    def test_foreground_daemon_cleanup_failure_blocks_next_http_write(self):
        s, fence = self.session()
        receipt = self.send(s, fence, {'mode': 'two_stage_foreground_daemon'})
        adapter = self.backend.connectors['claude-code']
        current = adapter.sessions[s['id']].turn
        self.addCleanup(lambda: adapter.claude._kill(current) if not current.drained.is_set() else None)
        deadline = time.monotonic() + 6
        while not current.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(current.result_seen)
        child = int((self.root / 'ws/studio/foreground-daemon').read_text())
        identity = adapter.claude._process_info(child)
        self.assertIn(child, {info.pid for info in current.observed_descendants.values()})
        real_kill = os.kill

        def clean_fixture():
            try:
                info = adapter.claude._process_info(child)
                if (info.started, info.uid) == (identity.started, identity.uid):
                    real_kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass

        self.addCleanup(clean_fixture)

        def deny_child(pid, signum):
            if pid == child and signum in (signal.SIGTERM, signal.SIGKILL):
                raise PermissionError(errno.EPERM, 'synthetic')
            return real_kill(pid, signum)

        with patch('core.connectors.claude.os.kill', side_effect=deny_child):
            self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, fence)
            self.assertEqual(self.settle(s, receipt), 'unknown')
        self.assertFalse(current.stopped)
        ref = self.http('POST', '/v1/content', {'text': '{}', 'media_type': 'text/plain'}, 201)
        self.http('POST', f'/v1/sessions/{s["id"]}/messages',
                  {'mid': uuid.uuid4().hex, 'thread': s['id'], 'to': s['bot_id'],
                   'kind': 'question', 'body_ref': ref}, 409, fence)
        self.assertEqual(len(self.calls()), 1)

    def test_cached_refusal_same_key_redelivers_to_original_cli(self):
        s, fence = self.session()
        receipt = self.send(s, fence, {'mode': 'two_stage'})
        adapter = self.backend.connectors['claude-code']
        current = adapter.sessions[s['id']].turn
        self.addCleanup(lambda: adapter.claude._kill(current) if not current.drained.is_set() else None)
        self.wait_background_usage(receipt['turn']['id'])
        key = 'scene-retry'
        first, new = self.refuse_deferred_interrupt_with_new_fence(s, fence, key)
        self.assertIsNone(current.cancel_at)
        retry = self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201,
                          new | {'Idempotency-Key': key})
        self.assertEqual(first, retry)
        self.assertEqual(self.settle(s, receipt), 'interrupted')
        self.assertIsNotNone(current.cancel_at)

    def test_background_kill_after_result_makes_ledger_unknown(self):
        self._background_abnormal_exit('two_stage_kill', -9)

    def test_background_exit_one_after_result_makes_ledger_unknown(self):
        self._background_abnormal_exit('two_stage_exit1', 1)

    def _background_abnormal_exit(self, mode, returncode):
        s, fence = self.session()
        receipt = self.send(s, fence, {'mode': mode})
        current = self.backend.connectors['claude-code'].sessions[s['id']].turn
        self.addCleanup(lambda: self.backend.connectors['claude-code'].claude._kill(current)
                        if not current.drained.is_set() else None)
        self.wait_background_usage(receipt['turn']['id'])
        (self.root / 'ws/studio/continue-two-stage').touch()
        self.assertEqual(self.settle(s, receipt), 'unknown')
        self.assertEqual(current.process.returncode, returncode)
        self.assertEqual(self.store.get_session(s['id'])['state'], 'unknown')

    def test_interrupt_with_expired_then_reacquired_lease_uses_new_generation(self):
        clock = [datetime(2030, 1, 1, tzinfo=timezone.utc)]
        formatted = lambda value: value.isoformat().replace('+00:00', 'Z')
        with patch('core.store.sqlite._now', side_effect=lambda: formatted(clock[0])), \
             patch('core.backend.sessions.now', side_effect=lambda seconds=0: formatted(clock[0] + timedelta(seconds=seconds))):
            s, old = self.session()
            receipt = self.send(s, old, {'mode': 'two_stage'})
            adapter = self.backend.connectors['claude-code']
            current = adapter.sessions[s['id']].turn
            self.addCleanup(lambda: adapter.claude._kill(current) if not current.drained.is_set() else None)
            for _ in range(200):
                if current.result_seen:
                    break
                time.sleep(.01)
            self.assertTrue(current.result_seen)
            clock[0] += timedelta(seconds=30)
            lease = self.http('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': 'window'}, 201)
            new = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
            self.assertEqual(lease['generation'], int(old['X-Anpai-Fence']) + 1)
            self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 409, old)
            self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, new)
            self.assertEqual(self.settle(s, receipt), 'interrupted')

    def test_interrupt_signal_recheck_failure_leaves_cli_and_turn_running(self):
        s, fence = self.session()
        receipt = self.send(s, fence, {'mode': 'two_stage'})
        adapter = self.backend.connectors['claude-code']
        current = adapter.sessions[s['id']].turn
        self.addCleanup(lambda: adapter.claude._kill(current) if not current.drained.is_set() else None)
        for _ in range(200):
            if current.result_seen:
                break
            time.sleep(.01)
        self.assertTrue(current.result_seen)
        gate, checks = adapter.claude.gate, []
        status = gate.status

        def revoke_at_signal(*args, **kwargs):
            result = status(*args, **kwargs)
            checks.append(result)
            return {**result, 'can_write': False} if len(checks) == 2 else result

        with patch.object(gate, 'status', side_effect=revoke_at_signal), patch('os.killpg') as signal_process:
            self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, fence)
            signal_process.assert_not_called()
        self.assertEqual(len(checks), 2)
        self.assertIsNone(current.cancel_at)
        self.assertEqual(current.state, 'running')
        self.assertEqual(self.http('GET', f'/v1/sessions/{s["id"]}/turns/{receipt["turn"]["id"]}')['state'], 'running')
        (self.root / 'ws/studio/continue-two-stage').touch()
        self.assertEqual(self.settle(s, receipt), 'succeeded')

    def test_interrupt_after_process_drain_does_not_hide_natural_success(self):
        s, fence = self.session()
        adapter = self.backend.connectors['claude-code']
        proceed, pump_started = threading.Event(), threading.Event()
        original_pump = adapter._pump

        def delayed_pump(*args):
            pump_started.set()
            if not proceed.wait(5):
                raise TimeoutError('test did not release pump')
            original_pump(*args)

        try:
            with patch.object(adapter, '_pump', side_effect=delayed_pump):
                receipt = self.send(s, fence, {'mode': 'two_stage'})
                current = adapter.sessions[s['id']].turn
                self.addCleanup(lambda: adapter.claude._kill(current) if not current.drained.is_set() else None)
                self.assertTrue(pump_started.wait(5))
                (self.root / 'ws/studio/continue-two-stage').touch()
                self.assertTrue(current.drained.wait(5))
                self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, fence)
                self.assertEqual(self.http('GET', f'/v1/sessions/{s["id"]}/turns/{receipt["turn"]["id"]}')['state'], 'running')
        finally:
            proceed.set()
        self.assertEqual(self.settle(s, receipt), 'succeeded')


if __name__ == '__main__':
    unittest.main()
