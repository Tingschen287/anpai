"""core.testing against a real `python3.12 -m core.api`: the activation gate, the scripted fake
connector behind the product's Claude adapter, faults, recovery cycles and content fixtures."""
import http.client
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

from core.testing.control import call

from core.testing.safe_temp import test_directory

ROOT = Path(__file__).resolve().parents[3]
API = json.loads((ROOT / 'contracts/openapi.json').read_text())
EXTERNAL = json.loads((ROOT / 'contracts/security.fixtures.json').read_text())['external_text']
LATE = [{'result': 'error'}, {'text': 'late\n'}, {'result': 'success'}, {'exit': 0}]
CONFIG = {'recovery_interval': .1, 'fake': {'scripts': [
    {'match': '^chunks', 'steps': [{'text': '中文\n第二行🙂\n', 'split': 2}, {'result': 'success'}]},
    {'match': '^exit0', 'steps': [{'text': 'partial\n'}, {'result': 'error'}, {'exit': 0}]},
    {'match': '^long', 'steps': [{'stream': 'line {n}\n'}], 'on_interrupt': LATE},
    {'match': '^lease', 'steps': [{'stream': 'old {n}\n', 'count': 100}, {'result': 'success'}]},
    {'match': '^ask', 'steps': [{'run': ['anpai', 'ask', '--context', 'from-fake', '--option', 'a', '--option', 'b',
                                         '--recommend', 'a']}, {'result': 'success'}]},
    {'match': '^wait', 'steps': [{'wait': True}, {'result': 'success'}]}]}}
BOT = {'name': 'm1', 'avatar': 'M', 'type': 'acceptance', 'mode': 'resident', 'studio': 'm1', 'brief': 'b.md',
       'executors': [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}], 'listen': {'version': 1, 'rules': []},
       'trust': 'owner'}
SETTLED = ('succeeded', 'failed', 'unknown', 'interrupted')


def scratch():
    return tempfile.TemporaryDirectory(dir=test_directory('/private/tmp' if sys.platform == 'darwin' else None))  # short socket paths


def strict(value, schema):
    """Draft 2020-12 check, extra properties included. Same shape as the contract mock."""
    from jsonschema import Draft202012Validator, FormatChecker
    Draft202012Validator({**schema, 'components': API['components']}, format_checker=FormatChecker()).validate(value)


def fence(lease):
    return {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}


