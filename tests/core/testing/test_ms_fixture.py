"""MS-only test socket: real inputs/observations and closed production surface."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_test_mode import Base, BOT, Service, scratch
from core.testing.control import call


CONFIG = {'ms': {'fake_external_only': True}, 'recovery_interval': .1, 'fake': {'scripts': [
    {'match': 'MS_HOLD', 'steps': [{'wait': True}]},
], 'default': {'steps': [{'text': 'fixture\n'}, {'result': 'success'}]}}}


class SafeCLI:
    def isolate_cli(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        bindir = Path(tmp.name) / 'bin'
        bindir.mkdir()
        for name in ('claude', 'codex', 'grok', 'kimi'):
            stub = bindir / name
            stub.write_text('#!/bin/sh\nprintf "synthetic fixture\\n"\n', encoding='utf-8')
            stub.chmod(0o700)
        old = os.environ.get('PATH')
        def restore():
            if old is None:
                os.environ.pop('PATH', None)
            else:
                os.environ['PATH'] = old
        self.addCleanup(restore)
        os.environ['PATH'] = str(bindir) + os.pathsep + os.defpath
        from core.connectors.wiring import _command
        for name, directory in (('claude', '.local/bin'), ('codex', '.local/bin'),
                                ('grok', '.grok/bin'), ('kimi', '.kimi-code/bin')):
            self.assertEqual(_command(name, directory), (str(bindir / name),))


class MSFixtureTests(SafeCLI, Base):
    def setUp(self):
        self.isolate_cli()
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        self.service = Service(tmp.name, CONFIG)
        self.addCleanup(self.service.stop)

    def ms(self, cmd, **fields):
        return self.service.control(op='ms', cmd=cmd, **fields)

    def denied(self, cmd, **fields):
        result = call(self.service.state / 'control.sock', {'op': 'ms', 'cmd': cmd, **fields})
        self.assertFalse(result['ok'], result)
        self.assertIn('未实现入口', result['error'])
        return result

    def test_missing_product_entries_never_fake_success(self):
        for boundary, scope in (('inbox_before_start', {'source_id': 'synthetic'}),
                                ('inbox_input_started', {'source_id': 'synthetic'}),
                                ('handoff_inbox_committed', {'run_id': 'synthetic'})):
            with self.subTest(boundary=boundary):
                self.denied('fault', action='arm', boundary=boundary, **scope)
        self.assertEqual(self.ms('fault', action='status')['hits'], {})
        for command in ('decision_clock', 'supervisor_capability', 'tools', 'outcome', 'lease_provenance'):
            with self.subTest(command=command):
                self.denied(command)
        self.denied('proof', use='issue_inbox_resume')
        self.denied('proof', use='issue_run_resolution')

    def test_proof_uses_real_authority_and_http_consumption(self):
        decision = self.req('POST', '/v1/decisions', {'context': 'fixture', 'options': ['a', 'b'],
                                                      'recommend': 'a'}, 201)
        issued = self.ms('proof', use='issue', decision_id=decision['id'], answer='b')
        self.assertEqual(len(issued['proof']), 64)
        answered = self.req('POST', '/v1/decisions/' + decision['id'] + '/answer',
                            {'answer': 'b', 'proof': issued['proof']}, 201)
        self.assertEqual((answered['state'], answered['answer'], answered['answered_via']),
                         ('answered', 'b', 'mac_signed'))
        status, _ = self.service.http('POST', '/v1/decisions/' + decision['id'] + '/answer',
                                      {'answer': 'b', 'proof': issued['proof']})
        self.assertIn(status, (403, 409))

    def test_observes_real_launch_and_consumed_usage(self):
        session, lease = self.session()
        receipt = self.send(session, lease, 'MS_HOLD')
        turn_id = receipt['turn']['id']
        self.until(lambda: self.service.started())
        launch = self.until(lambda: self.ms('launches', turn_id=turn_id)['items'])
        self.assertEqual(len(launch), 1)
        self.assertEqual((launch[0]['session_id'], launch[0]['bot_id'], launch[0]['message_id']),
                         (session['id'], session['bot_id'], receipt['message']['mid']))
        self.assertEqual(launch[0]['input_text'], 'MS_HOLD')
        self.assertIsNone(launch[0]['brief_sha256'])
        self.assertIsNone(launch[0]['ended_seq'])
        payload = {'result': 'synthetic', 'usage': {'basis': 'cumulative', 'input_tokens': 100,
                                                  'output_tokens': 40, 'cached_input_tokens': 20}}
        self.assertTrue(self.ms('result_input', session_id=session['id'], payload=payload)['accepted'])
        self.assertEqual(self.settle(session, receipt), 'succeeded')
        done = self.until(lambda: (items if (items := self.ms('launches', turn_id=turn_id)['items'])
                                   and items[0]['ended_seq'] else None))[0]
        self.assertGreater(done['ended_seq'], done['started_seq'])
        audit = [json.loads(line) for line in (self.service.state / 'audit.jsonl').read_text().splitlines()]
        self.assertEqual(audit[done['started_seq'] - 1]['event'], 'start')
        self.assertEqual(audit[done['ended_seq'] - 1]['event'], 'ms_stopped')
        taken = [event for event in audit if event.get('event') == 'inject']
        self.assertEqual(len(taken), 1)
        self.assertEqual(len(taken[0]['inject_id']), 32)
        with sqlite3.connect((self.service.data / 'ledger.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
            usage = [json.loads(r[0]) for r in db.execute(
                "SELECT payload FROM turn_events WHERE turn_id=? AND kind='usage' AND late=0", (turn_id,))]
        self.assertEqual(len(usage), 1)
        self.assertEqual((usage[0]['input_tokens'], usage[0]['output_tokens']), (100, 40))
        self.assertNotIn('basis', usage[0])
        self.assertNotIn('cached_input_tokens', usage[0])
        self.assertEqual(self.ms('launches', session_id='not-this-session')['items'], [])

    def test_launch_evidence_and_order_survive_service_restart(self):
        session, lease = self.session()
        receipt = self.send(session, lease, 'first run')
        self.assertEqual(self.settle(session, receipt), 'succeeded')
        first_id = receipt['turn']['id']
        first = self.until(lambda: (items if (items := self.ms('launches', turn_id=first_id)['items'])
                                    and items[0]['ended_seq'] else None))[0]
        root = self.service.root
        self.service.stop()
        self.service = Service(root, CONFIG)
        self.addCleanup(self.service.stop)
        self.assertEqual(self.ms('launches', turn_id=first_id)['items'], [first])
        other, other_lease = self.session()
        second = self.send(other, other_lease, 'second run')
        self.assertEqual(self.settle(other, second), 'succeeded')
        later = self.until(lambda: self.ms('launches', turn_id=second['turn']['id'])['items'])[0]
        self.assertLess(first['ended_seq'], later['started_seq'])

    def test_process_fault_hits_only_an_actual_run(self):
        owner = self.make_bot('supervisor')
        worker = self.make_bot('worker')
        task = self.req('POST', '/v1/tasks', {'title': 'MS_HOLD run', 'owner_bot': owner['id'], 'change': True}, 201)
        session = self.open_session(worker)
        self.assertTrue(self.ms('run_fault', mode='startup_identity_unavailable')['armed'])
        run = self.dispatch(task, worker, session)
        observed = self.until(lambda: self.ms('run_fault', action='hits')['run_ids'])
        self.assertEqual(observed, [run['id']])
        self.until(lambda: self.service.started())
        self.assertTrue(self.ms('result_input', session_id=session['id'], payload={})['accepted'])
        settled = self.settled_runs(task, 1)
        # The injection is not an invented unknown outcome. Existing product code
        # ignores the failure of record_process and performs real settlement.
        self.assertEqual(settled[0]['status'], 'done')
        self.ms('run_fault', action='clear')

    def test_candidate_fault_only_hits_dispatch_and_clears_each_arm(self):
        owner = self.make_bot('supervisor')
        target = self.make_bot('worker')
        worker = self.make_bot('worker')
        task = self.make_task(owner)
        session = self.open_session(worker)
        self.ms('candidate_fault', bot_id=target['id'], reason='unavailable_definition')
        self.assertEqual(self.req('GET', '/v1/bots/' + target['id'])['id'], target['id'])
        self.assertEqual(self.ms('candidate_fault', action='status')['hits'], [])
        spec = worker['executors'][0]
        status, _ = self.service.http('POST', '/v1/runs', {
            'task_id': task['id'], 'executor': worker['id'], 'model': spec['model'], 'effort': spec['effort'],
            'session_id': session['id'], 'bot_version': worker['version'], 'task_revision': task['revision']})
        self.assertGreaterEqual(status, 400)
        self.assertEqual(self.ms('candidate_fault', action='status')['hits'], [target['id']])
        self.ms('candidate_fault', bot_id=target['id'], reason='unavailable_definition')
        self.assertEqual(self.ms('candidate_fault', action='status')['hits'], [])
        self.ms('candidate_fault', action='clear')
        self.assertEqual(self.req('GET', '/v1/bots/' + target['id'])['id'], target['id'])

    def test_observation_write_failure_does_not_stop_the_product(self):
        session, lease = self.session()
        self.ms('observation_fault', action='arm')
        receipt = self.send(session, lease, 'observation fault')
        self.assertEqual(self.settle(session, receipt), 'succeeded')
        result = call(self.service.state / 'control.sock', {'op': 'ms', 'cmd': 'launches',
                                                              'turn_id': receipt['turn']['id']})
        self.assertFalse(result['ok'])
        self.assertIn('observation failed', result['error'])

    def test_child_process_attempt_leaves_end_unconfirmed(self):
        session, lease = self.session()
        receipt = self.send(session, lease, 'MS_HOLD')
        self.until(lambda: self.service.started())
        self.service.control(op='fault', scenario='inject', session_id=session['id'], steps=[
            {'run': [sys.executable, '-I', '-B', '-c', 'pass']}, {'result': 'success'}, {'exit': 0}])
        self.assertEqual(self.settle(session, receipt), 'succeeded')
        self.until(lambda: any(json.loads(line).get('event') == 'ms_child_process_attempt'
                               for line in (self.service.state / 'audit.jsonl').read_text().splitlines()))
        time.sleep(.2)
        launches = self.ms('launches', turn_id=receipt['turn']['id'])['items']
        self.assertEqual(len(launches), 1)
        self.assertIsNone(launches[0]['ended_seq'])

    def test_unreadable_launch_record_is_not_zero_launches(self):
        session, lease = self.session()
        receipt = self.send(session, lease, 'ordinary synthetic turn')
        self.assertEqual(self.settle(session, receipt), 'succeeded')
        self.until(lambda: self.ms('launches', turn_id=receipt['turn']['id'])['items'])
        records = list(self.service.state.glob('ms-launch-*.json'))
        self.assertEqual(len(records), 1)
        records[0].write_text('{incomplete', encoding='utf-8')
        result = call(self.service.state / 'control.sock', {'op': 'ms', 'cmd': 'launches'})
        self.assertFalse(result['ok'])
        self.assertIn('unreadable', result['error'])

    def test_child_audit_failure_does_not_block_child_or_prove_stop(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        code = ("from pathlib import Path\nimport time\n"
                "Path('child-started').write_text('ok')\n"
                "while not Path('child-release').exists(): time.sleep(.01)\n")
        config = {**CONFIG, 'fake': {'scripts': [{'match': 'MS_CHILD', 'steps': [
            {'sleep': .5}, {'run': [sys.executable, '-I', '-B', '-c', code]},
            {'result': 'success'}, {'exit': 0}]}]}}
        self.service = Service(tmp.name, config)
        self.addCleanup(self.service.stop)
        session, lease = self.session()
        receipt = self.send(session, lease, 'MS_CHILD')
        self.until(lambda: self.service.started())
        audit = self.service.state / 'audit.jsonl'
        self.addCleanup(lambda: audit.chmod(0o600) if audit.exists() else None)
        audit.chmod(0o400)
        work = self.service.root / 'ws/m1'
        self.until(lambda: (work / 'child-started').exists())
        audit.chmod(0o600)
        (work / 'child-release').write_text('release', encoding='utf-8')
        self.assertEqual(self.settle(session, receipt), 'succeeded')
        time.sleep(.2)
        actual = self.ms('launches', turn_id=receipt['turn']['id'])['items']
        self.assertEqual(len(actual), 1)
        self.assertIsNone(actual[0]['ended_seq'])

    def test_external_event_still_runs_when_observation_fails(self):
        limits = {'bot': {'tokens': 100, 'runs': 10}, 'source': {'wakeups': 10},
                  'thread': {'turns': 10, 'hops': 8}, 'global': {'tokens': 100, 'runs': 10, 'wakeups': 10}}
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        self.service = Service(tmp.name, {**CONFIG, 'm3_triage': {
            'category': 'notice', 'urgency': 'normal', 'summary': 'synthetic'}}, m3={'limits': limits})
        self.addCleanup(self.service.stop)
        bot = {**BOT, 'listen': {'version': 1, 'rules': [
            {'match': {'source': 'synthetic'}, 'route': 'wake'}]}}
        self.req('POST', '/v1/bots', bot, 201)
        self.ms('observation_fault', action='arm')
        ref = self.req('POST', '/v1/content', {'text': 'synthetic event', 'media_type': 'text/plain'}, 201)
        event = self.req('POST', '/v1/events', {'source': 'synthetic', 'sender_id': 'synthetic',
                         'dedupe_key': 'one', 'raw_ref': ref}, 201)
        actions = self.until(lambda: self.req('GET', '/v1/action-invocations?event_id=' + event['id'])['items'])
        self.assertEqual(len(actions), 1)
        status = self.service.control(op='status')
        self.assertEqual(len(status['external_inputs']), 1)
        response = call(self.service.state / 'control.sock', {'op': 'ms', 'cmd': 'launches',
                                                              'event_id': event['id']})
        self.assertFalse(response['ok'])
        self.assertIn('observation failed', response['error'])

    def test_ms_opt_in_refuses_real_external_connector(self):
        limits = {'bot': {'tokens': 100, 'runs': 10}, 'source': {'wakeups': 10},
                  'thread': {'turns': 10, 'hops': 8}, 'global': {'tokens': 100, 'runs': 10, 'wakeups': 10}}
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        self.service = Service(tmp.name, {**CONFIG, 'm3_triage': {
            'category': 'notice', 'urgency': 'normal', 'summary': 'synthetic'}}, m3={'limits': limits})
        self.addCleanup(self.service.stop)
        bot = {**BOT, 'executors': [{'cli': 'claude-code', 'model': 'fixture', 'effort': 'low'}],
               'listen': {'version': 1, 'rules': [{'match': {'source': 'synthetic'}, 'route': 'wake'}]}}
        self.req('POST', '/v1/bots', bot, 201)
        ref = self.req('POST', '/v1/content', {'text': 'synthetic event', 'media_type': 'text/plain'}, 201)
        event = self.req('POST', '/v1/events', {'source': 'synthetic', 'sender_id': 'synthetic',
                         'dedupe_key': 'one', 'raw_ref': ref}, 201)
        def listed():
            items = self.req('GET', '/v1/events')['items']
            return next((item for item in items if item['id'] == event['id'] and item['route']), None)
        current = self.until(listed)
        self.assertEqual((current['route'], current['processing']['status']), ('list', 'limited'))
        self.assertEqual(self.req('GET', '/v1/sessions')['items'], [])


class MSProjectionTests(SafeCLI, unittest.TestCase):
    def test_two_real_fake_starts_for_one_turn_remain_two(self):
        self.isolate_cli()
        from types import SimpleNamespace
        from core.testing.msfix import MS
        from core.testing.fake_claude import write_private
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)
        write_private(state / 'fake.json', json.dumps({'scripts': [], 'default': {
            'name': 'synthetic', 'steps': [{'result': 'success'}, {'exit': 0}], 'on_interrupt': []}}))
        observer = MS(SimpleNamespace(state=state))
        turn = 'same-synthetic-turn'
        text = 'synthetic prompt'
        observations = [uuid.uuid4().hex, uuid.uuid4().hex]
        for observation_id in observations:
            self.assertTrue(observer.save_record({'observation_id': observation_id, 'session_id': 's',
                'turn_id': turn, 'event_id': None, 'bot_id': 'b', 'bot_version': 1,
                'message_id': 'm', 'input_text': text, 'brief_sha256': None,
                '_hash': hashlib.sha256(text.encode()).hexdigest(), '_status': 'spawned'}))
        fake = Path(__file__).resolve().parents[3] / 'core/testing/fake_claude.py'
        for observation_id in (*observations, observations[0]):
            env = {**os.environ, 'ANPAI_MS_TURN_ID': turn, 'ANPAI_MS_OBSERVATION_ID': observation_id}
            done = subprocess.run([sys.executable, '-I', '-B', str(fake), '--state', str(state),
                                   '--session-id', 'synthetic-native'], input=json.dumps({'message': {'content': text}}),
                                  text=True, capture_output=True, env=env, timeout=10)
            self.assertEqual(done.returncode, 0)
        actual = observer.launches({'turn_id': turn})['items']
        self.assertEqual(len(actual), 3)
        self.assertEqual(len({item['started_seq'] for item in actual}), 3)
        self.assertTrue(all(item['ended_seq'] is None for item in actual))

    def test_missing_process_never_counts_as_run_fault_hit(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from core.testing.msfix import MS
        from core.connectors import service
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        mode = SimpleNamespace(state=Path(tmp.name), backend=object())
        observer = MS(mode)
        with patch.object(service, 'record_process', return_value='delegated'):
            observer.run_fault({'mode': 'startup_identity_unavailable'})
            self.assertEqual(service.record_process(SimpleNamespace(), 'synthetic-run', None), 'delegated')
            self.assertEqual(observer.run_fault({'action': 'hits'})['run_ids'], [])


class MSProductionIsolationTests(SafeCLI, Base):
    def test_no_production_http_or_control_surface(self):
        self.isolate_cli()
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        self.service = Service(tmp.name, config=None, flag=None)
        self.addCleanup(self.service.stop)
        status, _ = self.service.http('POST', '/v1/test/ms', {'op': 'ms', 'cmd': 'launches'})
        self.assertEqual(status, 404)
        self.assertFalse(self.service.state.exists())
        self.assertFalse((self.service.data / 'run/test/control.sock').exists())


if __name__ == '__main__':
    unittest.main()
