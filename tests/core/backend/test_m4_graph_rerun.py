"""Controller reads needed to check a Graph dispatch against its real Run."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from core.backend import Backend, _m3_runtime, dispatching, graph_dispatch, graph_handoff, ledger
from core.store import Store, StoreError
from core.testing import TestMode, load
from core.testing.m4_graph_dispatch import GraphDispatch
from core.testing.m4_graph_ready import control, write, write_project
from core.testing.m4_graph_rerun import GraphRerun

from core.testing.safe_temp import test_directory


class ExpectedAttemptRaceTests(unittest.TestCase):
    def test_stale_rework_snapshot_cannot_start_a_later_attempt(self):
        with tempfile.TemporaryDirectory(prefix='m4-cas-race-', dir=test_directory('/private/tmp')) as temporary:
            root = Path(temporary) / 'cas-fixture'
            write_project(root, 'cas-fixture')
            graph = json.loads((root / 'work-graph.yaml').read_text())
            graph['nodes'][0]['budget']['max_worker_rounds'] = 4
            write(root, 'work-graph.yaml', json.dumps(graph))
            control(root, 'init', '--actor', 'fixture-planner')

            def rework(number):
                started = control(root, 'start', 'build', '--actor', 'fixture-executor', '--model', 'fixture-model')
                write(root, '2.code/build.txt', f'Synthetic artifact {number}\n')
                write(root, '4.eval/loops/build.md', f'Synthetic evidence {number}\n')
                control(root, 'submit', 'build', '--actor', 'fixture-executor', '--summary', 'Synthetic submission')
                write(root, '4.eval/reports/review.md', f'Synthetic review {number}\n')
                control(root, 'review', 'build', '--decision', 'rework', '--reviewer', 'fixture-reviewer',
                        '--route-class', 'balanced', '--model', 'fixture-model',
                        '--report', '4.eval/reports/review.md', '--reason', 'Synthetic rework', '--blocker', 'revise')
                return started

            first, real, snapshot = rework(1), graph_dispatch._controller, []
            def interleaved(project, *args, **kwargs):
                result = real(project, *args, **kwargs)
                if args[:2] == ('read-node', 'build') and not snapshot:
                    rework(2)
                    snapshot.append((root / '4.eval/control/events.jsonl').read_bytes())
                return result
            with patch.object(graph_dispatch, '_project_root', return_value=root), \
                    patch.object(graph_dispatch, '_controller', side_effect=interleaved):
                with self.assertRaises(graph_dispatch.APIError):
                    graph_dispatch.start(None, {'project': 'cas-fixture', 'node': 'build'},
                                         'fixture-executor', 'fixture-model',
                                         [{'event_id': first['event_id'], 'attempt': 1}],
                                         expected_status='rework', expected_attempt=1)
            self.assertEqual((root / '4.eval/control/events.jsonl').read_bytes(), snapshot[0])
            chain = control(root, 'verify-chain')
            self.assertTrue(chain['chain_ok'] and chain['spec_ok'])


class GraphRerunReadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='m4-rerun-read-', dir=test_directory('/private/tmp'))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / 'workspace'
        workspace.mkdir()
        config = root / 'test.json'
        config.write_text('{}', encoding='utf-8')
        mode = TestMode(load(config))
        self.store = ledger(root / 'data')
        self.addCleanup(self.store.close)
        connectors = mode.connectors(self.store, workspace, root / 'data')
        self.backend = Backend(self.store, root / 'data', connectors)
        self.addCleanup(self.backend.close)
        mode.attach(self.backend)
        self.backend.m3.start()
        mode.prepare()
        self.fixture = GraphDispatch(mode)
        self.cases = self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '03'})

    def test_real_next_node_events_and_run_agree(self):
        case = self.cases['legal']
        root = self.fixture.projects[case['project']]
        self.assertIn(case['node'], [row['id'] for row in graph_dispatch._controller(root, 'next')])
        status, response = self.backend.handle(
            'post_task_dispatch', {'id': case['task']}, {}, case['body'],
            {'Idempotency-Key': 'rerun-read-check', **case['headers']})
        self.assertEqual(status, 201)
        self.assertEqual(self.fixture.settle({'op': 'm4', 'cmd': 'settle'}), {'idle': True})
        run = response['run']
        receipt = self.backend.dispatch_ledger.graph_run(run['id'])
        self.assertNotIn(case['node'], [row['id'] for row in graph_dispatch._controller(root, 'next')])
        node = graph_dispatch._controller(root, 'read-node', case['node'])['node']
        self.assertEqual((node['id'], node['status'], node['attempts'][-1]['attempt']),
                         (case['node'], 'running', receipt['attempt']))
        events = graph_dispatch._controller(root, 'read-events', '--limit', '500')['events']
        starts = [row for row in events if row['event_type'] == 'node_started'
                  and row['node_id'] == case['node']]
        self.assertEqual(len(starts), 1)
        self.assertEqual((starts[0]['event_id'], starts[0]['attempt'], starts[0]['actor']['id']),
                         (receipt['event_id'], receipt['attempt'], run['executor']))
        self.assertEqual(self.backend.store.get_run(run['id'])['task_id'], case['task'])

    def test_list_response_is_not_accepted_for_other_commands(self):
        response = SimpleNamespace(returncode=0, stdout=json.dumps({'ok': True, 'result': []}).encode())
        with patch.object(graph_dispatch.subprocess, 'run', return_value=response):
            with self.assertRaises(ValueError):
                graph_dispatch._controller(Path('/private/tmp'), 'read-node', 'build')

    def test_unrecognized_controller_error_retains_only_a_safe_code(self):
        raw = {'ok': False, 'error': 'Synthetic private detail /fixture/private.txt'}
        response = SimpleNamespace(returncode=1, stdout=json.dumps(raw).encode())
        with patch.object(graph_dispatch.subprocess, 'run', return_value=response):
            with self.assertRaisesRegex(graph_dispatch.ControllerError, '^CONTROLLER_REFUSED$') as error:
                graph_dispatch._controller(Path('/private/tmp'), 'submit', 'build')
        self.assertIsNone(error.exception.__cause__)


class GraphRerunActionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='m4-rerun-action-', dir=test_directory('/private/tmp'))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / 'workspace'
        workspace.mkdir()
        config = root / 'test.json'
        config.write_text('{}', encoding='utf-8')
        mode = TestMode(load(config))
        self.store = ledger(root / 'data')
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, root / 'data', mode.connectors(self.store, workspace, root / 'data'))
        self.addCleanup(self.backend.close)
        mode.attach(self.backend)
        self.backend.m3.start()
        mode.prepare()
        self.fixture = GraphRerun(mode)
        self.cases = self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '05'})
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'rework'})

    def action(self, name, key):
        case = self.cases[name]
        return self.backend.handle('post_plugins_id_actions_action',
            {'id': case['body']['target']['plugin_id'], 'action': case['body']['action']}, {},
            case['body'], {'Idempotency-Key': key})

    def test_process_observation_does_not_block_other_service_send(self):
        from core.backend import sessions

        root = self.fixture.root
        other_store = ledger(root / 'data')
        self.addCleanup(other_store.close)
        mode = TestMode(load(root / 'test.json'))
        other = Backend(other_store, root / 'data', mode.connectors(other_store, root / 'workspace', root / 'data'))
        self.addCleanup(other.close)
        mode.attach(other)
        bots = self.backend.handle('get_bots', {}, {}, None, {})[1]['items']
        worker = next(bot for bot in bots if bot['studio'] == 'rerun-worker')

        def call(operation, body, key, headers=None, **params):
            return other.handle(operation, params, {}, body, {'Idempotency-Key': key, **(headers or {})})[1]

        session = call('post_sessions', {'bot_id': worker['id'], 'workdir': 'rerun-worker'}, 'ps-other-session')
        lease = call('post_session_lease_acquire', {'holder': 'window'}, 'ps-other-lease', id=session['id'])
        ref = call('post_v1_content', {'text': 'Synthetic question', 'media_type': 'text/plain'}, 'ps-other-body')
        message = {'mid': 'ps-other-message', 'thread': session['id'], 'to': worker['id'],
                   'kind': 'question', 'body_ref': ref}
        fence = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        entered, release, handed_off = (threading.Event() for _ in range(3))
        observed_transaction = []
        original_observe = sessions.observe_process
        original_send = other.connectors['fake'].send
        local = threading.local()

        def observe(pid):
            if getattr(local, 'rerun', False):
                observed_transaction.append(self.store.in_transaction())
                entered.set()
                if not release.wait(15):
                    raise RuntimeError('synthetic observation barrier timed out')
            return original_observe(pid)

        def rerun():
            local.rerun = True
            try:
                return self.action('legal', 'ps-unblocked-rerun')
            finally:
                local.rerun = False

        def send(turn, text):
            handed_off.set()
            return original_send(turn, text)

        def ordinary():
            return call('post_sessions_id_messages', message, 'ps-other-send', fence, id=session['id'])

        with patch.object(sessions, 'observe_process', side_effect=observe), \
                patch.object(other.connectors['fake'], 'send', side_effect=send), \
                ThreadPoolExecutor(max_workers=2) as pool:
            running = pool.submit(rerun)
            try:
                self.assertTrue(entered.wait(20), 'process observation was not reached')
                waiting = pool.submit(ordinary)
                self.assertTrue(handed_off.wait(3), 'other service was blocked by process observation')
            finally:
                release.set()
            status, action = running.result(timeout=30)
            self.assertEqual(status, 201)
            self.assertIn(action['status'], ('succeeded', 'unknown'))
            self.assertTrue(waiting.result(timeout=20)['turn'])
        self.assertEqual(observed_transaction, [False])

    def test_process_spawn_does_not_block_other_service_send(self):
        import subprocess

        root = self.fixture.root
        other_store = ledger(root / 'data')
        self.addCleanup(other_store.close)
        mode = TestMode(load(root / 'test.json'))
        other = Backend(other_store, root / 'data', mode.connectors(other_store, root / 'workspace', root / 'data'))
        self.addCleanup(other.close)
        mode.attach(other)
        bots = self.backend.handle('get_bots', {}, {}, None, {})[1]['items']
        worker = next(bot for bot in bots if bot['studio'] == 'rerun-worker')

        def call(operation, body, key, headers=None, **params):
            return other.handle(operation, params, {}, body, {'Idempotency-Key': key, **(headers or {})})[1]

        session = call('post_sessions', {'bot_id': worker['id'], 'workdir': 'rerun-worker'}, 'ps-other-session')
        lease = call('post_session_lease_acquire', {'holder': 'window'}, 'ps-other-lease', id=session['id'])
        ref = call('post_v1_content', {'text': 'Synthetic question', 'media_type': 'text/plain'}, 'ps-other-body')
        message = {'mid': 'ps-other-message', 'thread': session['id'], 'to': worker['id'],
                   'kind': 'question', 'body_ref': ref}
        fence = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        entered, release, handed_off = (threading.Event() for _ in range(3))
        observed_transaction = []
        original_spawn = subprocess.Popen
        original_send = other.connectors['fake'].send
        local = threading.local()

        def spawn(argv, *args, **kwargs):
            if (getattr(local, 'rerun', False) and isinstance(argv, (tuple, list))
                    and '--anpai-test-turn-id' in argv):
                observed_transaction.append(self.store.in_transaction())
                entered.set()
                if not release.wait(15):
                    raise RuntimeError('synthetic spawn barrier timed out')
            return original_spawn(argv, *args, **kwargs)

        def rerun():
            local.rerun = True
            try:
                return self.action('legal', 'spawn-unblocked-rerun')
            finally:
                local.rerun = False

        def send(turn, text):
            handed_off.set()
            return original_send(turn, text)

        def ordinary():
            return call('post_sessions_id_messages', message, 'ps-other-send', fence, id=session['id'])

        with patch.object(subprocess, 'Popen', side_effect=spawn), \
                patch.object(other.connectors['fake'], 'send', side_effect=send), \
                ThreadPoolExecutor(max_workers=2) as pool:
            running = pool.submit(rerun)
            try:
                self.assertTrue(entered.wait(20), 'process spawn was not reached')
                waiting = pool.submit(ordinary)
                self.assertTrue(handed_off.wait(3), 'other service was blocked by process spawn')
            finally:
                release.set()
            status, action = running.result(timeout=30)
            self.assertEqual(status, 201)
            self.assertIn(action['status'], ('succeeded', 'unknown'))
            self.assertTrue(waiting.result(timeout=20)['turn'])
        self.assertEqual(observed_transaction, [False])

    def test_identity_timeout_collects_artifacts_outside_the_writer(self):
        import sqlite3
        import subprocess
        from core.api import APIError
        from core.backend import scorecard, sessions

        reader = sqlite3.connect(self.fixture.root / 'data' / 'ledger.sqlite3', timeout=0,
                                 isolation_level=None)
        self.addCleanup(reader.close)
        capture, artifact_text = scorecard.capture, dispatching._artifact_text
        activate = dispatching._activate
        observed = []

        def can_write():
            try:
                reader.execute('BEGIN IMMEDIATE')
                reader.rollback()
                return True
            except sqlite3.OperationalError:
                return False

        def checked_capture(backend, initial):
            observed.append(('scorecard', self.store.in_transaction(), can_write()))
            return capture(backend, initial)

        def checked_text(snapshot):
            observed.append(('handoff', self.store.in_transaction(), can_write()))
            return artifact_text(snapshot)

        def with_artifact(backend, pending):
            path = self.fixture.workspace / pending['turn'].session['workdir'] / 'synthetic-result.txt'
            path.write_text('Synthetic result\n', encoding='utf-8')
            return activate(backend, pending)

        with patch.object(dispatching, '_activate', side_effect=with_artifact), \
                patch.object(sessions, 'observe_process', side_effect=subprocess.TimeoutExpired('ps', 2)), \
                patch.object(scorecard, 'capture', side_effect=checked_capture), \
                patch.object(dispatching, '_artifact_text', side_effect=checked_text):
            with self.assertRaises(APIError) as error:
                self.action('legal', 'identity-timeout-artifacts')
        self.assertEqual(error.exception.code, 'GRAPH_RERUN_UNCONFIRMED')
        self.assertEqual({item[0] for item in observed}, {'scorecard', 'handoff'})
        self.assertTrue(all(not in_transaction and other_can_write
                            for _, in_transaction, other_can_write in observed), observed)
        run = self.fixture._runs()[0]
        self.assertEqual(self.store.get_turn(run['id'])['state'], 'unknown')
        evidence = self.backend.run_resolution.evidence(run['id'])['artifacts']
        self.assertTrue(any(item['path'].endswith('/synthetic-result.txt') for item in evidence['artifacts']))

    def test_identity_timeout_keeps_receipt_unknown_and_never_writes_or_replays(self):
        import subprocess
        from core.api import APIError
        from core.backend import m3_routes, sessions
        from core.connectors import LeaseGate

        original_write = LeaseGate.write
        prompt_writes = []

        def write(gate, turn, fd, data, **kwargs):
            count = original_write(gate, turn, fd, data, **kwargs)
            if kwargs.get('check_running'):
                prompt_writes.append(count)
            return count

        with patch.object(sessions, 'observe_process', side_effect=subprocess.TimeoutExpired('ps', 2)), \
                patch.object(LeaseGate, 'write', write):
            with self.assertRaises(APIError) as error:
                self.action('legal', 'identity-timeout-no-replay')
        self.assertEqual(error.exception.code, 'GRAPH_RERUN_UNCONFIRMED')
        action = self.store.list_action_invocations()['items'][0]
        run = self.fixture._runs()[0]
        self.assertEqual(self.store.get_turn(run['id'])['state'], 'unknown')
        self.assertEqual(prompt_writes, [])
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action['id'], 'confirmed'))
        self.assertEqual(m3_routes._rerun_receipt(self.backend, action['id'], 'sending'),
                         {'action_id': action['id'], 'run_id': run['id'], 'attempt': run['graph']['attempt']})
        status, retry = self.action('legal', 'identity-timeout-no-replay')
        self.assertEqual((status, retry['id'], retry['status']), (201, action['id'], 'unknown'))
        self.assertEqual(len(self.fixture._runs()), 1)
        self.assertLessEqual(len(self.fixture._launches()), 1)

    def test_timed_out_process_identity_never_confirms_rerun(self):
        import subprocess
        from core.api import APIError
        from core.backend import sessions

        with patch.object(sessions, 'observe_process', side_effect=subprocess.TimeoutExpired('ps', 2)):
            try:
                _status, action = self.action('legal', 'ps-identity-timeout')
            except APIError as error:
                self.assertEqual(error.code, 'GRAPH_RERUN_UNCONFIRMED')
                action = self.store.list_action_invocations()['items'][0]
        self.assertNotEqual(action['status'], 'succeeded')
        original = self.store.list_action_invocations()['items'][0]
        self.assertNotEqual(original['status'], 'succeeded')
        runs = self.fixture._runs()
        self.assertEqual(len(runs), 1)
        self.assertLessEqual(len(self.fixture._launches()), 1)

    def test_third_attempt_with_unchanged_loop_reports_the_controller_rejection(self):
        case = self.cases['legal']
        root = self.fixture.project(case)
        self.assertEqual(self.action('legal', 'fixed-loop-second')[0], 201)
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})
        self.assertEqual(control(root, 'read-node', 'build')['node']['status'], 'submitted')
        self.fixture.review(case)
        case['body']['arguments']['expected_attempt'] = 2

        with self.assertLogs(graph_handoff.__name__, level='WARNING') as logs:
            self.assertEqual(self.action('legal', 'fixed-loop-third')[0], 201)
            run = self.fixture.wait(lambda: next((r for r in self.fixture._runs()
                                                  if (r['graph'] or {}).get('attempt') == 3), None))
            self.fixture.wait(lambda: any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
            write(root, '4.eval/loops/build.md', 'Synthetic revised evidence\n')
            run = self.store.get_run(run['id'])
            self.fixture.testmode.inject(run['session_id'], {'steps': []})
            self.fixture.wait(lambda: self.store.get_run(run['id'])['status'] == 'done'
                              and not any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))

        node = control(root, 'read-node', 'build')['node']
        self.assertEqual((len(node['attempts']), node['status']), (3, 'running'))
        self.assertEqual([e['attempt'] for e in node['status_history'] if e['event_type'] == 'node_submitted'], [1, 2])
        self.assertIn('stage=submit reason=LOOP_LOG_NOT_UPDATED', logs.output[0])
        self.assertIn(run['id'], logs.output[0])
        self.assertIn(case['task'], logs.output[0])
        self.assertNotIn('4.eval/loops/', logs.output[0])
        self.assertFalse(graph_handoff.recover_finished(self.backend, run['id']))
        _, page = self.backend.handle('get_v1_sessions_id_messages', {'id': run['session_id']}, {}, None, {})
        notices = [row for row in page['items'] if row['message']['kind'] == 'notice']
        self.assertEqual([(row['turn_id'], row['message']['thread']) for row in notices], [(run['id'], case['task'])])
        _, content = self.backend.handle('get_v1_content_sha256', {'sha256': notices[0]['message']['body_ref']['sha256']},
                                         {}, None, {})
        self.assertIn('第 3 次尝试', content['text'])
        self.assertIn('Loop 日志缺失、为空或内容未变化', content['text'])
        self.assertNotIn('4.eval/loops/', content['text'])
        self.assertTrue(control(root, 'verify-chain')['chain_ok'])

    def test_action_replays_and_distinct_keys_start_once(self):
        barrier = threading.Barrier(2)
        def invoke(_):
            barrier.wait(timeout=5)
            return self.action('legal', 'same-request')
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(invoke, range(2)))
        self.assertEqual(responses[0], responses[1])
        self.assertEqual((responses[0][0], responses[0][1]['status'], responses[0][1]['executed']),
                         (201, 'succeeded', True))
        with self.assertRaises(graph_dispatch.APIError):
            self.action('legal', 'different-request')
        self.assertTrue(self.fixture.settle({'op': 'm4', 'cmd': 'settle'})['idle'])
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
        action = self.store.get_action_invocation(responses[0][1]['id'])
        self.assertEqual(action['principal'], 'local')

    def test_slow_controller_self_checks_preserve_lease_until_cli_handoff(self):
        real_controller = graph_dispatch._controller
        delayed = []

        def slow_controller(root, *args, **kwargs):
            if args[0] in ('next', 'read-events'):
                delayed.append(args[0])
                time.sleep(15.6)
            return real_controller(root, *args, **kwargs)

        with patch.object(graph_dispatch, '_controller', side_effect=slow_controller):
            status, action = self.action('legal', 'slow-self-check')
        self.assertEqual(delayed, ['next', 'read-events'])
        run = self.fixture._runs()[0]
        self.fixture.wait(lambda: self.fixture._launches()
                          or self.store.get_run(run['id'])['status'] == 'failed')
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        counts = tuple(len(observed[key]) for key in ('starts', 'runs', 'launches'))
        actual_run = self.store.get_run(run['id'])
        self.assertEqual((status, action['status'], counts, actual_run['status']),
                         (201, 'succeeded', (1, 1, 1), 'running'))
        turn = self.backend._turns[run['id']]
        lease = self.store.lease_status(actual_run['session_id'], lease_id=turn.handle[0],
                                        generation=turn.handle[1], principal='local')
        remaining = (datetime.fromisoformat(lease['expires_at'].replace('Z', '+00:00'))
                     - datetime.now(timezone.utc)).total_seconds()
        self.assertTrue(lease['can_write'])
        self.assertGreater(remaining, 20)
        self.assertLessEqual(remaining, 30)
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'handoff'})['observation']
        self.assertEqual((self.store.get_run(run['id'])['status'], observed['state'], len(observed['submits'])),
                         ('done', 'submitted', 1))

    def test_expired_during_self_checks_never_reports_success(self):
        from core.backend.sessions import now

        real_controller = graph_dispatch._controller
        real_renew = self.store.renew_lease
        renewals = []

        def capture_renew(resource, lease_id, generation, expires_at, **kwargs):
            renewals.append((resource, lease_id, generation))
            return real_renew(resource, lease_id, generation, expires_at, **kwargs)

        def expire_before_return(root, *args, **kwargs):
            result = real_controller(root, *args, **kwargs)
            if args[0] == 'read-events':
                real_renew(*renewals[-1], now(-1))
            return result

        with patch.object(self.store, 'renew_lease', side_effect=capture_renew), \
                patch.object(graph_dispatch, '_controller', side_effect=expire_before_return):
            with self.assertRaises(graph_dispatch.APIError) as error:
                self.action('legal', 'expired-self-check')
        self.assertEqual(error.exception.status, 409)
        actions = self.store.list_action_invocations()['items']
        self.assertEqual((len(actions), actions[0]['status']), (1, 'failed'))
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 0, 0))

    def test_expired_at_cli_handoff_never_reports_success(self):
        from core.backend.sessions import now

        activate = dispatching._activate

        def expire_then_activate(backend, pending):
            resource = self.store.lease_status(pending['run']['session_id'])['resource_id']
            self.store.renew_lease(resource, *pending['lease'], now(-1))
            activate(backend, pending)

        with patch.object(dispatching, '_activate', side_effect=expire_then_activate):
            with self.assertRaises(graph_dispatch.APIError) as error:
                self.action('legal', 'expired-handoff')
        self.assertEqual(error.exception.status, 409)
        actions = self.store.list_action_invocations()['items']
        self.assertEqual((len(actions), actions[0]['status']), (1, 'failed'))
        run = self.fixture._runs()[0]
        self.fixture.wait(lambda: self.store.get_run(run['id'])['status'] == 'failed')
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 0))

    def test_later_cli_failure_is_reported_by_the_run(self):
        status, action = self.action('legal', 'later-cli-failure')
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        run = self.fixture._runs()[0]
        self.fixture.wait(lambda: self.fixture._launches())
        session = self.store.get_run(run['id'])['session_id']
        self.fixture.testmode.inject(session, {'steps': [{'result': 'error'}, {'exit': 1}]})
        self.fixture.wait(lambda: self.store.get_run(run['id'])['status'] == 'failed')
        self.assertEqual(self.store.get_action_invocation(action['id'])['status'], 'succeeded')
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_uncertain_handoff_does_not_report_success(self):
        with patch.object(self.backend.connectors['fake'], 'send', side_effect=RuntimeError('synthetic')):
            with self.assertRaises(graph_dispatch.APIError) as error:
                self.action('legal', 'uncertain-handoff')
        self.assertEqual(error.exception.status, 409)
        actions = self.store.list_action_invocations()['items']
        self.assertEqual((len(actions), actions[0]['status']), (1, 'unknown'))
        run = self.fixture._runs()[0]
        self.fixture.wait(lambda: self.store.get_run(run['id'])['status'] == 'unknown')
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 0))

    def test_disabled_and_revoked_refuse_before_dispatch(self):
        for enabled, grants in ((False, ['events.emit', 'actions.invoke']), (True, ['events.emit'])):
            self.fixture.settles += 1
            self.fixture.settings(enabled, grants)
            with self.assertRaises(graph_dispatch.APIError):
                self.action('legal', 'disabled-' + str(enabled))
            observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
            self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (0, 0, 0))

    def test_distinct_keys_concurrently_create_only_one_run(self):
        barrier = threading.Barrier(2)
        def invoke(key):
            barrier.wait(timeout=5)
            try:
                return self.action('legal', key)[0]
            except graph_dispatch.APIError as exc:
                return exc.status
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(invoke, ('distinct-a', 'distinct-b')))
        self.assertCountEqual(results, [201, 409])
        self.assertTrue(self.fixture.settle({'op': 'm4', 'cmd': 'settle'})['idle'])
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_revocation_during_stdio_is_rechecked_before_start(self):
        import asyncio
        original = self.backend.m3.host.request
        async def revoke_after_call(*args):
            result = await original(*args)
            self.fixture.settles += 1
            await asyncio.to_thread(self.fixture.settings, True, ['events.emit'])
            return result
        with patch.object(self.backend.m3.host, 'request', side_effect=revoke_after_call):
            with self.assertRaises(graph_dispatch.APIError):
                self.action('legal', 'revoke-during-invocation')
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (0, 0, 0))

    def test_invalid_state_arguments_and_duplicate_binding_refuse(self):
        for name in ('submitted', 'accepted', 'stale-attempt', 'hard-denied', 'extra-param', 'cross-project'):
            with self.subTest(name=name), self.assertRaises(graph_dispatch.APIError):
                self.action(name, 'negative-' + name)
            observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': name})['observation']
            self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (0, 0, 0))
        legal = self.cases['legal']
        task = self.store.get_task(legal['task'])
        self.fixture.call('post_tasks', {'title': 'Synthetic duplicate', 'owner_bot': task['owner_bot'],
            'change': True, 'graph_ref': {'project': legal['project'], 'node': legal['node']}}, 'duplicate-task')
        with self.assertRaises(graph_dispatch.APIError):
            self.action('legal', 'duplicate-binding')

    def test_session_identity_and_direct_stdio_cannot_impersonate_window_action(self):
        import asyncio
        from core.plugin_host import PluginError
        case = self.cases['legal']
        with self.assertRaises(graph_dispatch.APIError):
            self.backend.handle('post_plugins_id_actions_action', {'id': 'graph', 'action': 'rerun_node'}, {},
                                case['body'], {'Idempotency-Key': 'untrusted', 'X-Anpai-Session': 'invalid'})
        packet = {'invocation_id': 'f' * 32, 'action': 'rerun_node', 'arguments': case['body']['arguments']}
        future = asyncio.run_coroutine_threadsafe(
            self.backend.m3.host.request('graph', 'action.invoke', packet), self.backend.m3.loop)
        with self.assertRaises(PluginError):
            future.result(timeout=10)
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (0, 0, 0))

    def test_real_handoff_and_independent_review_after_rerun(self):
        status, action = self.action('legal', 'handoff-rerun')
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        self.assertTrue(self.fixture.settle({'op': 'm4', 'cmd': 'settle'})['idle'])
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'handoff'})['observation']
        self.assertEqual((observed['state'], len(observed['checks']), len(observed['submits'])),
                         ('submitted', 1, 1))
        run = observed['runs'][0]
        self.assertEqual(observed['submits'][0]['actor'], self.store.get_run(run['id'])['executor'])
        handoff = graph_handoff.handoff_id(self.backend, run['id'])
        self.assertEqual(observed['submits'][0]['handoff_id'], handoff)
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'independent-review'})
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'independent-review'})['observation']
        self.assertEqual((observed['state'], len(observed['accepts'])), ('accepted', 1))
        self.assertNotEqual(observed['accepts'][0]['actor'], self.store.get_run(run['id'])['executor'])
        control(self.fixture.project(self.cases['legal']), 'validate')


class LocalActionStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='m4-local-action-', dir=test_directory('/private/tmp'))
        self.addCleanup(temporary.cleanup)
        self.store = Store(Path(temporary.name) / 'ledger.db')
        self.addCleanup(self.store.close)
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_plugin('graph', 'a' * 64)

    def action(self, name, *, effect='local', status='queued', shadow=False):
        return self.store.create_action_invocation(
            name, 'owner', {'kind': 'plugin', 'plugin_id': 'graph'}, 'rerun_node', {},
            effect=effect, outcome='allow', status=status, shadow=shadow)

    def test_start_records_a_second_gate_check_and_executed_atomically(self):
        self.action('one')
        running = self.store.start_local_action('one')
        self.assertEqual((running['status'], running['executed'], running['shadow']), ('running', 1, 0))
        self.assertEqual([(check['outcome'], check['shadow']) for check in running['checks']],
                         [('allow', 0), ('allow', 0)])
        with self.assertRaises(StoreError):
            self.store.start_local_action('one')
        self.assertEqual(self.store.get_action_invocation('one'), running)
        finished = self.store.record_gate_check('one', 'allow', shadow=False, status='succeeded')
        self.assertEqual((finished['status'], finished['executed']), ('succeeded', 1))

    def test_start_refuses_shadow_and_missing_invocations_without_writes(self):
        shadow = self.action('shadow', effect='external', status='shadowed', shadow=True)
        for action_id in ('shadow', 'missing'):
            with self.subTest(action_id=action_id), self.assertRaises(StoreError):
                self.store.start_local_action(action_id)
        self.assertEqual(self.store.get_action_invocation('shadow'), shadow)

    def test_only_one_concurrent_start_claim_succeeds(self):
        self.action('race')
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait(timeout=5)
            try:
                return self.store.start_local_action('race')['status']
            except StoreError:
                return 'rejected'

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: claim(), range(2)))
        self.assertCountEqual(results, ['running', 'rejected'])
        self.assertEqual(len(self.store.get_action_invocation('race')['checks']), 2)


class GraphUpgradeTests(unittest.TestCase):
    def test_same_release_does_not_change_access_revision_on_restart(self):
        with tempfile.TemporaryDirectory(prefix='m4-graph-restart-', dir=test_directory('/private/tmp')) as temporary:
            data = Path(temporary) / 'data'
            store = ledger(data)
            self.addCleanup(store.close)
            first = Backend(store, data)
            first.m3.start()
            before = store.get_plugin_access('graph')
            first.close()
            second = Backend(store, data)
            self.addCleanup(second.close)
            second.m3.start()
            self.assertEqual(store.get_plugin_access('graph'), before)

    def test_known_release_upgrades_and_unknown_entry_is_untouched(self):
        with tempfile.TemporaryDirectory(prefix='m4-graph-upgrade-', dir=test_directory('/private/tmp')) as temporary:
            root = Path(temporary)
            source, installed = root / 'source', root / 'installed'
            source.mkdir()
            installed.mkdir()
            old = {'manifest.json': b'known old manifest', 'plugin.py': b'known old entry'}
            new = {'manifest.json': b'new manifest', 'plugin.py': b'new entry'}
            hashes = {name: hashlib.sha256(content).hexdigest() for name, content in old.items()}
            for name in old:
                (source / name).write_bytes(new[name])
                (installed / name).write_bytes(old[name])
            with patch.dict(_m3_runtime._CURRENT_GRAPH, hashes):
                (installed / 'plugin.py').write_bytes(b'unknown entry')
                self.assertFalse(_m3_runtime._stage_graph(source, installed))
                self.assertEqual((installed / 'manifest.json').read_bytes(), old['manifest.json'])
                self.assertEqual((installed / 'plugin.py').read_bytes(), b'unknown entry')
                (installed / 'plugin.py').write_bytes(old['plugin.py'])
                self.assertTrue(_m3_runtime._stage_graph(source, installed))
                self.assertEqual({name: (installed / name).read_bytes() for name in new}, new)


if __name__ == '__main__':
    unittest.main()
