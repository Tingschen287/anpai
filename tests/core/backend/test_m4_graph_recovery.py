"""Recovery tests against real controllers and isolated synthetic projects."""
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import graph_dispatch, graph_handoff
from core.backend import Backend, ledger
from core.backend.events import rows
from core.store import Store, StoreError
from core.testing import TestMode, load
from core.testing.m4_graph_ready import control, write
from core.testing.m4_graph_recovery import GraphRecovery
import test_m4_graph_dispatch as dispatch_tests
import test_m4_graph_handoff as handoff_tests
from core.testing import m4_graph_handoff as handoff_fixture

from core.testing.safe_temp import test_directory


def restart(case):
    case.backend.close()
    case.store.close()
    store = ledger(case.root / 'data')
    case.addCleanup(store.close)
    testmode = TestMode(load(case.root / 'test.json'))
    connectors = testmode.connectors(store, case.root / 'workspace', case.root / 'data')
    backend = Backend(store, case.root / 'data', connectors)
    case.addCleanup(backend.close)
    testmode.attach(backend)
    testmode.prepare()
    backend.start()
    case.backend, case.store, case.testmode = backend, store, testmode
    case.fixture.backend = backend
    if hasattr(case.fixture, 'store'):
        case.fixture.store = store
        case.fixture.testmode = testmode
    return backend, store


