"""Real Graph controller and backend dispatch with isolated, synthetic projects."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, graph_dispatch, ledger
from core.backend.events import rows
from core.store import StoreError
from core.store.dispatch import DispatchLedger
from core.testing import TestMode, load
from core.testing.m4_graph_dispatch import GraphDispatch
from core.testing.m4_graph_ready import control, write
from test_tasks import close_dispatch_fixture

from core.testing.safe_temp import test_directory


class GraphDispatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='m4-dispatch-', dir=test_directory('/private/tmp'))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        config = self.root / 'test.json'
        config.write_text('{}', encoding='utf-8')
        self.testmode = TestMode(load(config))
        self.store = ledger(self.root / 'data')
        self.addCleanup(self.store.close)
        connectors = self.testmode.connectors(self.store, self.workspace, self.root / 'data')
        self.backend = Backend(self.store, self.root / 'data', connectors)
        close_dispatch_fixture(self, self.backend)
        self.testmode.attach(self.backend)
        self.backend.m3.start()
        self.testmode.prepare()
        self.fixture = GraphDispatch(self.testmode)
        self.cases = self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '03'})

    def dispatch(self, name, key):
        case = self.cases[name]
        return self.backend.handle('post_task_dispatch', {'id': case['task']}, {}, case['body'],
                                   {'Idempotency-Key': key, **case['headers']})

    def observation(self, name):
        self.assertEqual(self.fixture.settle({'op': 'm4', 'cmd': 'settle'}), {'idle': True})
        return self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': name})['observation']

    def assert_no_effects(self, name):
        observed = self.observation(name)
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (0, 0, 0))

    def test_waiting_and_unauthorized_hit_distinct_real_guards(self):
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            status, _ = self.dispatch('waiting', 'waiting')
            self.assertEqual(status, 409)
            self.assertTrue(any(call.args[1] == 'start' for call in controller.call_args_list))
        self.assert_no_effects('waiting')
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            with self.assertRaises(APIError) as denied:
                self.dispatch('unauthorized', 'unauthorized')
            self.assertEqual(denied.exception.status, 403)
            controller.assert_not_called()
        self.assert_no_effects('unauthorized')
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(self.dispatch('legal', 'legal')[0], 201)
        self.assertEqual(len(self.observation('legal')['launches']), 1)

    def test_handoff_start_between_audit_and_inbox_reads(self):
        allowed = threading.Event()
        reserve = self.backend.inbox._reserve

        def gated_reserve(item):
            return reserve(item) if allowed.is_set() else None

        with patch.object(self.backend.inbox, '_reserve', side_effect=gated_reserve):
            self.backend.inbox.start()
            self.assertEqual(self.dispatch('legal', 'snapshot-race')[0], 201)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not rows(self.store, 'SELECT id FROM inbox_items'):
                time.sleep(.02)
            self.assertTrue(rows(self.store, 'SELECT id FROM inbox_items'), 'handoff was not queued')
            self.assertEqual(self.fixture.settle({'op': 'm4', 'cmd': 'settle'}), {'idle': True})
            count_inbox = self.fixture._inbox_launch_counts

            def start_after_inbox_snapshot():
                snapshot = count_inbox()
                allowed.set()
                self.backend.inbox.ready.set()
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and not rows(self.store, 'SELECT id FROM inbox_receipts'):
                    time.sleep(.02)
                self.assertTrue(rows(self.store, 'SELECT id FROM inbox_receipts'), 'handoff was not delivered')
                self.assertGreaterEqual(len(self.fixture._launches()), 2)
                return snapshot

            with patch.object(self.fixture, '_inbox_launch_counts', side_effect=start_after_inbox_snapshot):
                observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
            self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))
            observed = self.observation('legal')
            self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_supervisor_handoff_launch_is_not_a_dispatch_effect(self):
        # Production starts the inbox drain at boot. Letting it run here launches the receiving
        # supervisor's own CLI after the handoff, the extra process the old fixture miscounted.
        self.backend.inbox.start()
        self.assertEqual(self.dispatch('legal', 'supervisor-handoff')[0], 201)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not rows(self.store, 'SELECT id FROM inbox_receipts'):
            time.sleep(.02)
        self.assertTrue(rows(self.store, 'SELECT id FROM inbox_receipts'), 'handoff was not delivered')
        inbox_natives = {row['cli_session_id'] for row in rows(
            self.store, 'SELECT s.cli_session_id FROM inbox_receipts r '
            'JOIN sessions s ON s.id=r.target_session_id')}
        self.assertTrue(inbox_natives, 'delivered handoff has no inbox launch record')
        launches = self.fixture._launches()
        self.assertGreaterEqual(len(launches), 2, 'supervisor CLI was not launched')
        self.assertTrue(any(row['native_id'] in inbox_natives for row in launches))
        time.sleep(1)  # the reviewer's delayed observation must still see one dispatch launch
        observed = self.observation('legal')
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))

        # A receipt explains one start, not every later start of the same native session.
        audit = self.fixture.data / 'run/test/audit.jsonl'
        with audit.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'event': 'start', 'native_id': next(iter(inbox_natives)),
                                     'pid': 0, 'time': time.time()}) + '\n')
        observed = self.observation('legal')
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 2))
        self.assertIsNone(observed['launches'][-1]['run_id'])

    def test_unexplained_cli_launch_is_still_counted(self):
        self.assertEqual(self.dispatch('legal', 'unexplained-launch')[0], 201)
        self.observation('legal')
        audit = self.fixture.data / 'run/test/audit.jsonl'
        with audit.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'event': 'start', 'native_id': 'synthetic-unexplained',
                                     'pid': 0, 'time': time.time()}) + '\n')
        observed = self.observation('legal')
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 2))
        self.assertIsNone(observed['launches'][-1]['run_id'])

    def test_pending_inbox_turn_does_not_hide_an_earlier_unrelated_start(self):
        allowed, entered, release = threading.Event(), threading.Event(), threading.Event()
        reserve = self.backend.inbox._reserve

        def gated_reserve(item):
            return reserve(item) if allowed.is_set() else None

        with patch.object(self.backend.inbox, '_reserve', side_effect=gated_reserve):
            self.backend.inbox.start()
            self.assertEqual(self.dispatch('legal', 'pending-inbox')[0], 201)
            self.observation('legal')
            deadline = time.monotonic() + 15
            items = []
            while time.monotonic() < deadline and not items:
                items = rows(self.store, 'SELECT id,conversation_id FROM inbox_items')
                if not items:
                    time.sleep(.02)
            self.assertEqual(len(items), 1, 'handoff was not queued')
            session = self.backend.inbox.ledger.session(items[0]['conversation_id'])
            native = session['cli_session_id']
            self.assertTrue(native)
            audit = self.fixture.data / 'run/test/audit.jsonl'
            with audit.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({'event': 'start', 'native_id': native,
                                         'turn_id': 'synthetic-earlier-turn',
                                         'pid': 0, 'time': time.time()}) + '\n')

            from core.backend import sessions
            dispatch = sessions.dispatch

            def gated_dispatch(backend, turn, method, *args):
                if getattr(turn, 'inbox_item_id', None):
                    entered.set()
                    if not release.wait(15):
                        raise TimeoutError('test did not release the inbox launch')
                return dispatch(backend, turn, method, *args)

            with patch.object(sessions, 'dispatch', side_effect=gated_dispatch):
                allowed.set()
                self.backend.inbox.ready.set()
                try:
                    self.assertTrue(entered.wait(15), 'inbox launch did not reach the gate')
                    starts = rows(self.store, 'SELECT turn_id,state FROM inbox_starts')
                    self.assertEqual(len(starts), 1)
                    self.assertEqual(starts[0]['state'], 'unconfirmed')
                    self.assertNotEqual(starts[0]['turn_id'], 'synthetic-earlier-turn')
                    self.assertEqual(rows(self.store, 'SELECT id FROM inbox_receipts'), [])
                    observed = self.observation('legal')
                    self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')),
                                     (1, 1, 2))
                finally:
                    release.set()

                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and not rows(self.store, 'SELECT id FROM inbox_receipts'):
                    time.sleep(.02)
                self.assertTrue(rows(self.store, 'SELECT id FROM inbox_receipts'), 'handoff was not delivered')
                observed = self.observation('legal')
                self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 2))
                self.assertTrue(any(row.get('turn_id') == starts[0]['turn_id'] and row['native_id'] == native
                                    for row in self.fixture._launches()))
                # The same inbox turn explains only one launch, and only in its own session.
                with audit.open('a', encoding='utf-8') as stream:
                    for other_native in (native, 'synthetic-other-session'):
                        stream.write(json.dumps({'event': 'start', 'native_id': other_native,
                                                 'turn_id': starts[0]['turn_id'],
                                                 'pid': 0, 'time': time.time()}) + '\n')
                observed = self.observation('legal')
                self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 4))

    def test_concurrent_replay_binds_actual_controller_start_and_fake_process(self):
        barrier = threading.Barrier(2)

        def send():
            barrier.wait(timeout=5)
            return self.dispatch('legal', 'same-key')

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = [future.result(timeout=30) for future in (pool.submit(send), pool.submit(send))]
        self.assertEqual(a, b)
        self.assertEqual(a[0], 201)
        observed = self.observation('legal')
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))
        start, run, launch = (observed[key][0] for key in ('starts', 'runs', 'launches'))
        self.assertLess(start['order'], launch['order'])
        expected = ('dispatch-right', 'build', 1)
        for row in (start, run, launch):
            self.assertEqual(tuple(row[key] for key in ('project', 'node', 'attempt')), expected)
        self.assertEqual(launch['run_id'], run['id'])
        self.assertEqual(self.store.get_run(run['id'])['task_id'], self.cases['legal']['task'])
        receipt = self.backend.dispatch_ledger.graph_run(run['id'])
        self.assertEqual(receipt['event_id'], start['event_id'])
        reopened = ledger(self.root / 'data')
        try:
            self.assertEqual(DispatchLedger(reopened).graph_run(run['id']), receipt)
            self.assertIsNone(DispatchLedger(reopened).graph_run('missing-run'))
        finally:
            reopened.close()
        actual = control(self.fixture.projects['dispatch-right'], 'read-events')['events']
        self.assertEqual([row['event_id'] for row in actual if row['event_type'] == 'node_started'],
                         [start['event_id']])
        self.assertEqual(self.dispatch('legal', 'same-key'), a)
        self.assertEqual(self.dispatch('legal', 'different-key')[0], 409)
        self.assertEqual(len(self.observation('legal')['starts']), 1)

    def test_start_failure_creates_no_session_run_or_process_and_new_key_can_succeed(self):
        before = rows(self.store, 'SELECT id FROM sessions')
        before_turns = rows(self.store, 'SELECT id FROM session_turns')
        before_native = set(self.backend.connectors['fake'].sessions)
        original = graph_dispatch._controller

        def fail_start(root, *args, **kwargs):
            if args[0] == 'start':
                raise ValueError('synthetic controller rejection')
            return original(root, *args, **kwargs)

        with patch.object(graph_dispatch, '_controller', side_effect=fail_start):
            self.assertEqual(self.dispatch('legal', 'failed-start')[0], 409)
        self.assert_no_effects('legal')
        self.assertEqual(rows(self.store, 'SELECT id FROM sessions'), before)
        self.assertEqual(rows(self.store, 'SELECT id FROM session_turns'), before_turns)
        self.assertEqual(set(self.backend.connectors['fake'].sessions), before_native)
        self.assertEqual(self.dispatch('legal', 'failed-start')[0], 409)
        self.assertEqual(self.dispatch('legal', 'new-key')[0], 201)
        self.assertEqual(len(self.observation('legal')['starts']), 1)

    def test_busy_workdir_does_not_start_graph_and_succeeds_after_release(self):
        _, bots = self.backend.handle('get_bots', {}, {}, None, {})
        worker = next(bot for bot in bots['items'] if bot['name'] == 'graph-worker')
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                    'occupying-session')
        owner = self.store.get_task(self.cases['legal']['task'])['owner_bot']
        other = self.fixture.call('post_tasks', {'title': 'Synthetic occupying task', 'owner_bot': owner,
                                                 'change': True}, 'occupying-task')
        self.store.create_run('occupying-run', {
            'task_id': other['id'], 'task_revision': other['revision'], 'executor': worker['id'],
            'bot_version': worker['version'], 'session_id': session['id'],
            'model': 'fixture-model', 'effort': 'low'}, status='running', workspace=self.workspace)

        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            status, result = self.dispatch('legal', 'busy')
            self.assertEqual(status, 409)
            request_id = result['error']['request_id']
            blocks = self.backend.dispatch_ledger.blocks(self.cases['legal']['task'], request_id, 0, 10)
            self.assertEqual(blocks['items'][0]['reason_code'], 'WORKDIR_BUSY')
            self.assertEqual(sum(call.args[1] == 'start' for call in controller.call_args_list), 0)
            observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
            self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (0, 0, 0))

            self.store.transition_run('occupying-run', 'done')
            status, _ = self.dispatch('legal', 'released')
            self.assertEqual(status, 201)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not self.fixture._launches():
                time.sleep(.02)
            observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
            self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))
            self.assertEqual(sum(call.args[1] == 'start' for call in controller.call_args_list), 1)

    def test_completed_attempt_is_not_started_again_with_a_new_key(self):
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            original = self.dispatch('legal', 'completed-first')
            self.assertEqual(original[0], 201)
            run_id = original[1]['run']['id']
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and self.store.get_run(run_id)['status'] != 'done':
                time.sleep(.02)
            self.assertEqual(self.store.get_run(run_id)['status'], 'done')
            self.assertEqual(self.dispatch('legal', 'completed-first'), original)
            self.assertEqual(self.dispatch('legal', 'completed-new-key')[0], 409)
            case = self.cases['legal']
            task = self.store.get_task(case['task'])
            reopened = ledger(self.root / 'data')
            try:
                self.assertEqual(DispatchLedger(reopened).graph_attempts(task['graph_ref']),
                                 [self.backend.dispatch_ledger.graph_run(run_id)])
            finally:
                reopened.close()
            duplicate = self.fixture.call('post_tasks', {
                'title': 'Synthetic duplicate node', 'owner_bot': task['owner_bot'], 'change': True,
                'graph_ref': task['graph_ref']}, 'duplicate-task', case['headers'])
            status, _ = self.backend.handle('post_task_dispatch', {'id': duplicate['id']}, {},
                                            {'task_revision': duplicate['revision'], 'role': 'code'},
                                            {'Idempotency-Key': 'duplicate-node', **case['headers']})
            self.assertEqual(status, 409)
            self.assertEqual(sum(call.args[1] == 'start' for call in controller.call_args_list), 1)
            observed = self.observation('legal')
            self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_explicit_controller_rework_permits_a_new_attempt(self):
        status, response = self.dispatch('legal', 'before-rework')
        self.assertEqual(status, 201)
        run = response['run']
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and self.store.get_run(run['id'])['status'] != 'done':
            time.sleep(.02)
        self.assertEqual(self.store.get_run(run['id'])['status'], 'done')
        project = self.fixture.projects['dispatch-right']
        write(project, '2.code/build.txt', 'Synthetic result\n')
        write(project, '4.eval/loops/build.md', 'Synthetic work completed\n')
        control(project, 'submit', 'build', '--actor', run['executor'], '--summary', 'Synthetic result')
        write(project, '4.eval/reports/build-review.md', 'Independent synthetic rework\n')
        control(project, 'review', 'build', '--decision', 'rework', '--reviewer', 'fixture-reviewer',
                '--route-class', 'balanced', '--model', 'fixture-model',
                '--report', '4.eval/reports/build-review.md', '--reason', 'Synthetic rework',
                '--blocker', 'Synthetic revision required')
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            receipt = self.backend.dispatch_ledger.graph_run(run['id'])
            with patch.object(self.backend.dispatch_ledger, 'graph_attempts',
                              return_value=[{**receipt, 'event_id': 'synthetic-mismatch'}]):
                self.assertEqual(self.dispatch('legal', 'mismatched-receipt')[0], 409)
            self.assertFalse(any(call.args[1] == 'start' for call in controller.call_args_list))
            controller.reset_mock()
            self.assertEqual(self.dispatch('legal', 'after-rework')[0], 201)
            self.assertEqual(sum(call.args[1] == 'start' for call in controller.call_args_list), 1)
            self.assertEqual([call.args[1] for call in controller.call_args_list],
                             ['read-project', 'read-node', 'start'])
            self.assertTrue(all(0 < call.kwargs['timeout'] <= 30 for call in controller.call_args_list))
        observed = self.observation('legal')
        self.assertEqual([item['attempt'] for item in observed['starts']], [1, 2])
        self.assertEqual([item['attempt'] for item in observed['runs']], [1, 2])
        self.assertEqual(len(observed['launches']), 2)

    def test_session_preparation_failure_precedes_graph_start(self):
        driver = self.backend.connectors['fake']
        before_sessions = rows(self.store, 'SELECT id FROM sessions')
        before_native = set(driver.sessions)
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            with patch.object(driver, 'start', side_effect=RuntimeError('synthetic session failure')):
                self.assertEqual(self.dispatch('legal', 'failed-session')[0], 409)
            self.assertFalse(any(call.args[1] == 'start' for call in controller.call_args_list))
        self.assert_no_effects('legal')
        self.assertEqual(rows(self.store, 'SELECT id FROM sessions'), before_sessions)
        self.assertEqual(set(driver.sessions), before_native)
        self.assertEqual(self.dispatch('legal', 'working-session')[0], 201)
        self.assertEqual(len(self.observation('legal')['launches']), 1)

    def test_leased_legacy_session_does_not_start_graph(self):
        _, bots = self.backend.handle('get_bots', {}, {}, None, {})
        worker = next(bot for bot in bots['items'] if bot['name'] == 'graph-worker')
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                    'leased-session')
        _, lease = self.backend.handle('post_session_lease_acquire', {'id': session['id']}, {},
                                       {'holder': 'window'}, {'Idempotency-Key': 'hold-session'})
        case = self.cases['legal']
        body = {'task_id': case['task'], 'task_revision': case['body']['task_revision'],
                'executor': worker['id'], 'bot_version': worker['version'], 'session_id': session['id'],
                'model': 'fixture-model', 'effort': 'low'}
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            with self.assertRaises(APIError) as denied:
                self.backend.handle('post_runs', {}, {}, body, {'Idempotency-Key': 'leased-run'})
            self.assertEqual(denied.exception.status, 409)
            self.assertFalse(any(call.args[1] == 'start' for call in controller.call_args_list))
        self.assert_no_effects('legal')
        self.backend.handle('post_session_lease_release', {'id': session['id']}, {},
                            {'lease_id': lease['lease_id'], 'generation': lease['generation']},
                            {'Idempotency-Key': 'release-session'})
        self.assertEqual(self.backend.handle('post_runs', {}, {}, body,
                                             {'Idempotency-Key': 'released-run'})[0], 201)
        self.assertEqual(len(self.observation('legal')['starts']), 1)

    def test_legacy_session_running_turn_blocks_graph_until_stopped(self):
        _, bots = self.backend.handle('get_bots', {}, {}, None, {})
        worker = next(bot for bot in bots['items'] if bot['name'] == 'graph-worker')
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                    'running-session')
        _, lease = self.backend.handle('post_session_lease_acquire', {'id': session['id']}, {},
                                       {'holder': 'window'}, {'Idempotency-Key': 'running-window'})
        self.store.create_turn('previous-running-turn', session['id'])
        self.backend.handle('post_session_lease_release', {'id': session['id']}, {},
                            {'lease_id': lease['lease_id'], 'generation': lease['generation']},
                            {'Idempotency-Key': 'release-running-window'})
        case = self.cases['legal']
        body = {'task_id': case['task'], 'task_revision': case['body']['task_revision'],
                'executor': worker['id'], 'bot_version': worker['version'], 'session_id': session['id'],
                'model': 'fixture-model', 'effort': 'low'}
        driver = self.backend.connectors['fake']
        before_native = set(driver.sessions)
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            with self.assertRaises(APIError) as denied:
                self.backend.handle('post_runs', {}, {}, body, {'Idempotency-Key': 'turn-busy'})
            self.assertEqual((denied.exception.status, denied.exception.code), (409, 'TURN_STOP_UNCONFIRMED'))
            observed = self.observation('legal')
            busy = tuple(len(observed[key]) for key in ('starts', 'runs', 'launches'))
            busy += (len(set(driver.sessions) - before_native),)
            calls_while_busy = sum(call.args[1] == 'start' for call in controller.call_args_list)

            self.store.transition_turn('previous-running-turn', 'succeeded')
            try:
                released = self.backend.handle('post_runs', {}, {}, body,
                                               {'Idempotency-Key': 'turn-released'})[0]
            except APIError as exc:
                released = exc.status
            observed = self.observation('legal')
            after = tuple(len(observed[key]) for key in ('starts', 'runs', 'launches'))
            self.assertEqual((busy, calls_while_busy, released, after), ((0, 0, 0, 0), 0, 201, (1, 1, 1)))
            self.assertEqual(sum(call.args[1] == 'start' for call in controller.call_args_list), 1)

    def test_role_inbox_reservation_blocks_graph_and_discards_prepared_session(self):
        _, bots = self.backend.handle('get_bots', {}, {}, None, {})
        worker = next(bot for bot in bots['items'] if bot['name'] == 'graph-worker')
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                    'inbox-session')
        inbox = self.backend.inbox.ledger
        with self.store._write():
            item = inbox.enqueue('handoff', 'synthetic-inbox-source', inbox.locate(session['id']))
            inbox.reserve({'id': item}, session['id'])
        driver = self.backend.connectors['fake']
        before_native = set(driver.sessions)
        before_sessions = rows(self.store, 'SELECT id FROM sessions')
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            try:
                status, _ = self.dispatch('legal', 'inbox-busy')
            except APIError as exc:
                status = exc.status
            observed = self.observation('legal')
            busy = tuple(len(observed[key]) for key in ('starts', 'runs', 'launches'))
            busy += (len(set(driver.sessions) - before_native),)
            sessions_while_busy = rows(self.store, 'SELECT id FROM sessions')
            calls_while_busy = sum(call.args[1] == 'start' for call in controller.call_args_list)

            inbox.block(item, 'SYNTHETIC_RELEASE', not_started=True)
            released, _ = self.dispatch('legal', 'inbox-released')
            observed = self.observation('legal')
            after = tuple(len(observed[key]) for key in ('starts', 'runs', 'launches'))
            self.assertEqual((status, busy, calls_while_busy, released, after),
                             (409, (0, 0, 0, 0), 0, 201, (1, 1, 1)))
            self.assertEqual(sessions_while_busy, before_sessions)
            self.assertEqual(sum(call.args[1] == 'start' for call in controller.call_args_list), 1)

    def test_role_later_admission_failure_also_discards_prepared_session(self):
        driver = self.backend.connectors['fake']
        before_native = set(driver.sessions)
        before_sessions = rows(self.store, 'SELECT id FROM sessions')
        before_turns = rows(self.store, 'SELECT id FROM session_turns')
        with patch.object(self.backend.run_stops, 'record_input', side_effect=RuntimeError('synthetic failure')):
            with self.assertRaisesRegex(RuntimeError, 'synthetic failure'):
                self.dispatch('legal', 'later-failure')
        self.assertEqual(rows(self.store, 'SELECT id FROM sessions'), before_sessions)
        self.assertEqual(rows(self.store, 'SELECT id FROM session_turns'), before_turns)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(set(driver.sessions) - before_native, set())

    def test_turn_admission_and_graph_start_hold_one_writer_transaction(self):
        _, bots = self.backend.handle('get_bots', {}, {}, None, {})
        worker = next(bot for bot in bots['items'] if bot['name'] == 'graph-worker')
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                    'raced-session')
        case = self.cases['legal']
        body = {'task_id': case['task'], 'task_revision': case['body']['task_revision'],
                'executor': worker['id'], 'bot_version': worker['version'], 'session_id': session['id'],
                'model': 'fixture-model', 'effort': 'low'}
        other = ledger(self.root / 'data')
        self.addCleanup(other.close)
        entered, finished = threading.Event(), threading.Event()
        result = []

        def compete():
            entered.set()
            try:
                other.create_turn('competing-turn', session['id'])
                result.append('created')
            except StoreError as exc:
                result.append(exc.code)
            finally:
                finished.set()

        original = graph_dispatch._controller
        thread = threading.Thread(target=compete)

        def controller(root, *args, **kwargs):
            if args[0] == 'start':
                thread.start()
                self.assertTrue(entered.wait(3))
                self.assertFalse(finished.wait(.2), 'another writer passed during Graph start')
            return original(root, *args, **kwargs)

        with patch.object(graph_dispatch, '_controller', side_effect=controller), \
                patch('core.backend.dispatching._activate'):
            status, _ = self.backend.handle('post_runs', {}, {}, body, {'Idempotency-Key': 'race-start'})
        self.assertEqual(status, 201)
        self.assertTrue(finished.wait(5))
        thread.join(timeout=5)
        self.assertEqual(result, ['TURN_STOP_UNCONFIRMED'])

    def test_bad_project_binding_and_disabled_graph_fail_closed(self):
        connection = self.backend.m3.graph_builtin
        config = connection.cwd / 'projects.json'
        original = json.loads(config.read_text())
        link = self.workspace / 'symlinked-project'
        link.symlink_to(self.fixture.projects['dispatch-right'], target_is_directory=True)
        cases = [
            {'dispatch-right': '../outside'},
            {'dispatch-right': 'symlinked-project'},
            {'dispatch-right': 'm4-dispatch/dispatch-left'},
            {'dispatch-left': 'm4-dispatch/dispatch-left', 'dispatch-right': 'm4-dispatch/dispatch-left'},
        ]
        for index, binding in enumerate(cases):
            with self.subTest(binding=index):
                write(config.parent, config.name, json.dumps(binding))
                self.assertEqual(self.dispatch('legal', 'bad-' + str(index))[0], 409)
                self.assert_no_effects('legal')
        write(config.parent, config.name, json.dumps(original))
        access = self.store.get_plugin_access('graph')
        self.backend.handle('patch_v1_plugins_id', {'id': 'graph'}, {},
                            {'enabled': False, 'grants': access['grants']},
                            {'If-Match': f'"{access["revision"]}"', 'Idempotency-Key': 'disable-graph'})
        self.assertEqual(self.dispatch('legal', 'disabled')[0], 409)
        self.assert_no_effects('legal')
        access = self.store.get_plugin_access('graph')
        self.backend.handle('patch_v1_plugins_id', {'id': 'graph'}, {},
                            {'enabled': True, 'grants': access['grants']},
                            {'If-Match': f'"{access["revision"]}"', 'Idempotency-Key': 'enable-graph'})
        self.assertEqual(self.dispatch('legal', 'enabled')[0], 201)
        self.assertEqual(len(self.observation('legal')['starts']), 1)

    def test_legacy_run_entry_also_requires_a_real_start(self):
        _, bots = self.backend.handle('get_bots', {}, {}, None, {})
        worker = next(bot for bot in bots['items'] if bot['name'] == 'graph-worker')
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                    'legacy-session')

        def run_input(name):
            case = self.cases[name]
            return {'task_id': case['task'], 'task_revision': case['body']['task_revision'],
                    'executor': worker['id'], 'bot_version': worker['version'], 'session_id': session['id'],
                    'model': 'fixture-model', 'effort': 'low'}

        with self.assertRaises(APIError) as denied:
            self.backend.handle('post_runs', {}, {}, run_input('waiting'), {'Idempotency-Key': 'legacy-wait'})
        self.assertEqual(denied.exception.status, 409)
        self.assert_no_effects('waiting')
        task_before = self.store.get_task(self.cases['legal']['task'])
        barrier = threading.Barrier(2)

        def send():
            barrier.wait(timeout=5)
            return self.backend.handle('post_runs', {}, {}, run_input('legal'),
                                       {'Idempotency-Key': 'legacy-legal'})

        with ThreadPoolExecutor(max_workers=2) as pool:
            result, replay = [future.result(timeout=30) for future in (pool.submit(send), pool.submit(send))]
        self.assertEqual(result, replay)
        status, run = result
        self.assertEqual(status, 201)
        observed = self.observation('legal')
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))
        self.assertEqual(observed['runs'][0]['id'], run['id'])
        self.assertEqual(observed['launches'][0]['run_id'], run['id'])
        self.assertEqual(self.store.get_task(task_before['id']), task_before)


if __name__ == '__main__':
    unittest.main()
