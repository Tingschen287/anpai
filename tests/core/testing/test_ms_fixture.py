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
        (self.service.root / 'ws' / BOT['brief']).write_text('Synthetic job brief', encoding='utf-8')

    def ms(self, cmd, **fields):
        return self.service.control(op='ms', cmd=cmd, **fields)

    def test_lease_fixture_does_not_find_a_missing_run(self):
        self.assertEqual(self.ms('fault', action='status')['hits'], {})
        self.assertIsNone(self.ms('lease_provenance', run_id='no-such-run')['item'])

    def test_resolution_fixture_does_not_sign_a_missing_run(self):
        result = call(self.service.state / 'control.sock', {
            'op': 'ms', 'cmd': 'proof', 'use': 'issue_run_resolution',
            'run_id': 'missing-run', 'view_id': '0' * 64, 'choice': 'keep_unknown', 'note': 'synthetic',
        })
        self.assertEqual(result, {'ok': False, 'error': 'ProofError: FORBIDDEN'})

    def ask(self, session, lease, marker):
        turn = self.send(session, lease, 'MS_HOLD')
        self.until(lambda: session['cli_session_id'] in self.service.started())
        self.service.control(op='fault', scenario='inject', session_id=session['id'], steps=[
            {'run': ['anpai', 'ask', '--context', marker, '--option', 'a', '--option', 'b', '--recommend', 'a']},
            {'result': 'success'}, {'exit': 0}])
        self.assertEqual(self.settle(session, turn), 'succeeded')
        decisions = self.req('GET', '/v1/decisions')['items']
        found = [item for item in decisions if item['context'] == marker]
        self.assertEqual(len(found), 1)
        return found[0]

    def answer(self, decision):
        signed = self.ms('proof', use='issue', decision_id=decision['id'], answer='b')['proof']
        return self.req('POST', '/v1/decisions/' + decision['id'] + '/answer',
                        {'answer': 'b', 'proof': signed}, 201)

    def item(self, bot_id, source_id):
        items = self.req('GET', '/v1/inbox/' + bot_id + '/items')['items']
        return next((item for item in items if item['source_id'] == source_id), None)

    def held_boundary(self, boundary, source):
        self.ms('fault', action='arm', boundary=boundary, source_id=source)

    def until_boundary(self, boundary):
        self.until(lambda: self.ms('fault', action='status')['hits'].get(boundary))

    def background_run(self):
        owner, worker = self.make_bot('supervisor'), self.make_bot('worker')
        supervisor, target = self.open_session(owner), self.open_session(worker)
        lease = self.req('POST', '/v1/sessions/' + supervisor['id'] + '/lease/acquire', {'holder': 'window'}, 201)
        supervisor_turn = self.send(supervisor, lease, 'MS_HOLD')
        self.until(lambda: supervisor['cli_session_id'] in self.service.started())
        identity = self.until(lambda: (path if (path := self.service.state /
            ('identity-' + supervisor['cli_session_id'] + '.json')).exists() else None))
        token = json.loads(identity.read_text())['anpai_session']
        headers = {'X-Anpai-Session': token}
        task = self.req('POST', '/v1/tasks', {'title': 'MS_HOLD worker', 'owner_bot': owner['id'], 'change': True},
                        201, headers)
        spec = worker['executors'][0]
        run = self.req('POST', '/v1/runs', {'task_id': task['id'], 'executor': worker['id'],
            'model': spec['model'], 'effort': spec['effort'], 'session_id': target['id'],
            'bot_version': worker['version'], 'task_revision': task['revision']}, 201, headers)
        self.until(lambda: target['cli_session_id'] in self.service.started())
        self.service.control(op='fault', scenario='inject', session_id=supervisor['id'],
                             steps=[{'result': 'success'}, {'exit': 0}])
        self.assertEqual(self.settle(supervisor, supervisor_turn), 'succeeded')
        return owner, supervisor, target, run

    def test_before_start_fault_is_scoped_to_the_real_decision(self):
        first, first_lease = self.session()
        second, second_lease = self.session()
        q1 = self.ask(first, first_lease, 'scope-one')
        q2 = self.ask(second, second_lease, 'scope-two')
        boundary = 'inbox_before_start'
        self.held_boundary(boundary, q2['id'])
        self.answer(q1)
        self.until(lambda: (item if (item := self.item(first['bot_id'], q1['id']))
                            and item['state'] == 'delivered' else None))
        self.assertEqual(self.ms('fault', action='status')['hits'], {})
        self.answer(q2)
        self.until_boundary(boundary)
        waiting = self.item(second['bot_id'], q2['id'])
        self.assertIsNotNone(waiting)
        self.assertIsNone(waiting['receipt_id'])
        self.ms('fault', action='clear')
        self.until(lambda: (item if (item := self.item(second['bot_id'], q2['id']))
                            and item['state'] == 'delivered' else None))

    def test_input_started_fault_uses_the_real_source(self):
        first, first_lease = self.session()
        second, second_lease = self.session()
        q1 = self.ask(first, first_lease, 'input-other')
        q2 = self.ask(second, second_lease, 'input-target')
        boundary = 'inbox_input_started'
        self.held_boundary(boundary, q2['id'])
        self.answer(q1)
        self.until(lambda: (item if (item := self.item(first['bot_id'], q1['id']))
                            and item['state'] == 'delivered' else None))
        self.assertEqual(self.ms('fault', action='status')['hits'], {})
        self.answer(q2)
        self.until_boundary(boundary)
        self.assertEqual(self.service.started().count(second['cli_session_id']), 2)
        self.assertIsNone(self.item(second['bot_id'], q2['id'])['receipt_id'])
        self.ms('fault', action='clear')
        self.until(lambda: (item if (item := self.item(second['bot_id'], q2['id']))
                            and item['state'] == 'delivered' else None))

    def test_handoff_boundary_allows_http_ledger_reads(self):
        owner1, supervisor1, worker1, run1 = self.background_run()
        owner2, supervisor2, worker2, run2 = self.background_run()
        boundary = 'handoff_inbox_committed'
        self.ms('fault', action='arm', boundary=boundary, run_id=run2['id'])
        self.service.control(op='fault', scenario='inject', session_id=worker1['id'], steps=[
            {'text': 'unrelated handoff\n'}, {'result': 'success'}, {'exit': 0}])
        self.until(lambda: self.req('GET', '/v1/runs/' + run1['id'])['status'] == 'done')
        self.until(lambda: any(item['state'] == 'delivered' for item in
                               self.req('GET', '/v1/inbox/' + owner1['id'] + '/items')['items']))
        self.assertEqual(self.ms('fault', action='status')['hits'], {})
        self.service.control(op='fault', scenario='inject', session_id=worker2['id'], steps=[
            {'text': 'target handoff\n'}, {'result': 'success'}, {'exit': 0}])
        self.until_boundary(boundary)
        page = self.req('GET', '/v1/inbox/' + owner2['id'] + '/items')
        pending = [item for item in page['items'] if item['source_kind'] == 'handoff']
        self.assertEqual(len(pending), 1)
        self.assertIsNone(pending[0]['receipt_id'])
        self.ms('fault', action='clear')
        self.until(lambda: (item if (item := self.item(owner2['id'], pending[0]['source_id']))
                            and item['state'] == 'delivered' else None))

    def assert_unrelated_dispatch_completes(self):
        self.assertFalse(self.service.control(op='status')['paused'])
        owner, supervisor, worker, run = self.background_run()
        self.assertTrue(self.ms('result_input', session_id=worker['id'], payload={})['accepted'])
        self.until(lambda: self.req('GET', '/v1/runs/' + run['id'])['status'] == 'done')
        outcome = self.until(lambda: self.ms('outcome', run_id=run['id'])['item'])
        self.assertEqual(outcome['kind'], 'silent')

    def test_before_start_gate_does_not_block_unrelated_dispatch(self):
        session, lease = self.session()
        decision = self.ask(session, lease, 'concurrent-before')
        self.held_boundary('inbox_before_start', decision['id'])
        self.answer(decision)
        self.until_boundary('inbox_before_start')
        self.assert_unrelated_dispatch_completes()
        self.assertIsNone(self.item(session['bot_id'], decision['id'])['receipt_id'])
        self.ms('fault', action='clear')
        self.until(lambda: (item if (item := self.item(session['bot_id'], decision['id']))
                            and item['state'] == 'delivered' else None))

    def test_input_started_gate_does_not_block_unrelated_dispatch(self):
        session, lease = self.session()
        decision = self.ask(session, lease, 'concurrent-input')
        self.held_boundary('inbox_input_started', decision['id'])
        self.answer(decision)
        self.until_boundary('inbox_input_started')
        self.assert_unrelated_dispatch_completes()
        self.assertIsNone(self.item(session['bot_id'], decision['id'])['receipt_id'])
        self.ms('fault', action='clear')
        self.until(lambda: (item if (item := self.item(session['bot_id'], decision['id']))
                            and item['state'] == 'delivered' else None))

    def test_handoff_gate_does_not_block_unrelated_dispatch(self):
        owner, supervisor, worker, run = self.background_run()
        boundary = 'handoff_inbox_committed'
        self.ms('fault', action='arm', boundary=boundary, run_id=run['id'])
        self.service.control(op='fault', scenario='inject', session_id=worker['id'], steps=[
            {'text': 'target handoff\n'}, {'result': 'success'}, {'exit': 0}])
        self.until_boundary(boundary)
        self.assert_unrelated_dispatch_completes()
        pending = self.req('GET', '/v1/inbox/' + owner['id'] + '/items')['items']
        self.assertEqual(len(pending), 1)
        self.assertIsNone(pending[0]['receipt_id'])
        self.ms('fault', action='clear')
        self.until(lambda: (item if (item := self.item(owner['id'], pending[0]['source_id']))
                            and item['state'] == 'delivered' else None))

    def test_same_handoff_source_does_not_block_other_recipient(self):
        owner, supervisor, worker, run = self.background_run()
        boundary = 'handoff_inbox_committed'
        self.ms('fault', action='arm', boundary=boundary, run_id=run['id'])
        self.service.control(op='fault', scenario='inject', session_id=worker['id'], steps=[
            {'text': 'shared source\n'}, {'result': 'success'}, {'exit': 0}])
        self.until_boundary(boundary)
        first = self.req('GET', '/v1/inbox/' + owner['id'] + '/items')['items'][0]
        self.assertIsNone(first['receipt_id'])
        other = self.make_bot('supervisor')
        self.open_session(other)
        history = self.req('GET', '/v1/sessions/' + worker['id'] + '/messages')['items']
        original = next(item['message'] for item in history if item['message']['mid'] == first['source_id'])
        identity = self.until(lambda: (path if (path := self.service.state /
            ('identity-' + worker['cli_session_id'] + '.json')).exists() else None))
        headers = {'X-Anpai-Session': json.loads(identity.read_text())['anpai_session']}
        self.req('POST', '/v1/messages/' + first['source_id'] + '/forward', {
            'mid': uuid.uuid4().hex, 'thread': run['task_id'], 'to': other['id'],
            'kind': 'handoff', 'body_ref': original['body_ref']}, 201, headers)
        second = self.until(lambda: (item if (item := self.item(other['id'], first['source_id']))
                                    and item['state'] == 'delivered' else None))
        self.assertNotEqual(first['id'], second['id'])
        self.assertIsNone(self.item(owner['id'], first['source_id'])['receipt_id'])
        self.ms('fault', action='clear')
        self.until(lambda: (item if (item := self.item(owner['id'], first['source_id']))
                            and item['state'] == 'delivered' else None))

    def test_rearming_does_not_recapture_previously_released_worker(self):
        first, first_lease = self.session()
        second, second_lease = self.session()
        q1 = self.ask(first, first_lease, 'first-gate')
        q2 = self.ask(second, second_lease, 'second-gate')
        boundary = 'inbox_before_start'
        self.held_boundary(boundary, q1['id'])
        self.answer(q1)
        self.until_boundary(boundary)
        self.ms('fault', action='clear')
        self.held_boundary(boundary, q2['id'])
        self.until(lambda: (item if (item := self.item(first['bot_id'], q1['id']))
                            and item['state'] == 'delivered' else None))
        self.assertEqual(self.ms('fault', action='status')['hits'], {})
        self.answer(q2)
        self.until_boundary(boundary)
        self.ms('fault', action='clear')
        self.until(lambda: (item if (item := self.item(second['bot_id'], q2['id']))
                            and item['state'] == 'delivered' else None))

    def test_real_inbox_resume_proof_is_consumed(self):
        session, lease = self.session()
        decision = self.ask(session, lease, 'proof-recovery')
        self.held_boundary('inbox_before_start', decision['id'])
        self.answer(decision)
        self.until_boundary('inbox_before_start')
        self.service.proc.kill()
        self.service.proc.wait(timeout=10)
        self.service.stop()
        self.service = Service(self.service.root, CONFIG)
        self.addCleanup(self.service.stop)
        page = self.req('GET', '/v1/inbox/' + session['bot_id'] + '/items')
        recovery = page['recovery']
        self.assertEqual(recovery['state'], 'pending')
        route = '/v1/inbox/' + session['bot_id'] + '/resume'
        body = {'recovery_id': recovery['id'], 'confirm': True}
        self.req('POST', route, {**body, 'proof': '0' * 64}, 403)
        proof = self.ms('proof', use='issue_inbox_resume', bot_id=session['bot_id'],
                        recovery_id=recovery['id'], service_generation=recovery['service_generation'])['proof']
        confirmed = self.req('POST', route, {**body, 'proof': proof})
        self.assertEqual(confirmed['state'], 'confirmed')
        status, _ = self.service.http('POST', route, {**body, 'proof': proof})
        self.assertIn(status, (403, 409))

    def test_result_inputs_use_real_settlement_and_outcome(self):
        for payload, expected in (({}, 'silent'),
                                  ({'question': 'synthetic question', 'options': ['a', 'b']}, 'needs_decision'),
                                  ({'result': 'synthetic', 'usage': {'basis': 'cumulative',
                                    'input_tokens': 100, 'output_tokens': 40, 'cached_input_tokens': 20}}, 'result')):
            with self.subTest(kind=expected):
                owner, supervisor, worker, run = self.background_run()
                self.assertIsNone(self.ms('outcome', run_id=run['id'])['item'])
                self.assertTrue(self.ms('result_input', session_id=worker['id'], payload=payload)['accepted'])
                self.until(lambda: self.req('GET', '/v1/runs/' + run['id'])['status'] == 'done')
                item = self.until(lambda: self.ms('outcome', run_id=run['id'])['item'])
                self.assertEqual(item['kind'], expected)
                if expected == 'needs_decision':
                    decisions = self.req('GET', '/v1/decisions')['items']
                    self.assertTrue(any(d['id'] == item['decision_id'] and d['state'] == 'open' for d in decisions))
                elif expected == 'result':
                    self.assertTrue(item['handoff_mid'])
                else:
                    self.assertIsNone(item['handoff_mid'])
                    self.assertEqual(self.req('GET', '/v1/inbox/' + owner['id'] + '/items')['items'], [])

    def test_decision_clock_is_scoped_and_drives_real_expiry_without_rewriting_history(self):
        body = {'context': 'clock target', 'options': ['a', 'b'], 'recommend': 'a'}
        first = self.req('POST', '/v1/decisions', body, 201)
        other = self.req('POST', '/v1/decisions', {**body, 'context': 'clock other'}, 201)

        def origins():
            uri = (self.service.data / 'ledger.sqlite3').as_uri() + '?mode=ro'
            with sqlite3.connect(uri, uri=True) as db:
                return dict(db.execute("SELECT key,created_at FROM idempotency WHERE "
                                       "principal='@anpai-decisions' AND method='INTERNAL' "
                                       "AND path='/decisions/origin' AND key IN (?,?)",
                                       (first['id'], other['id'])))

        before = origins()
        self.assertEqual(set(before), {first['id'], other['id']})
        aged = self.ms('decision_clock', decision_id=first['id'], advance_seconds=301)
        self.assertGreater(aged['age_seconds'], 300)
        self.assertEqual(aged['state'], 'open')
        untouched = self.ms('decision_clock', decision_id=other['id'], advance_seconds=0)
        self.assertLess(untouched['age_seconds'], 30)
        self.assertEqual(origins(), before)
        expired = self.ms('decision_clock', decision_id=first['id'], advance_seconds=7 * 86400)
        self.assertEqual(expired['state'], 'expired')
        decisions = {item['id']: item for item in self.req('GET', '/v1/decisions')['items']}
        self.assertEqual(decisions[first['id']]['state'], 'expired')
        self.assertEqual(decisions[other['id']]['state'], 'open')
        self.assertEqual(origins(), before)
        for fields in ({'decision_id': 'missing', 'advance_seconds': 1},
                       {'decision_id': other['id'], 'advance_seconds': -1},
                       {'decision_id': other['id'], 'advance_seconds': True}):
            with self.subTest(fields=fields):
                result = call(self.service.state / 'control.sock', {'op': 'ms', 'cmd': 'decision_clock', **fields})
                self.assertFalse(result['ok'])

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
        self.assertTrue(all('native_id' in event for event in audit))
        self.assertEqual(audit[done['started_seq'] - 1]['event'], 'start')
        self.assertEqual(audit[done['ended_seq'] - 1]['event'], 'ms_stopped')
        self.assertEqual(audit[done['ended_seq'] - 1]['native_id'], session['cli_session_id'])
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
            write_private(state / 'ms-context-synthetic-native.json',
                          json.dumps({'turn_id': turn, 'observation_id': observation_id}))
            done = subprocess.run([sys.executable, '-I', '-B', str(fake), '--state', str(state),
                                   '--session-id', 'synthetic-native'], input=json.dumps({'message': {'content': text}}),
                                  text=True, capture_output=True, env=os.environ, timeout=10)
            self.assertEqual(done.returncode, 0)
        actual = observer.launches({'turn_id': turn})['items']
        self.assertEqual(len(actual), 3)
        self.assertEqual(len({item['started_seq'] for item in actual}), 3)
        self.assertTrue(all(item['ended_seq'] is None for item in actual))

    def test_handoff_gate_requires_committed_matching_item(self):
        import threading
        from types import SimpleNamespace
        from core.testing.msfix import MS
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript('CREATE TABLE runs(id TEXT, task_id TEXT, executor TEXT);'
                         'CREATE TABLE messages(mid TEXT, thread TEXT, "from" TEXT, "to" TEXT);'
                         'CREATE TABLE inbox_items(id TEXT, source_kind TEXT, source_id TEXT, recipient_bot_id TEXT);')
        store = SimpleNamespace(_conn=db, _lock=threading.RLock())
        ledger = SimpleNamespace(handoff=lambda *a: True, find=lambda *a: None)
        inbox = SimpleNamespace(_launch=lambda *a: None, receipt=lambda *a: None, ledger=ledger)
        backend = SimpleNamespace(store=store, inbox=inbox, connectors={})
        probe = SimpleNamespace(armed=None, reached=lambda name: None)
        mode = SimpleNamespace(state=Path(tmp.name), backend=backend, probe=probe,
                               config={'ms_fake_external_only': False})
        observer = MS(mode)
        observer.bind()
        observer.fault({'action': 'arm', 'boundary': 'handoff_inbox_committed', 'run_id': 'r'})
        scope = {'run_id': 'r', 'handoff_mid': 'm', 'item_id': 'i', 'recipient': 'b'}
        def insert():
            db.execute('INSERT INTO runs VALUES(?,?,?)', ('r', 't', 'w'))
            db.execute('INSERT INTO messages VALUES(?,?,?,?)', ('m', 't', 'w', 'b'))
            db.execute('INSERT INTO inbox_items VALUES(?,?,?,?)', ('i', 'handoff', 'm', 'b'))
        insert()
        self.assertTrue(db.in_transaction)
        observer.local.handoff_scope = scope
        with store._lock:
            probe.reached('handoff_inbox_committed')
        self.assertEqual(observer.fault({'action': 'status'})['hits'], {})
        db.rollback()
        insert()
        db.commit()
        observer.local.handoff_scope = scope
        with store._lock:
            probe.reached('handoff_inbox_committed')
        self.assertEqual(observer.fault({'action': 'status'})['hits'], {'handoff_inbox_committed': 1})
        self.assertEqual(observer.handoff_gate_item_id, 'i')
        observer.fault({'action': 'clear'})

    def test_test_mode_close_releases_gate(self):
        import threading
        from types import SimpleNamespace
        from core.testing import TestMode
        gate = threading.Event()
        waiter_finished = threading.Event()
        thread = threading.Thread(target=lambda: (gate.wait(), waiter_finished.set()), daemon=True)
        thread.start()
        mode = TestMode.__new__(TestMode)
        mode.ms = SimpleNamespace(release=gate)
        mode.server = None
        mode.close()
        self.assertTrue(waiter_finished.wait(2))
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())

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


class MSOptOutTests(SafeCLI, Base):
    def test_non_ms_test_mode_keeps_existing_audit_and_rejects_ms(self):
        self.isolate_cli()
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        config = {key: value for key, value in CONFIG.items() if key != 'ms'}
        self.service = Service(tmp.name, config)
        self.addCleanup(self.service.stop)
        session, lease = self.session()
        receipt = self.send(session, lease, 'ordinary synthetic turn')
        self.assertEqual(self.settle(session, receipt), 'succeeded')
        audit = [json.loads(line) for line in (self.service.state / 'audit.jsonl').read_text().splitlines()]
        self.assertTrue(audit)
        self.assertTrue(all('native_id' in item for item in audit))
        self.assertFalse(any(item['event'].startswith('ms_') for item in audit))
        self.assertFalse(list(self.service.state.glob('ms-launch-*.json')))
        response = call(self.service.state / 'control.sock', {'op': 'ms', 'cmd': 'launches'})
        self.assertFalse(response['ok'])
        self.assertIn('requires explicit', response['error'])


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