class StartRecoveryTests(unittest.TestCase):
    setUp = dispatch_tests.GraphDispatchTests.setUp
    dispatch = dispatch_tests.GraphDispatchTests.dispatch
    observation = dispatch_tests.GraphDispatchTests.observation

    def test_replay_after_completed_attempt_never_starts_another_attempt(self):
        case = self.cases['legal']
        root = self.fixture.projects[case['project']]
        original = graph_dispatch._controller

        def lose_reply(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'start':
                raise TimeoutError('synthetic lost reply')
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=lose_reply):
            self.assertEqual(self.dispatch('legal', 'old-request')[0], 409)
        node = control(root, 'read-node', 'build')['node']
        actor = next(e['actor']['id'] for e in node['status_history'] if e['event_type'] == 'node_started')
        write(root, '2.code/build.txt', 'Synthetic output\n')
        write(root, '4.eval/loops/build.md', 'Synthetic work performed\n')
        control(root, 'submit', 'build', '--actor', actor, '--summary', 'Synthetic manual handoff')
        write(root, '4.eval/reports/build-review.md', 'Synthetic review\n')
        control(root, 'review', 'build', '--decision', 'rework', '--reviewer', 'fixture-reviewer',
                '--route-class', 'balanced', '--model', 'fixture-model',
                '--report', '4.eval/reports/build-review.md', '--reason', 'Synthetic rework',
                '--blocker', 'Synthetic revision')
        status, response = self.dispatch('legal', 'old-request')
        node = control(root, 'read-node', 'build')['node']
        attempts = [e['attempt'] for e in node['status_history'] if e['event_type'] == 'node_started']
        print('old request after rework:', status, 'start attempts:', attempts, flush=True)
        self.assertEqual(attempts, [1])
        self.assertEqual(status, 409)
        report = self.backend.dispatch_ledger.blocks(case['task'], response['error']['request_id'], 0, 10)
        self.assertTrue(report['items'][0]['summary'])
        self.assertEqual(self.dispatch('legal', 'new-rework-request')[0], 201)
        node = control(root, 'read-node', 'build')['node']
        self.assertEqual([a['attempt'] for a in node['attempts']], [1, 2])

    def test_original_request_recovers_after_controller_outage(self):
        original = graph_dispatch._controller

        def lose_reply(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'start':
                raise TimeoutError('synthetic lost reply')
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=lose_reply):
            first, _ = self.dispatch('legal', 'outage-request')
        with patch.object(graph_dispatch, '_controller', side_effect=OSError('synthetic offline')):
            offline, blocked = self.dispatch('legal', 'outage-request')
        report = self.backend.dispatch_ledger.blocks(
            self.cases['legal']['task'], blocked['error']['request_id'], 0, 10)
        self.assertTrue(report['items'][0]['summary'])
        with patch.object(graph_dispatch, '_controller', wraps=original) as controller:
            recovered, _ = self.dispatch('legal', 'outage-request')
        observed = self.observation('legal')
        counts = tuple(len(observed[k]) for k in ('starts', 'runs', 'launches'))
        print('lost / offline / restored:', first, offline, recovered,
              'controller calls:', controller.call_count, 'starts/runs/launches:', counts, flush=True)
        self.assertEqual((first, offline, recovered), (409, 409, 201))
        self.assertGreater(controller.call_count, 0)
        self.assertEqual(counts, (1, 1, 1))

    def test_lost_start_reply_recovers_only_the_original_request(self):
        original = graph_dispatch._controller

        def lose_reply(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'start':
                raise TimeoutError('synthetic lost reply')
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=lose_reply):
            self.assertEqual(self.dispatch('legal', 'original-start')[0], 409)
        before = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(before[k]) for k in ('starts', 'runs', 'launches')), (1, 0, 0))
        self.assertEqual(self.dispatch('legal', 'unrelated-start')[0], 409)
        self.assertEqual(self.dispatch('legal', 'original-start')[0], 201)
        after = self.observation('legal')
        self.assertEqual(tuple(len(after[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
        self.assertEqual(after['starts'][0]['attempt'], after['runs'][0]['attempt'])
        self.assertEqual(after['starts'][0]['event_id'],
                         self.backend.dispatch_ledger.graph_run(after['runs'][0]['id'])['event_id'])

    def test_local_failure_after_start_can_retry_without_another_attempt(self):
        with patch.object(self.backend.run_stops, 'record_input', side_effect=RuntimeError('synthetic failure')):
            with self.assertRaises(RuntimeError):
                self.dispatch('legal', 'local-failure')
        before = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(before[k]) for k in ('starts', 'runs', 'launches')), (1, 0, 0))
        self.assertTrue(self.backend.dispatch_ledger.blocks(self.cases['legal']['task'], None, 0, 10)['items'])
        self.assertEqual(self.dispatch('legal', 'local-failure')[0], 201)
        after = self.observation('legal')
        self.assertEqual(tuple(len(after[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
        self.assertEqual(after['starts'][0]['attempt'], after['runs'][0]['attempt'])

    def test_unknown_start_stays_blocked_and_visible(self):
        case = self.cases['legal']
        root = self.fixture.projects[case['project']]
        control(root, 'start', case['node'], '--actor', 'foreign-worker', '--model', 'fixture-model')
        status, response = self.dispatch('legal', 'unknown-start')
        self.assertEqual(status, 409)
        block = self.backend.dispatch_ledger.blocks(case['task'], response['error']['request_id'], 0, 10)['items'][0]
        self.assertTrue(block['summary'].strip())
        self.assertTrue(block['next_action'].strip())
        observed = self.observation('legal')
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 0, 0))

    def test_unlinked_run_on_another_task_blocks_start_recovery(self):
        original = graph_dispatch._controller

        def lose_reply(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'start':
                raise TimeoutError('synthetic lost reply')
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=lose_reply):
            self.assertEqual(self.dispatch('legal', 'unlinked-run')[0], 409)
        case = self.cases['legal']
        task = self.store.get_task(case['task'])
        duplicate = self.fixture.call('post_tasks', {
            'title': 'Synthetic uncertain task', 'owner_bot': task['owner_bot'], 'change': False,
            'graph_ref': task['graph_ref']}, 'unlinked-task', case['headers'])
        _, listing = self.backend.handle('get_bots', {}, {}, None, {})
        worker = next(bot for bot in listing['items'] if bot['name'] == 'graph-worker')
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                    'unlinked-session')
        self.store.create_run('unlinked-synthetic-run', {
            'task_id': duplicate['id'], 'task_revision': duplicate['revision'], 'executor': worker['id'],
            'bot_version': worker['version'], 'session_id': session['id'], 'model': 'fixture-model',
            'effort': 'low'}, status='running', workspace=self.root / 'workspace')
        status, response = self.dispatch('legal', 'unlinked-run')
        self.assertEqual(status, 409)
        report = self.backend.dispatch_ledger.blocks(case['task'], response['error']['request_id'], 0, 10)
        self.assertTrue(report['items'][0]['summary'])
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 0, 0))

    def test_restart_preserves_block_when_supervisor_is_unknown(self):
        original = graph_dispatch._controller

        def lose_reply(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'start':
                raise TimeoutError('synthetic lost reply')
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=lose_reply):
            self.assertEqual(self.dispatch('legal', 'restart-start')[0], 409)
        backend, store = restart(self)
        with self.assertRaises(APIError) as denied:
            self.dispatch('legal', 'restart-start')
        self.assertEqual(denied.exception.status, 403)
        self.assertEqual(rows(store, 'SELECT id FROM runs'), [])
        self.assertTrue(backend.dispatch_ledger.blocks(self.cases['legal']['task'], None, 0, 10)['items'])
        self.assertEqual(control(self.fixture.projects[self.cases['legal']['project']],
                                 'read-node', 'build')['node']['status'], 'running')

    def test_unused_owner_run_request_recovers_after_service_restart(self):
        case = self.cases['legal']
        _, listing = self.backend.handle('get_bots', {}, {}, None, {})
        worker = next(bot for bot in listing['items'] if bot['name'] == 'graph-worker')
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                    'restart-worker')
        body = {'task_id': case['task'], 'task_revision': case['body']['task_revision'],
                'executor': worker['id'], 'bot_version': worker['version'], 'session_id': session['id'],
                'model': 'fixture-model', 'effort': 'low'}
        original = graph_dispatch._controller

        def lose_reply(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'start':
                raise TimeoutError('synthetic lost reply')
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=lose_reply):
            with self.assertRaises(APIError):
                self.backend.handle('post_runs', {}, {}, body, {'Idempotency-Key': 'restart-owner'})
        backend, store = restart(self)
        self.assertEqual(store.get_session(session['id'])['state'], 'unknown')
        with self.assertRaises(APIError):
            backend.handle('post_runs', {}, {}, body, {'Idempotency-Key': 'different-request'})
        status, run = backend.handle('post_runs', {}, {}, body, {'Idempotency-Key': 'restart-owner'})
        self.assertEqual(status, 201)
        self.assertNotEqual(run['session_id'], session['id'])
        self.assertEqual(store.get_session(session['id'])['state'], 'unknown')
        observed = self.observation('legal')
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
        self.assertEqual(observed['starts'][0]['attempt'], observed['runs'][0]['attempt'])

    def test_shared_resource_with_prior_turn_cannot_be_replaced_automatically(self):
        case = self.cases['legal']
        _, listing = self.backend.handle('get_bots', {}, {}, None, {})
        worker = next(bot for bot in listing['items'] if bot['name'] == 'graph-worker')
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                    'previously-used-worker')
        resource = self.store.lease_status(session['id'])['resource_id']
        self.store.create_session('shared-synthetic-session', worker['id'], 'fake', 'human', worker['studio'],
                                  bot_version=worker['version'], cli_session_id=session['cli_session_id'])
        self.store.link_session_resource('shared-synthetic-session', resource)
        self.store.create_turn('prior-synthetic-turn', 'shared-synthetic-session')
        self.store.transition_turn('prior-synthetic-turn', 'succeeded')
        body = {'task_id': case['task'], 'task_revision': case['body']['task_revision'],
                'executor': worker['id'], 'bot_version': worker['version'], 'session_id': session['id'],
                'model': 'fixture-model', 'effort': 'low'}
        original = graph_dispatch._controller

        def lose_reply(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'start':
                raise TimeoutError('synthetic lost reply')
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=lose_reply):
            with self.assertRaises(APIError):
                self.backend.handle('post_runs', {}, {}, body, {'Idempotency-Key': 'prior-turn'})
        backend, store = restart(self)
        with self.assertRaises(APIError):
            backend.handle('post_runs', {}, {}, body, {'Idempotency-Key': 'prior-turn'})
        self.assertEqual(store.get_session(session['id'])['state'], 'unknown')
        self.assertEqual(rows(store, 'SELECT id FROM runs'), [])