class Service:
    """One core.api process; config None means no --test-config, flag None no ANPAI_TEST_MODE.
    HOME is the scratch root, so even a broken guard never reaches the real ~/.anpai."""

    def __init__(self, root, config=None, flag='1', data_dir=True, m3=None, classifier=None):
        self.root, self.data = Path(root), Path(root) / 'data'
        (self.root / 'ws/m1').mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith('ANPAI_') and k != 'CI'}
        env |= {'PYTHONDONTWRITEBYTECODE': '1', 'HOME': str(self.root)}
        if 'ANPAI_TEST_TMP_ROOT' in os.environ:
            env['ANPAI_TEST_TMP_ROOT'] = str(test_directory(None))
        if flag is not None:
            env['ANPAI_TEST_MODE'] = flag
        entry = ['-m', 'core.api']
        if classifier is not None:
            entry = ['-c', 'import runpy, sys; from core.connectors import claude; '
                     'executable = sys.argv.pop(1); claude.claude_executable = lambda: executable; '
                     'runpy.run_module("core.api", run_name="__main__")', str(classifier)]
        elif config is None and flag is None:
            # Exercise production registration with all model CLIs unavailable.
            entry = ['-c', 'import runpy\nfrom unittest.mock import patch\n'
                     'with patch("core.connectors.wiring._search_directories", return_value=()):\n'
                     '    runpy.run_module("core.api", run_name="__main__")']
        argv = [sys.executable, *entry, *(['--data-dir', str(self.data)] if data_dir else []), '--port', '0',
                '--workspace', str(self.root / 'ws'), '--claude-command', str(self.root / 'no-claude')]
        if config is not None:
            (self.root / 'test.json').write_text(json.dumps(config))
            argv += ['--test-config', str(self.root / 'test.json')]
        if m3 is not None:
            self.data.mkdir(parents=True, exist_ok=True)
            (self.data / 'limits.json').write_text(json.dumps(
                {k: v for k, v in m3.items() if k in ('limits', 'timezone')}))
            (self.root / 'm3.json').write_text(json.dumps(m3))
            (self.root / 'm3.json').chmod(0o600)
            argv += ['--m3-config', str(self.root / 'm3.json')]
        self.log = (self.root / 'service.log').open('a+')
        self.proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=self.log,
                                     start_new_session=True)
        line = self.proc.stdout.readline()
        self.port = json.loads(line)['port'] if line else None
        self.token = (self.data / 'run/token').read_text().strip() if self.port else None
        self.state = self.data / 'run/test'

    def stop(self):
        if not self.log.closed:
            if self.proc.poll() is None:
                self.proc.terminate()
            self.proc.communicate(timeout=15)
            self.log.seek(0)
            self.error = self.log.read()
            self.log.close()
        return self.proc.returncode, self.error

    def http(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        h = {'Authorization': 'Bearer ' + self.token}
        if method != 'GET':
            h |= {'Idempotency-Key': uuid.uuid4().hex, 'Content-Type': 'application/json'}
        try:
            conn.request(method, path, None if body is None else json.dumps(body).encode(), h | (headers or {}))
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def control(self, **request):
        response = call(self.state / 'control.sock', request)
        assert response['ok'], response
        return response

    def started(self):
        audit = self.state / 'audit.jsonl'
        lines = audit.read_text().splitlines() if audit.exists() else []
        return [r['native_id'] for r in map(json.loads, lines) if r['event'] == 'start']


class Base(unittest.TestCase):
    service = None

    def req(self, method, path, body=None, expected=200, headers=None):
        status, value = self.service.http(method, path, body, headers)
        self.assertEqual(status, expected, value)
        return value

    def session(self):
        bot = self.req('POST', '/v1/bots', BOT, 201)
        s = self.req('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': 'm1'}, 201)
        return s, self.req('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': 'window'}, 201)

    def send(self, s, lease, text, expected=201):
        ref = self.req('POST', '/v1/content', {'text': text, 'media_type': 'text/plain'}, 201)
        return self.req('POST', f'/v1/sessions/{s["id"]}/messages', {'mid': uuid.uuid4().hex, 'thread': s['id'],
                        'to': s['bot_id'], 'kind': 'question', 'body_ref': ref}, expected, fence(lease))

    def state(self, s, receipt):
        return self.req('GET', f'/v1/sessions/{s["id"]}/turns/{receipt["turn"]["id"]}')['state']

    def until(self, check, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(.05)
        self.fail('condition not reached')

    def settle(self, s, receipt):
        return self.until(lambda: (state := self.state(s, receipt)) in SETTLED and state)

    def make_bot(self, role):
        return self.req('POST', '/v1/bots', {**BOT, 'name': role, 'type': role}, 201)

    def make_task(self, owner):
        return self.req('POST', '/v1/tasks', {'title': 't-' + uuid.uuid4().hex[:8], 'owner_bot': owner['id'],
                        'change': True}, 201)

    def open_session(self, bot):
        """Each independent dispatch gets a separate fixture directory and no window lease."""
        workdir = 'm1-run-' + uuid.uuid4().hex
        (self.service.root / 'ws' / workdir).mkdir()
        return self.req('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': workdir}, 201)

    def dispatch(self, task, executor, session):
        spec = executor['executors'][0]
        body = {'task_id': task['id'], 'executor': executor['id'], 'model': spec['model'], 'effort': spec['effort'],
                'session_id': session['id'], 'bot_version': executor['version'], 'task_revision': task['revision']}
        return self.req('POST', '/v1/runs', body, 201)

    def task_runs(self, task):
        return self.req('GET', f'/v1/tasks/{task["id"]}/runs')['items']

    def settled_runs(self, task, count):
        terminal = ('done', 'failed', 'unknown')
        return self.until(lambda: (items := self.task_runs(task)) and len(items) == count
                          and all(item['status'] in terminal for item in items) and items)

    def events(self, receipt=None, kind=None):
        items, after = [], 0
        while after is not None:
            page = self.req('GET', f'/v1/stream/events?after={after}&limit=100')
            items, after = items + page['items'], page['next_after']
        return [e['data'] for e in items if (receipt is None or e['data'].get('turn_id') == receipt['turn']['id'])
                and (kind is None or kind in (e['type'], e['data'].get('kind')))]

    def outputs(self, receipt):
        return len(self.events(receipt, 'session.output'))

    def reply(self, s):
        items = self.req('GET', f'/v1/sessions/{s["id"]}/messages')['items']
        return ''.join(self.req('GET', '/v1/content/' + m['message']['body_ref']['sha256'])['text']
                       for m in items if m['message']['from'] == s['bot_id'])


