"""Recovery tests against real controllers and isolated synthetic projects."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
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
from core.testing import TestMode, load
from core.testing.m4_graph_ready import control, write
from core.testing.m4_graph_recovery import GraphRecovery
import test_m4_graph_dispatch as dispatch_tests
import test_m4_graph_handoff as handoff_tests
from core.testing import m4_graph_handoff as handoff_fixture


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

        def lose_reply(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'submit':
                raise TimeoutError('synthetic lost submit reply')
            return result

        def nonempty_artifact(root, relative, text):
            write(root, relative, 'Synthetic artifact\n' if relative == '2.code/build.txt' else text)

        with patch.object(graph_dispatch, '_controller', side_effect=lose_reply), \
                patch.object(handoff_fixture, 'write', side_effect=nonempty_artifact):
            self.fixture.run_case('fail')
        case = self.cases['fail']
        before = self.fixture.events(case)
        self.assertEqual(len([e for e in before if e['event_type'] == 'node_submitted']), 1)
        mid = graph_handoff.handoff_id(self.backend, case['run_id'])
        backend, _ = restart(self)
        status, _ = backend.handle('post_task_dispatch', {'id': case['task']}, {}, case['body'],
                                   {'Idempotency-Key': 'm4-04-dispatch-fail', **self.fixture.headers})
        self.assertEqual(status, 201)
        self.assertEqual(backend.dispatch_ledger.graph_submission(case['run_id'])['handoff_id'], mid)
        self.assertEqual(self.fixture.events(case), before)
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
        temp = tempfile.TemporaryDirectory(prefix='m4-recovery-fixture-', dir='/private/tmp')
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