class HandoffRecoveryTests(unittest.TestCase):
    setUp = handoff_tests.GraphHandoffTests.setUp

    def test_lost_submit_reply_is_confirmed_without_rechecking(self):
        original = graph_dispatch._controller
        submissions = []

        def lose_reply(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'submit':
                submissions.append(result['event_id'])
                raise TimeoutError('synthetic lost submit reply')
            return result

        def nonempty_artifact(root, relative, text):
            write(root, relative, 'Synthetic artifact\n' if relative == '2.code/build.txt' else text)

        with self.assertLogs(graph_handoff.__name__, level='WARNING') as logs, \
                patch.object(graph_dispatch, '_controller', side_effect=lose_reply), \
                patch.object(handoff_fixture, 'write', side_effect=nonempty_artifact):
            self.fixture.run_case('fail')
        case = self.cases['fail']
        before = self.fixture.events(case)
        self.assertEqual(len([e for e in before if e['event_type'] == 'node_submitted']), 1)
        run = self.store.get_run(case['run_id'])
        mid = graph_handoff.handoff_id(self.backend, run['id'])
        self.assertEqual(submissions, [self.backend.dispatch_ledger.graph_submission(run['id'])['event_id']])
        self.assertEqual(len(self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'fail'})
                             ['observation']['checks']), 1)
        self.assertIn('stage=submit reason=CONTROLLER_TIMEOUT', logs.output[0])
        self.assertIn('stage=reconcile reason=SUBMISSION_RECOVERED', logs.output[1])
        backend, _ = restart(self)
        status, _ = backend.handle('post_task_dispatch', {'id': case['task']}, {}, case['body'],
                                   {'Idempotency-Key': 'm4-04-dispatch-fail', **self.fixture.headers})
        self.assertEqual(status, 201)
        self.assertEqual(backend.dispatch_ledger.graph_submission(case['run_id'])['handoff_id'], mid)
        self.assertEqual(self.fixture.events(case), before)
        _, page = backend.handle('get_v1_sessions_id_messages', {'id': run['session_id']}, {}, None, {})
        notices = [message for message in page['items'] if message['message']['kind'] == 'notice']
        self.assertEqual([notice['turn_id'] for notice in notices], [run['id'], run['id']])
        _, content = backend.handle('get_v1_content_sha256', {'sha256': notices[-1]['message']['body_ref']['sha256']},
                                    {}, None, {})
        self.assertIn('找回原提交回执', content['text'])
        self.assertTrue(control(self.fixture.project(case), 'validate')['valid'])

    def test_failed_handoff_is_consumed_once_then_new_handoff_submits(self):
        self.fixture.run_case('fail', omit_artifact=True)
        case = self.cases['fail']
        root = self.fixture.project(case)
        old_run = self.store.get_run(case['run_id'])
        failure = [e for e in self.fixture.events(case) if e['event_type'] == 'verification_failed'][-1]
        old_receipt = self.backend.dispatch_ledger.graph_run(old_run['id'])
        barrier = threading.Barrier(2)

        def send(key):
            barrier.wait(timeout=5)
            return self.backend.handle('post_task_dispatch', {'id': case['task']}, {}, case['body'],
                                       {'Idempotency-Key': key, **self.fixture.headers})

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = [f.result(timeout=40) for f in
                         [pool.submit(send, 'recovery-a'), pool.submit(send, 'recovery-b')]]
        self.assertEqual(sorted(status for status, _ in responses), [201, 409])
        run = next(body['run'] for status, body in responses if status == 201)
        receipt = self.backend.dispatch_ledger.graph_run(run['id'])
        self.assertEqual(run['executor'], old_run['executor'])
        self.assertEqual((receipt['attempt'], receipt['event_id']), (old_receipt['attempt'], old_receipt['event_id']))
        self.assertEqual(receipt['failure_event_id'], failure['event_id'])
        self.fixture.wait(lambda: any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
        write(root, '2.code/build.txt', 'Synthetic repaired artifact\n')
        self.testmode.inject(run['session_id'], {'steps': []})
        self.fixture.wait(lambda: self.store.get_run(run['id'])['status'] == 'done'
                          and not any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
        events = self.fixture.events(case)
        submitted = [e for e in events if e['event_type'] == 'node_submitted']
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0]['attempt'], old_receipt['attempt'])
        self.assertEqual(submitted[0]['reason'], graph_handoff.handoff_id(self.backend, run['id']))
        self.assertNotEqual(submitted[0]['reason'], graph_handoff.handoff_id(self.backend, old_run['id']))
        self.assertEqual(len([e for e in events if e['event_type'] == 'node_started']), 1)
        self.assertTrue(control(root, 'validate')['valid'])

    def test_failure_from_another_handoff_is_not_consumed(self):
        self.fixture.run_case('fail', omit_artifact=True)
        case = self.cases['fail']
        root = self.fixture.project(case)
        old = self.store.get_run(case['run_id'])
        receipt = self.backend.dispatch_ledger.graph_run(old['id'])
        with self.assertRaises(ValueError):
            graph_dispatch._controller(root, 'submit', 'build', '--actor', old['executor'],
                                       '--summary', 'foreign-synthetic-handoff',
                                       '--expected-attempt', str(receipt['attempt']),
                                       '--expected-start-event-id', receipt['event_id'])
        before = self.fixture.events(case)
        self.assertEqual(len([event for event in before if event['event_type'] == 'verification_failed']), 2)
        status, _ = self.backend.handle('post_task_dispatch', {'id': case['task']}, {}, case['body'],
                                        {'Idempotency-Key': 'foreign-failure', **self.fixture.headers})
        self.assertEqual(status, 409)
        self.assertEqual(self.fixture.events(case), before)
        self.assertEqual(len(rows(self.store, 'SELECT id FROM runs WHERE task_id=?', case['task'])), 1)


class RecoveryFixtureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='m4-recovery-fixture-', dir=test_directory('/private/tmp'))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'workspace').mkdir()
        config = self.root / 'test.json'
        config.write_text('{}', encoding='utf-8')
        self.testmode = TestMode(load(config))
        self.store = ledger(self.root / 'data')
        self.addCleanup(self.store.close)
        connectors = self.testmode.connectors(self.store, self.root / 'workspace', self.root / 'data')
        self.backend = Backend(self.store, self.root / 'data', connectors)
        self.addCleanup(self.backend.close)
        self.testmode.attach(self.backend)
        self.backend.m3.start()
        self.testmode.prepare()
        self.fixture = GraphRecovery(self.testmode)

    def scenario(self, name, boundary):
        self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '06', 'scenario': name})
        self.assertEqual(self.fixture.fault({'op': 'm4', 'cmd': 'fault', 'action': 'arm',
                                             'boundary': boundary}), {'armed': boundary})
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'initial'})
        return self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'initial'})['observation']

    def test_restart_recovery_blocks_a_live_original_terminal_lease(self):
        self.scenario('start', 'after_start_commit')
        state = self.fixture.read()
        body = state['run_request']
        sid = body['session_id']
        backend, store = restart(self)
        _, lease = backend.handle('post_session_lease_acquire', {'id': sid}, {}, {'holder': 'terminal'},
                                  {'Idempotency-Key': 'original-terminal'})
        self.assertTrue(lease['can_write'])
        try:
            status, run = backend.handle('post_runs', {}, {}, body, {'Idempotency-Key': state['request_id']})
        except APIError as exc:
            status, run = exc.status, None
        _, current = backend.handle('get_session_lease', {'id': sid}, {}, None,
                                    {'X-Anpai-Lease': lease['lease_id'],
                                     'X-Anpai-Fence': str(lease['generation'])})
        print('original terminal can write:', current['can_write'], 'replay:', status,
              'new session:', bool(run and run['session_id'] != sid), flush=True)
        if run:
            self.testmode.inject(run['session_id'], {'steps': []})
            self.fixture.wait(lambda: store.get_run(run['id'])['status'] == 'done')
        self.assertEqual(status, 409)
        self.assertTrue(current['can_write'])
        self.assertEqual(rows(store, 'SELECT id FROM runs'), [])

    def test_restart_recovery_blocks_a_released_original_lease(self):
        self.scenario('start', 'after_start_commit')
        state = self.fixture.read()
        sid = state['run_request']['session_id']
        backend, store = restart(self)
        _, lease = backend.handle('post_session_lease_acquire', {'id': sid}, {}, {'holder': 'terminal'},
                                  {'Idempotency-Key': 'previous-terminal'})
        backend.handle('post_session_lease_release', {'id': sid}, {},
                       {'lease_id': lease['lease_id'], 'generation': lease['generation']},
                       {'Idempotency-Key': 'release-previous-terminal'})
        with self.assertRaises(APIError) as blocked:
            backend.handle('post_runs', {}, {}, state['run_request'], {'Idempotency-Key': state['request_id']})
        self.assertEqual(blocked.exception.status, 409)
        self.assertEqual(rows(store, 'SELECT id FROM runs'), [])

    def test_restart_does_not_erase_evidence_of_an_original_lease(self):
        self.scenario('start', 'after_start_commit')
        state = self.fixture.read()
        sid = state['run_request']['session_id']
        _, lease = self.backend.handle('post_session_lease_acquire', {'id': sid}, {}, {'holder': 'terminal'},
                                       {'Idempotency-Key': 'before-restart-terminal'})
        self.assertTrue(lease['can_write'])
        backend, store = restart(self)
        self.assertFalse(backend.handle('get_session_lease', {'id': sid}, {}, None, {})[1]['held'])
        with self.assertRaises(APIError) as blocked:
            backend.handle('post_runs', {}, {}, state['run_request'], {'Idempotency-Key': state['request_id']})
        self.assertEqual(blocked.exception.status, 409)
        self.assertEqual(rows(store, 'SELECT id FROM runs'), [])

    def test_replacement_and_competing_lease_share_the_writer_lock(self):
        self.scenario('start', 'after_start_commit')
        state = self.fixture.read()
        sid = state['run_request']['session_id']
        backend, store = restart(self)
        old = store.get_session(sid)
        alias = 'synthetic-old-session-alias'
        old_resource = store.lease_status(sid)['resource_id']
        store.create_session(alias, old['bot_id'], old['cli'], 'dispatch', old['workdir'],
                             bot_version=old['bot_version'])
        store.link_session_resource(alias, old_resource)
        entered, proceed = threading.Event(), threading.Event()
        fence = backend.dispatch_ledger.fence_unused_input_resource

        def delayed_fence(old, new):
            entered.set()
            if not proceed.wait(timeout=10):
                raise RuntimeError('synthetic lock test timed out')
            return fence(old, new)

        def replay():
            return backend.handle('post_runs', {}, {}, state['run_request'],
                                  {'Idempotency-Key': state['request_id']})

        def acquire():
            return backend.handle('post_session_lease_acquire', {'id': sid}, {}, {'holder': 'terminal'},
                                  {'Idempotency-Key': 'concurrent-terminal'})

        with patch.object(backend.dispatch_ledger, 'fence_unused_input_resource', side_effect=delayed_fence):
            with ThreadPoolExecutor(max_workers=2) as pool:
                recovery = pool.submit(replay)
                self.assertTrue(entered.wait(timeout=10))
                competing = pool.submit(acquire)
                try:
                    time.sleep(.1)
                    self.assertFalse(competing.done())
                finally:
                    proceed.set()
                status, run = recovery.result(timeout=20)
                with self.assertRaises(APIError) as blocked:
                    competing.result(timeout=20)
        self.assertEqual((status, blocked.exception.status), (201, 409))
        new_resource = store.lease_status(run['session_id'])['resource_id']
        self.assertNotEqual(old_resource, new_resource)
        held, = rows(store, 'SELECT lease_id,generation,principal FROM input_leases WHERE resource_id=?',
                     new_resource)
        handle = dict(lease_id=held['lease_id'], generation=held['generation'], principal=held['principal'])
        self.assertFalse(store.lease_status(sid, **handle)['can_write'])
        self.assertFalse(store.lease_status(alias, **handle)['can_write'])
        self.assertTrue(store.lease_status(run['session_id'], **handle)['can_write'])
        with self.assertRaises(StoreError) as blocked:
            store.acquire_lease(old_resource, 'synthetic-principal', 'window', '2099-01-01T00:00:00Z')
        self.assertEqual(blocked.exception.code, 'CONFLICT')
        self.fixture.wait(lambda: any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
        self.testmode.inject(run['session_id'], {'steps': []})
        self.fixture.wait(lambda: store.get_run(run['id'])['status'] == 'done'
                          and not any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))

    def test_superseded_session_stays_read_only_after_replacement_and_restart(self):
        self.scenario('start', 'after_start_commit')
        state = self.fixture.read()
        old_sid = state['run_request']['session_id']
        backend, store = restart(self)
        status, run = backend.handle('post_runs', {}, {}, state['run_request'],
                                     {'Idempotency-Key': state['request_id']})
        self.assertEqual(status, 201)
        new_sid = run['session_id']
        self.assertNotEqual(old_sid, new_sid)
        with self.assertRaises(APIError) as blocked:
            backend.handle('post_session_lease_acquire', {'id': old_sid}, {}, {'holder': 'terminal'},
                           {'Idempotency-Key': 'old-while-new-runs'})
        self.assertEqual(blocked.exception.status, 409)
        self.fixture.wait(lambda: any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
        self.testmode.inject(new_sid, {'steps': []})
        self.fixture.wait(lambda: store.get_run(run['id'])['status'] == 'done'
                          and not any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
        backend, store = restart(self)
        try:
            old_status, lease = backend.handle('post_session_lease_acquire', {'id': old_sid}, {},
                                               {'holder': 'terminal'}, {'Idempotency-Key': 'old-after-restart'})
        except APIError as exc:
            old_status, lease = exc.status, None
        if lease is None:
            new_status, lease = backend.handle('post_session_lease_acquire', {'id': new_sid}, {},
                                               {'holder': 'terminal'}, {'Idempotency-Key': 'new-after-restart'})
            self.assertEqual(new_status, 201)
        headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        old_view = backend.handle('get_session_lease', {'id': old_sid}, {}, None, headers)[1]
        new_view = backend.handle('get_session_lease', {'id': new_sid}, {}, None, headers)[1]
        print('old acquire:', old_status, 'old_can_write:', old_view['can_write'],
              'new_can_write:', new_view['can_write'], flush=True)
        # A shared handle cannot grant write authority to two session identities.
        self.assertEqual(old_status, 409)
        self.assertFalse(old_view['can_write'])
        self.assertTrue(new_view['can_write'])
        old_resource = store.lease_status(old_sid)['resource_id']
        self.assertNotEqual(old_resource, store.lease_status(new_sid)['resource_id'])
        recorded, = rows(store, "SELECT response FROM idempotency WHERE principal='@anpai-graph-dispatch' "
                         "AND method='INTERNAL' AND path='/graph/dispatch/superseded' AND key=?", old_sid)
        self.assertEqual(json.loads(recorded['response']),
                         {'session_id': old_sid, 'replacement_session_id': new_sid, 'resource_id': old_resource})
        self.assertEqual(store.get_session(old_sid)['id'], old_sid)
        self.assertEqual(backend.handle('get_session_lease', {'id': old_sid}, {}, None, {})[0], 200)
        # A fresh Store connection, without a DispatchLedger instance, must
        # enforce the same durable fence as the API.
        other = Store(store.path)
        self.addCleanup(other.close)
        with self.assertRaises(StoreError) as blocked_store:
            other.acquire_lease(old_resource, 'synthetic-principal', 'window', '2099-01-01T00:00:00Z')
        self.assertEqual(blocked_store.exception.code, 'CONFLICT')
        with self.assertRaises(APIError) as blocked:
            backend.handle('post_session_lease_acquire', {'id': old_sid}, {}, {'holder': 'window'},
                           {'Idempotency-Key': 'old-window-after-restart'})
        self.assertEqual(blocked.exception.status, 409)
        backend.handle('post_session_lease_release', {'id': new_sid}, {},
                       {'lease_id': lease['lease_id'], 'generation': lease['generation']},
                       {'Idempotency-Key': 'new-release-after-restart'})
        with self.assertRaises(APIError) as blocked:
            backend.handle('post_session_lease_acquire', {'id': old_sid}, {}, {'holder': 'terminal'},
                           {'Idempotency-Key': 'old-after-new-release'})
        self.assertEqual(blocked.exception.status, 409)

    def test_explicit_run_replay_recovers_submit_receipt_without_checks(self):
        self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '06', 'scenario': 'start'})
        state = self.fixture.read()
        body, headers = state['run_request'], {'Idempotency-Key': state['request_id']}
        status, run = self.backend.handle('post_runs', {}, {}, body, headers)
        self.assertEqual(status, 201)
        run_id = run['id']
        root = self.fixture.projects[state['case']['project']]
        write(root, '2.code/build.txt', 'Synthetic artifact\n')
        write(root, '4.eval/loops/build.md', 'Synthetic work performed\n')
        self.fixture.wait(lambda: any(t.name == 'anpai-run-' + run_id[:8] for t in threading.enumerate()))
        original = graph_dispatch._controller

        def lose_reply(root, *args, **kwargs):
            if args[0] == 'read-node':
                raise TimeoutError('synthetic reconciliation outage')
            result = original(root, *args, **kwargs)
            if args[0] == 'submit':
                raise TimeoutError('synthetic lost submit reply')
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=lose_reply):
            self.testmode.inject(run['session_id'], {'steps': []})
            self.fixture.wait(lambda: self.store.get_run(run_id)['status'] == 'done'
                              and not any(t.name == 'anpai-run-' + run_id[:8] for t in threading.enumerate()))
        before = control(root, 'read-node', 'build')['node']['status_history']
        submits = [e for e in before if e['event_type'] == 'node_submitted']
        self.assertEqual(len(submits), 1)
        backend, _ = restart(self)

        def mismatched_attempt(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'read-node':
                result = copy.deepcopy(result)
                for event in result['node']['status_history']:
                    if event['event_type'] == 'node_submitted':
                        event['attempt'] += 1
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=mismatched_attempt):
            self.assertEqual(backend.handle('post_runs', {}, {}, body, headers)[0], 201)
        self.assertIsNone(backend.dispatch_ledger.graph_submission(run_id))
        with patch.object(graph_dispatch, '_controller', wraps=original) as controller:
            status, replayed = backend.handle('post_runs', {}, {}, body, headers)
        receipt = backend.dispatch_ledger.graph_submission(run_id)
        print('explicit run replay:', status, 'submits:', len(submits),
              'local confirmations:', int(bool(receipt)), flush=True)
        self.assertEqual((status, replayed['id']), (201, run_id))
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt['event_id'], submits[0]['event_id'])
        self.assertEqual(receipt['handoff_id'], graph_handoff.handoff_id(backend, run_id))
        self.assertTrue(controller.call_args_list)
        self.assertTrue(all(c.args[1] in ('read-project', 'read-node') for c in controller.call_args_list))
        self.assertEqual(control(root, 'read-node', 'build')['node']['status_history'], before)

    def test_explicit_replay_without_handoff_claim_never_starts_submit(self):
        self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '06', 'scenario': 'start'})
        state = self.fixture.read()
        body, headers = state['run_request'], {'Idempotency-Key': state['request_id']}
        _, run = self.backend.handle('post_runs', {}, {}, body, headers)
        root = self.fixture.projects[state['case']['project']]
        write(root, '2.code/build.txt', 'Synthetic artifact\n')
        write(root, '4.eval/loops/build.md', 'Synthetic work performed\n')
        self.fixture.wait(lambda: any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
        with patch.object(graph_handoff, 'submit_finished', return_value=False):
            self.testmode.inject(run['session_id'], {'steps': []})
            self.fixture.wait(lambda: self.store.get_run(run['id'])['status'] == 'done'
                              and not any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
        before = control(root, 'read-node', 'build')['node']['status_history']
        self.assertFalse(any(e['event_type'] == 'node_submitted' for e in before))
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            self.assertEqual(self.backend.handle('post_runs', {}, {}, body, headers)[0], 201)
        controller.assert_not_called()
        self.assertIsNone(self.backend.dispatch_ledger.graph_submission(run['id']))
        self.assertEqual(control(root, 'read-node', 'build')['node']['status_history'], before)

    def test_start_hook_and_restored_fixture_use_the_same_request(self):
        before = self.scenario('start', 'after_start_commit')
        self.assertEqual(before['fault_hits'], ['after_start_commit'])
        self.assertEqual(tuple(len(before[k]) for k in ('starts', 'runs', 'launches')), (1, 0, 0))
        restart(self)
        restored = GraphRecovery(self.testmode)
        self.assertTrue(restored.restore())
        restored.step({'op': 'm4', 'cmd': 'step', 'name': 'same-request'})
        self.assertTrue(restored.settle({'op': 'm4', 'cmd': 'settle'})['idle'])
        after = restored.observe({'op': 'm4', 'cmd': 'observe', 'name': 'same-request'})['observation']
        self.assertEqual(before['request_id'], after['request_id'])
        self.assertEqual(tuple(len(after[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_submit_hook_reads_the_original_evidence_after_replay(self):
        before = self.scenario('submit', 'after_submit_commit')
        self.assertEqual(before['fault_hits'], ['after_submit_commit'])
        self.assertEqual((len(before['checks']), len(before['submits'])), (1, 1))
        self.assertTrue(before['evidence'])
        for path, digest in before['evidence_sha256'].items():
            self.assertEqual(hashlib.sha256((self.root.parent / path).read_bytes()).hexdigest(), digest)
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'same-request'})
        after = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'same-request'})['observation']
        self.assertEqual((before['submits'], before['checks'], before['evidence_sha256']),
                         (after['submits'], after['checks'], after['evidence_sha256']))

    def test_unknown_start_hook_keeps_the_run_blocked(self):
        try:
            before = self.scenario('unconfirmed-start', 'startup_unconfirmed')
            self.assertEqual(before['fault_hits'], ['startup_unconfirmed'])
            self.assertTrue(before['blocked_reason'])
            self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'same-request'})
            after = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'same-request'})['observation']
            self.assertEqual((before['starts'], before['launches']), (after['starts'], after['launches']))
            self.assertTrue(after['blocked_reason'])
        finally:
            process = getattr(self.fixture, 'uncertain_process', None)
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