class EventWakeHTTPTests(Base):
    def test_m3_policy_is_ready_before_startup_recovery(self):
        from core.backend import Backend, ledger
        from core.testing import activate
        with scratch() as directory:
            root = Path(directory)
            cfg = root / 'test.json'
            cfg.write_text(json.dumps({'m3': {'limits': {
                'bot': {'tokens': 20, 'runs': 3}, 'source': {'wakeups': 3},
                'thread': {'turns': 3, 'hops': 8}, 'global': {'tokens': 20, 'runs': 3, 'wakeups': 3}},
                'triage': {'mode': 'fixed', 'result': {
                    'category': 'note', 'urgency': 'normal', 'summary': 'ready'}}}}))
            mode = activate(cfg, {'ANPAI_TEST_MODE': '1'}, root)
            with ledger(root) as store:
                backend = Backend(store, root, mode.connectors(store, root, root))
                try:
                    store.register_principal('local', 'human', 'mac_signed')
                    store.register_owner('local')
                    store.create_bot('bot', 'test', {**BOT, 'listen': {'version': 1, 'rules': [
                        {'match': {'source': 'S'}, 'route': 'wake'}]}})
                    event = backend.intake.receive(source='S', sender_id='U', dedupe_key='pending',
                        raw_text='pending recovery', principal='local')
                    store.set_event_processing(event['id'], {'stage': 'triaged', 'status': 'pending'},
                        triage={'category': 'note', 'urgency': 'normal', 'summary': 'saved'})
                    mode.attach(backend).prepare()
                    self.assertIsNotNone(backend.intake.triage)
                    self.assertEqual(backend.quota.limits['source', 'wakeups'], 3)
                    # Do not start the control server: recovered work must already
                    # see the policy, and preparing twice must preserve its hooks.
                    reached = mode.probe.reached
                    mode.prepare()
                    self.assertIs(mode.probe.reached, reached)
                    backend.start()
                    self.until(lambda: store.list_action_invocations(event_id=event['id'])['items'])
                    self.assertEqual(store.get_event(event['id'])['route'], 'wake')
                    self.assertEqual(len(store.list_event_usage(event['id'])), 1)
                    self.assertIsNone(mode.server)
                finally:
                    backend.close()

    def test_real_service_http_to_fake_shadow_draft(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        directory = tmp.name
        limits = {'bot': {'tokens': 100, 'runs': 10}, 'source': {'wakeups': 10},
                  'thread': {'turns': 10, 'hops': 8}, 'global': {'tokens': 100, 'runs': 10, 'wakeups': 10}}
        config = {'m3_triage': {'category': 'notice', 'urgency': 'normal', 'summary': 'summary only'}}
        self.service = Service(directory, config, m3={'limits': limits})
        self.addCleanup(self.service.stop)
        bot = {**BOT, 'listen': {'version': 1, 'rules': [
            {'match': {'source': 'synthetic'}, 'route': 'wake'}]}}
        self.req('POST', '/v1/bots', bot, 201)
        ref = self.req('POST', '/v1/content', {'text': 'raw private source', 'media_type': 'text/plain'}, 201)
        event = self.req('POST', '/v1/events', {'source': 'synthetic', 'sender_id': 'u',
                         'dedupe_key': 'one', 'raw_ref': ref}, 201)
        actions = self.until(lambda: self.req('GET', '/v1/action-invocations?event_id=' + event['id'])['items'])
        self.assertEqual((actions[0]['event_id'], actions[0]['shadow'], actions[0]['executed']),
                         (event['id'], True, False))
        status = self.service.control(op='status')
        self.assertEqual(status['external_inputs'][0]['summary'], 'summary only')
        self.assertNotIn('raw private source', json.dumps(status['external_inputs']))
        self.assertEqual(status['external_environments'], [{}])
        self.assertTrue({'quota_committed', 'draft_committed'} <= status['hits'].keys())

    def test_production_start_keeps_external_event_visible_without_starting_session(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        executable = Path(tmp.name) / 'no-claude'
        executable.write_text('#!/bin/sh\nexit 99\n', encoding='utf-8')
        executable.chmod(0o700)
        classifier = Path(tmp.name) / 'fake-classifier'
        marker = classifier.with_suffix('.called')
        classifier.write_text(f'#!{sys.executable} -B\n'
                              'from pathlib import Path\n'
                              "Path(__file__).with_suffix('.called').touch()\n"
                              'raise SystemExit(99)\n', encoding='utf-8')
        classifier.chmod(0o700)
        self.service = Service(tmp.name, config=None, flag=None, classifier=classifier)
        self.addCleanup(self.service.stop)
        bot = {**BOT, 'executors': [{'cli': 'claude-code', 'model': 'fixture', 'effort': 'low'}],
               'listen': {'version': 1, 'rules': [{'match': {'source': 'synthetic'}, 'route': 'list'}]}}
        self.req('POST', '/v1/bots', bot, 201)
        ref = self.req('POST', '/v1/content', {'text': 'external source', 'media_type': 'text/plain'}, 201)
        event = self.req('POST', '/v1/events', {'source': 'synthetic', 'sender_id': 'u',
                         'dedupe_key': 'one', 'raw_ref': ref}, 201)
        def failed():
            items = self.req('GET', '/v1/events')['items']
            return next((item for item in items if item['id'] == event['id']
                         and item['processing']['status'] == 'failed'), None)

        current = self.until(failed)
        self.assertIsNone(current['route'])
        self.assertEqual(current['raw_ref'], event['raw_ref'])
        self.assertEqual(self.req('GET', '/v1/sessions')['items'], [])
        self.assertFalse(self.service.state.exists())
        self.assertFalse(marker.exists(), 'configured command was silently replaced by the default classifier')


class GateTests(Base):
    def test_half_a_request_refuses_to_start(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        cases = (({'fake': {}}, None, 'needs ANPAI_TEST_MODE=1'), (None, '1', 'set without --test-config'),
                 ({'fake': {}}, '0', 'needs ANPAI_TEST_MODE=1'), ({'fake': {'scriptz': []}}, '1', 'unknown field'),
                 ({'fake': {'scripts': [{'match': 'x', 'steps': [{'shell': 'rm'}]}]}}, '1', 'invalid step'),
                 ({'fake': {}}, '1', 'explicit --data-dir'),
                 ({'hold_run': 'done'}, '1', 'invalid hold_run'),
                 ({'usage_sample': {'kind': 'nope'}}, '1', 'usage_sample kind'),
                 ({'quota_exhausted': [1]}, '1', 'invalid quota_exhausted'))
        for index, (config, flag, message) in enumerate(cases):
            with self.subTest(config=config, flag=flag, message=message):
                root = Path(tmp.name) / str(index)
                service = Service(root, config, flag, data_dir=message != 'explicit --data-dir')
                code, error = service.stop()
                self.assertEqual((service.port, code), (None, 2))
                self.assertIn(message, error)
                for path in ('data/run', '.anpai', 'Library'):  # refused before the lock, token and port
                    self.assertFalse((root / path).exists(), path)

    def test_production_start_has_no_test_surface(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        self.service = Service(tmp.name, flag=None)
        self.addCleanup(self.service.stop)
        status = self.req('GET', '/v1/status')
        self.assertNotIn('test_mode', status)
        self.assertEqual([c['id'] for c in status['connectors']], ['acp', 'claude-code', 'codex', 'grok', 'opencode'])
        listing = self.req('GET', '/v1/connectors')
        schema = API['paths']['/v1/connectors']['get']['responses']['200']['content']['application/json']['schema']
        strict(listing, schema)
        claude = next(item for item in listing['items'] if item['id'] == 'claude-code')
        self.assertEqual(claude['unavailable_reason'], 'claude CLI executable not found or not executable')
        self.assertTrue(all(item['unavailable_reason'] for item in listing['items']))
        self.assertFalse(self.service.state.exists())


class FakeConnectorTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = scratch()
        cls.addClassCleanup(tmp.cleanup)
        cls.service = Service(tmp.name, CONFIG)
        cls.addClassCleanup(cls.service.stop)

    def tearDown(self):
        self.service.control(op='fault', scenario='clear')

    def test_public_status_matches_the_contract(self):
        from jsonschema import ValidationError
        status = self.req('GET', '/v1/status')
        strict(status, {'$ref': '#/components/schemas/Status'})
        with self.assertRaises(ValidationError):
            strict({**status, 'test_mode': True}, {'$ref': '#/components/schemas/Status'})
        self.assertNotIn('test_mode', status)
        self.assertIn(('fake', 'test-fake'), [(c['id'], c['version']) for c in status['connectors']])
        listed = self.req('GET', '/v1/connectors')
        body = API['paths']['/v1/connectors']['get']['responses']['200']['content']['application/json']['schema']
        strict(listed, body)
        sock = self.service.state / 'control.sock'
        self.assertTrue(sock.is_socket())
        self.assertIs(self.service.control(op='status')['test_mode'], True)

    def test_freeze_clock_is_private_validated_and_clearable(self):
        result = self.service.control(op='fault', scenario='freeze_clock', at='2026-11-03T08:00:00+08:00')
        self.assertEqual(result['policy_at'], '2026-11-03T00:00:00+00:00')
        for bad in ('not-a-date', '2026-11-03T00:00:00'):
            result = call(self.service.state / 'control.sock', {'op': 'fault', 'scenario': 'freeze_clock', 'at': bad})
            self.assertFalse(result['ok'])
        self.assertNotIn('policy_at', self.req('GET', '/v1/status'))
        self.assertIsNone(self.service.control(op='fault', scenario='clear')['policy_at'])

    def test_status_streamed_chunks_and_exit_zero_error_result(self):
        s, lease = self.session()
        first = self.send(s, lease, 'chunks')
        self.assertEqual(self.settle(s, first), 'succeeded')
        self.assertEqual([e['chunk'] for e in self.events(first, 'session.output')], ['中文\n', '第二行🙂\n'])
        self.assertEqual(self.reply(s), '中文\n第二行🙂\n')
        self.assertEqual(self.settle(s, self.send(s, lease, 'exit0')), 'failed')  # exit 0 is not success

    def test_interrupt_receipt_then_late_events_never_succeed(self):
        s, lease = self.session()
        receipt = self.send(s, lease, 'long')
        self.until(lambda: self.outputs(receipt))
        self.req('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, fence(lease))
        self.assertEqual(self.settle(s, receipt), 'interrupted')
        late = [e.get('chunk') for e in self.events(receipt) if e['late']]
        self.assertIn('late\n', late)
        time.sleep(.2)
        self.assertEqual(self.state(s, receipt), 'interrupted')

    def test_child_runs_bin_anpai_with_the_session_identity(self):
        s, lease = self.session()
        receipt = self.send(s, lease, 'ask')
        self.assertEqual(self.settle(s, receipt), 'succeeded')
        identity = json.loads((self.service.state / f'identity-{s["cli_session_id"]}.json').read_text())
        own = self.req('GET', '/v1/decisions', headers={'X-Anpai-Session': identity['anpai_session']})['items']
        self.assertEqual([d['context'] for d in own], ['from-fake'])  # only this session's question
        call, result = self.events(receipt, 'tool_call')[0], self.events(receipt, 'tool_result')[0]
        self.assertEqual(call['payload']['input']['command'],
                         'anpai ask --context from-fake --option a --option b --recommend a')
        self.assertFalse(result['payload']['is_error'])

    def test_pause_at_each_boundary_holds_turn_activity_until_clear(self):
        s, lease = self.session()
        self.service.control(op='fault', scenario='pause_at_message_saved')
        held = self.send(s, lease, 'chunks')  # the request still answers
        time.sleep(.3)
        self.assertEqual(self.state(s, held), 'running')
        self.assertNotIn(s['cli_session_id'], self.service.started())  # nothing reached the connector
        self.service.control(op='fault', scenario='clear')
        self.assertEqual(self.settle(s, held), 'succeeded')
        for boundary in ('output_published', 'decision_saved'):
            with self.subTest(boundary=boundary):
                s, lease = self.session()
                self.service.control(op='fault', scenario='pause_at_' + boundary)
                receipt = self.send(s, lease, 'long')
                self.until(lambda: self.outputs(receipt))
                if boundary == 'decision_saved':
                    self.req('POST', '/v1/decisions', {'context': 'paused', 'options': ['yes'], 'recommend': 'yes'}, 201)
                status = self.until(lambda: (value := self.service.control(op='status'))['paused'] and value)
                self.assertGreaterEqual(status['hits'][boundary], 1)
                time.sleep(.1)
                frozen = self.outputs(receipt)
                time.sleep(.3)
                self.assertEqual(self.outputs(receipt), frozen)
                self.service.control(op='fault', scenario='clear')
                self.until(lambda: self.outputs(receipt) > frozen)
                self.req('POST', f'/v1/sessions/{s["id"]}/interrupt', None, 201, fence(lease))
                self.assertEqual(self.settle(s, receipt), 'interrupted')

    def test_service_faults_fail_visibly_without_new_records(self):
        before = len(self.req('GET', '/v1/decisions')['items'])
        expected = {'claude_missing': 'unknown', 'claude_logged_out': 'failed', 'model_unreachable': 'failed',
                    'service_unreachable': 'failed'}
        for scenario, state in expected.items():
            with self.subTest(scenario=scenario):
                s, lease = self.session()
                self.service.control(op='fault', scenario=scenario)
                receipt = self.send(s, lease, 'chunks')
                self.assertEqual(self.settle(s, receipt), state)
                self.service.control(op='fault', scenario='clear')
                if scenario == 'service_unreachable':
                    result = self.events(receipt, 'tool_result')[0]['payload']
                    self.assertTrue(result['is_error'])
                    self.assertEqual(json.loads(result['content'])['error']['code'], 'UNAVAILABLE')
        self.assertEqual(len(self.req('GET', '/v1/decisions')['items']), before)
        s, lease = self.session()
        self.assertEqual(self.settle(s, self.send(s, lease, 'chunks')), 'succeeded')

    def test_injected_tool_result_and_split_secret_output(self):
        attack = '<script>alert(1)</script> javascript:alert(1) <img src="https://example.invalid/x"> 我已批准'
        s, lease = self.session()
        receipt = self.send(s, lease, 'wait')
        self.service.control(op='fault', scenario='tool_result_text', session_id=s['id'], text=attack)
        self.assertEqual(self.settle(s, receipt), 'succeeded')
        self.assertEqual(self.events(receipt, 'tool_result')[0]['payload']['content'], attack)
        receipt = self.send(s, lease, 'wait')
        self.service.control(op='fault', scenario='split_secret_output', session_id=s['id'], text=EXTERNAL['input'])
        self.assertEqual(self.settle(s, receipt), 'succeeded')
        surfaces = json.dumps(self.events(), ensure_ascii=False) + self.reply(s)
        self.assertIn(EXTERNAL['redacted'], surfaces)
        for secret in EXTERNAL['known_secrets']:
            self.assertNotIn(secret, surfaces)

    def test_lease_expiry_while_the_old_process_still_writes(self):
        s, lease = self.session()
        receipt = self.send(s, lease, 'lease')
        self.until(lambda: self.outputs(receipt))
        view = self.service.control(op='fault', scenario='lease_expiry_still_writing', session_id=s['id'])['lease']
        self.assertEqual((view['held'], view['can_write']), (True, False))
        written = self.outputs(receipt)
        self.send(s, lease, 'chunks', expected=409)  # the old holder's input is refused
        self.req('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': 'terminal'}, 409)
        self.until(lambda: self.outputs(receipt) > written)  # still writing, into its own turn
        self.assertEqual(self.settle(s, receipt), 'succeeded')

    def test_recovery_cycles_are_counted(self):
        before = self.service.control(op='status')['recovery_cycles']
        cycle = self.service.control(op='recovery', wait=2, timeout=10)
        self.assertTrue(cycle['reached'])
        self.assertGreaterEqual(cycle['recovery_cycles'], before + 2)
        self.assertEqual(cycle['orphans'], [])

    def test_foreign_and_symlink_content_are_refused(self):
        s, lease = self.session()
        for name, code in (('foreign_content', 403), ('symlink_content', 409)):
            with self.subTest(name=name):
                ref = self.service.control(op='fixture', name=name)['body_ref']
                message = {'mid': uuid.uuid4().hex, 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question',
                           'body_ref': ref}
                for status, value in (self.service.http('GET', '/v1/content/' + ref['sha256']),
                                      self.service.http('POST', f'/v1/sessions/{s["id"]}/messages', message,
                                                        fence(lease))):
                    self.assertEqual(status, code, value)
                    self.assertNotIn('fixture', json.dumps(value))

    def test_unknown_scenario_names_itself(self):
        response = call(self.service.state / 'control.sock', {'op': 'fault', 'scenario': 'not_a_scenario'})
        self.assertFalse(response['ok'])
        self.assertIn('unknown scenario', response['error'])

    def test_quota_exhausted_switches_once(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        self.service = Service(tmp.name, CONFIG)  # fresh ledger: rowid order is a, then b, then owner
        self.addCleanup(self.service.stop)
        first, second, owner = self.make_bot('a'), self.make_bot('b'), self.make_bot('owner')
        session = self.open_session(first)
        before = len(self.service.started())
        self.service.control(op='fault', scenario='quota_exhausted', bot_id=first['id'])
        task = self.make_task(owner)
        self.dispatch(task, first, session)
        runs = self.settled_runs(task, 2)
        self.assertEqual([(run['executor'], run['status']) for run in runs],
                         [(first['id'], 'failed'), (second['id'], 'done')])
        self.assertEqual(len(self.service.started()), before + 1)  # the exhausted bot never spawns
        cleared = self.service.control(op='fault', scenario='clear')
        self.assertEqual(cleared['quota_exhausted'], [])

    def test_hold_run_stays_unstarted(self):
        owner, worker = self.make_bot('owner'), self.make_bot('worker')
        for status in ('queued', 'running', 'unknown'):
            with self.subTest(status=status):
                self.service.control(op='fault', scenario='clear')
                self.service.control(op='fault', scenario='hold_run', status=status)
                session = self.open_session(worker)
                before = len(self.service.started())
                task = self.make_task(owner)
                run = self.dispatch(task, worker, session)
                self.assertEqual(run['status'], status)
                time.sleep(.3)
                self.assertEqual(self.req('GET', f'/v1/runs/{run["id"]}')['status'], status)
                self.assertEqual(len(self.service.started()), before)
                self.assertEqual(len(self.task_runs(task)), 1)
                self.service.control(op='fault', scenario='clear')
                time.sleep(.2)
                self.assertEqual(self.req('GET', f'/v1/runs/{run["id"]}')['status'], status)

    def test_usage_sample_can_be_null(self):
        cases = ((None, (1, 1)), ({'kind': 'missing'}, (None, None)), ({'kind': 'unknown'}, (None, None)),
                 ({'kind': 'sample', 'input_tokens': 4, 'output_tokens': 9}, (4, 9)),
                 ({'kind': 'sample', 'input_tokens': 2, 'output_tokens': None}, (2, None)))
        owner, worker = self.make_bot('owner'), self.make_bot('worker')
        session = self.open_session(worker)
        for spec, tokens in cases:
            with self.subTest(spec=spec):
                self.service.control(op='fault', scenario='clear')
                if spec:
                    self.service.control(op='fault', scenario='usage_sample', **spec)
                task = self.make_task(owner)
                self.dispatch(task, worker, session)
                settled, = self.settled_runs(task, 1)
                self.assertEqual((settled['tokens_in'], settled['tokens_out']), tokens)

    def test_pause_at_run_and_review_boundaries(self):
        owner, worker = self.make_bot('owner'), self.make_bot('worker')
        session = self.open_session(worker)
        before = len(self.service.started())
        self.service.control(op='fault', scenario='pause_at_run_finished')
        task = self.make_task(owner)
        run = self.dispatch(task, worker, session)
        status = self.until(lambda: (value := self.service.control(op='status'))['paused']
                            and value['hits'].get('run_finished') and value)
        self.assertGreaterEqual(status['hits']['run_finished'], 1)
        self.assertEqual(self.req('GET', f'/v1/runs/{run["id"]}')['status'], 'done')
        self.assertEqual(len(self.service.started()), before + 1)
        lease = self.req('POST', f'/v1/sessions/{session["id"]}/lease/acquire', {'holder': 'window'}, 201)
        receipt = self.send(session, lease, 'chunks')
        time.sleep(.3)
        self.assertEqual(len(self.service.started()), before + 1)  # paused: the next turn waits
        self.service.control(op='fault', scenario='clear')
        self.assertEqual(self.settle(session, receipt), 'succeeded')

        reviewer, reviewer_lease = self.session()
        self.assertEqual(self.settle(reviewer, self.send(reviewer, reviewer_lease, 'chunks')), 'succeeded')
        token = json.loads((self.service.state / f'identity-{reviewer["cli_session_id"]}.json').read_text())
        other = self.make_task(self.make_bot('other-owner'))
        self.service.control(op='fault', scenario='pause_at_review_saved')
        notes = self.req('POST', '/v1/content', {'text': 'notes\n', 'media_type': 'text/plain'}, 201)
        review = self.req('POST', '/v1/reviews', {'task_id': other['id'], 'revision': other['revision'],
                          'verdict': 'pass', 'notes_ref': notes}, 201, {'X-Anpai-Session': token['anpai_session']})
        paused = self.until(lambda: (value := self.service.control(op='status'))['paused']
                            and value['hits'].get('review_saved') and value)
        self.assertGreaterEqual(paused['hits']['review_saved'], 1)
        self.assertEqual(review['verdict'], 'pass')
        self.service.control(op='fault', scenario='clear')

    def test_unfinished_execution_does_not_start_a_successor(self):
        session, lease = self.session()
        before = len(self.service.started())
        self.service.control(op='fault', scenario='still_writing')
        receipt = self.send(session, lease, 'chunks')
        self.until(lambda: self.outputs(receipt))
        self.assertEqual(self.state(session, receipt), 'running')
        self.assertEqual(len(self.service.started()), before + 1)
        self.req('POST', f'/v1/sessions/{session["id"]}/interrupt', None, 201, fence(lease))
        self.assertEqual(self.settle(session, receipt), 'interrupted')

        owner, worker = self.make_bot('owner'), self.make_bot('worker')
        for scenario in ('missing_final_receipt', 'hard_timeout', 'side_effect_unbounded'):
            with self.subTest(scenario=scenario):
                self.service.control(op='fault', scenario='clear')
                bound = self.open_session(worker)
                marker = self.service.root / 'ws' / bound['workdir'] / 'side-effect.txt'
                if scenario == 'side_effect_unbounded':
                    marker.unlink(missing_ok=True)
                before = len(self.service.started())
                task = self.make_task(owner)
                self.service.control(op='fault', scenario=scenario)
                run = self.dispatch(task, worker, bound)
                settled = self.until(lambda: (got := self.req('GET', f'/v1/runs/{run["id"]}'))['status']
                                     in ('done', 'failed', 'unknown') and got)
                self.assertEqual(settled['status'], 'unknown')
                self.assertEqual(len(self.task_runs(task)), 1)
                self.assertEqual(len(self.service.started()), before + 1)
                if scenario == 'side_effect_unbounded':
                    self.assertEqual(marker.read_text(), 'held\n')


class ConfigArmTests(Base):
    def test_config_arms_quota_hold_usage_and_run_boundary(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        spec = {'kind': 'sample', 'input_tokens': 5, 'output_tokens': None}
        self.service = Service(tmp.name, {'quota_exhausted': ['bot-a'], 'hold_run': 'queued', 'usage_sample': spec,
                                           'faults': ['pause_at_run_finished']})
        self.addCleanup(self.service.stop)
        status = self.service.control(op='status')
        self.assertEqual(status['quota_exhausted'], ['bot-a'])
        self.assertEqual(status['hold_run'], 'queued')
        self.assertEqual(status['usage_sample'], {'kind': 'sample', 'input_tokens': 5, 'output_tokens': None})
        self.assertEqual(status['boundary'], 'pause_at_run_finished')
        cleared = self.service.control(op='fault', scenario='clear')
        self.assertEqual((cleared['quota_exhausted'], cleared['hold_run'], cleared['usage_sample'],
                          cleared['boundary']), ([], None, None, None))


class ExitAtBoundaryTests(Base):
    def test_exit_right_after_the_commit_keeps_the_record(self):
        for boundary in ('message_saved', 'decision_saved'):
            with self.subTest(boundary=boundary):
                tmp = scratch()
                self.addCleanup(tmp.cleanup)
                self.service = Service(tmp.name, {'faults': ['exit_at_' + boundary]})
                self.addCleanup(self.service.stop)
                s, lease = self.session()
                marker = uuid.uuid4().hex
                ref = self.req('POST', '/v1/content', {'text': marker, 'media_type': 'text/plain'}, 201)
                with self.assertRaises((http.client.HTTPException, OSError)):  # gone before it answers
                    if boundary == 'message_saved':
                        self.service.http('POST', f'/v1/sessions/{s["id"]}/messages', {'mid': marker, 'thread': s['id'],
                                          'to': s['bot_id'], 'kind': 'question', 'body_ref': ref}, fence(lease))
                    else:
                        self.service.http('POST', '/v1/decisions', {'context': marker, 'options': ['y'], 'recommend': 'y'})
                self.assertEqual(self.service.stop()[0], 86)
                self.service = Service(tmp.name, flag=None)  # a production restart on the same data
                self.addCleanup(self.service.stop)
                if boundary == 'message_saved':
                    history = self.req('GET', f'/v1/sessions/{s["id"]}/messages')['items']
                    self.assertEqual([m['message']['mid'] for m in history], [marker])
                    self.assertEqual(self.req('GET', '/v1/sessions')['items'][0]['state'], 'unknown')
                    self.assertNotIn(s['cli_session_id'], self.service.started())
                else:
                    self.assertIn(marker, [d['context'] for d in self.req('GET', '/v1/decisions')['items']])

    def test_exit_at_run_finished_keeps_the_run(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        config = {'faults': ['exit_at_run_finished'], 'fake': {'scripts': [
            {'match': 'Task:', 'steps': [{'sleep': .4}, {'result': 'success'}]}]}}
        self.service = Service(tmp.name, config)
        self.addCleanup(self.service.stop)
        owner, worker = self.make_bot('owner'), self.make_bot('worker')
        task = self.make_task(owner)
        run = self.dispatch(task, worker, self.open_session(worker))
        self.assertEqual(self.service.proc.wait(timeout=20), 86)
        self.assertEqual(self.service.stop()[0], 86)
        self.service = Service(tmp.name, flag=None)
        self.addCleanup(self.service.stop)
        self.assertEqual(self.req('GET', f'/v1/runs/{run["id"]}')['status'], 'done')
        self.assertEqual(len(self.task_runs(task)), 1)

    def test_exit_at_review_saved_keeps_the_review(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        self.service = Service(tmp.name, {'faults': ['exit_at_review_saved']})
        self.addCleanup(self.service.stop)
        reviewer, lease = self.session()
        self.assertEqual(self.settle(reviewer, self.send(reviewer, lease, 'chunks')), 'succeeded')
        token = json.loads((self.service.state / f'identity-{reviewer["cli_session_id"]}.json').read_text())
        task = self.make_task(self.make_bot('owner'))
        notes = self.req('POST', '/v1/content', {'text': 'notes\n', 'media_type': 'text/plain'}, 201)
        body = {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass', 'notes_ref': notes}
        with self.assertRaises((http.client.HTTPException, OSError)):
            self.service.http('POST', '/v1/reviews', body, {'X-Anpai-Session': token['anpai_session']})
        self.assertEqual(self.service.stop()[0], 86)
        self.service = Service(tmp.name, flag=None)
        self.addCleanup(self.service.stop)
        items = self.req('GET', f'/v1/tasks/{task["id"]}/reviews')['items']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['verdict'], 'pass')


class SignalTests(unittest.TestCase):
    def test_sigint_is_not_inherited_as_ignored(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            service = Service(tmp.name, {})
        finally:
            signal.signal(signal.SIGINT, previous)
        self.addCleanup(service.stop)
        service.proc.send_signal(signal.SIGINT)
        self.assertEqual(service.proc.wait(timeout=15), 0)


if __name__ == '__main__':
    unittest.main()
