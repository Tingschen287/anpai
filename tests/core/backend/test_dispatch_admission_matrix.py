"""Compare every lease/turn combination through the real dispatch entry point."""
from pathlib import Path
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, ledger
from core.backend.events import rows
from core.store import StoreError
from core.testing import TestMode, load
from test_tasks import FakeConnector, TaskFixture


LEASES = ('none', 'same_principal', 'other_principal', 'expired_window')
TURNS = ('idle', 'running', 'inbox_reserved')


class MatrixCases:
    def configure_state(self, lease_state, turn_state):
        resource = self.store.lease_status(self.target['id'])['resource_id']
        inbox_id = None
        if turn_state == 'running':
            self.store.create_turn('previous-turn', self.target['id'])
        elif turn_state == 'inbox_reserved':
            inbox = self.backend.inbox.ledger
            with self.store._write():
                inbox_id = inbox.enqueue('handoff', 'synthetic-source', inbox.locate(self.target['id']))
                inbox.reserve({'id': inbox_id}, self.target['id'])
        lease = None
        if lease_state != 'none':
            principal = 'other-owner' if lease_state == 'other_principal' else 'local'
            deadline = '2000-01-01T00:00:00Z' if lease_state == 'expired_window' else '2099-01-01T00:00:00Z'
            lease = self.store.acquire_lease(resource, principal, 'window', deadline)
        return resource, lease, inbox_id

    def release_state(self, lease_state, turn_state, resource, lease, inbox_id):
        if turn_state == 'running':
            self.store.transition_turn('previous-turn', 'succeeded')
        elif turn_state == 'inbox_reserved':
            self.backend.inbox.ledger.block(inbox_id, 'SYNTHETIC_RELEASE', not_started=True)
        if lease_state in ('same_principal', 'other_principal'):
            self.store.release_lease(resource, lease['lease_id'], lease['generation'])

    def call_dispatch(self, key):
        try:
            return self.backend.handle('post_runs', {}, {}, self.body, {'Idempotency-Key': key})[0]
        except APIError as exc:
            return exc.status

    def wait_for_counts(self, expected_runs):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            counts = self.counts()
            if counts[1:3] == (expected_runs, expected_runs):
                return counts
            time.sleep(.02)
        self.fail('dispatch and fake CLI did not reach the expected counts')

    def exercise(self, lease_state, turn_state):
        resource, lease, inbox_id = self.configure_state(lease_state, turn_state)
        self.initial_sessions = set(self.driver.sessions)
        can_dispatch = lease_state in ('none', 'expired_window') and turn_state == 'idle'
        expected = (self.graph_start_count, 1, 1, 0) if can_dispatch else (0, 0, 0, 0)
        with self.controller_calls() as calls:
            status = self.call_dispatch('matrix-initial')
            actual = self.wait_for_counts(int(status == 201))
            self.assertEqual((status, actual), (201 if can_dispatch else 409, expected))
            self.assert_controller_calls(calls, int(can_dispatch))
            retried = None
            if not can_dispatch:
                self.release_state(lease_state, turn_state, resource, lease, inbox_id)
                retry_status = self.call_dispatch('matrix-after-release')
                retry_counts = self.wait_for_counts(1)
                self.assertEqual((retry_status, retry_counts), (201, (self.graph_start_count, 1, 1, 0)))
                self.assert_controller_calls(calls, 1)
                retried = (retry_status, retry_counts)
        print(f'MATRIX {self.kind} {lease_state} {turn_state}: {status} {actual}; retry={retried}', flush=True)


class CountingConnector(FakeConnector):
    def __init__(self, workspace):
        self.workspace, self.sessions, self.sent = workspace, {}, []

    def start(self, session, executor):
        self.sessions[session['id']] = SimpleNamespace(workdir=str((self.workspace / session['workdir']).resolve()))
        return 'native-' + session['id']

    def send(self, turn, text):
        self.sent.append(turn.id)
        turn.finish('succeeded')


class NonGraphAdmissionMatrix(MatrixCases, TaskFixture):
    kind, graph_start_count = 'non_graph', 0

    def open_backend(self):
        self.store = ledger(self.directory)
        self.addCleanup(self.store.close)
        self.driver = CountingConnector(self.directory.parent / 'workspace')
        self.backend = Backend(self.store, self.directory, {'fake': self.driver})
        self.addCleanup(self.backend.close)

    def setUp(self):
        super().setUp()
        owner, worker = self.bot('owner', kind='supervisor'), self.bot('worker')
        self.target, _ = self.session(worker)
        self.task_row = self.task(owner)
        self.body = self.run_input(self.task_row, self.target)

    def counts(self):
        return (0, len(rows(self.store, 'SELECT id FROM runs WHERE task_id=?', self.task_row['id'])),
                len(self.driver.sent), len(set(self.driver.sessions) - self.initial_sessions))

    def controller_calls(self):
        from contextlib import nullcontext
        return nullcontext(None)

    def assert_controller_calls(self, calls, count):
        pass


class GraphAdmissionMatrix(MatrixCases, unittest.TestCase):
    kind, graph_start_count = 'graph', 1

    def setUp(self):
        from core.testing.m4_graph_dispatch import GraphDispatch
        temp = tempfile.TemporaryDirectory(prefix='m4-matrix-', dir='/private/tmp')
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        workspace = root / 'workspace'
        workspace.mkdir()
        config = root / 'test.json'
        config.write_text('{}', encoding='utf-8')
        testmode = TestMode(load(config))
        self.store = ledger(root / 'data')
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, root / 'data', testmode.connectors(self.store, workspace, root / 'data'))
        self.addCleanup(self.backend.close)
        testmode.attach(self.backend)
        self.backend.m3.start()
        testmode.prepare()
        self.fixture = GraphDispatch(testmode)
        cases = self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '03'})
        self.case = cases['legal']
        worker = next(bot for bot in self.backend.handle('get_bots', {}, {}, None, {})[1]['items']
                      if bot['name'] == 'graph-worker')
        self.target = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                        'matrix-session')
        self.body = {'task_id': self.case['task'], 'task_revision': self.case['body']['task_revision'],
                     'executor': worker['id'], 'bot_version': worker['version'], 'session_id': self.target['id'],
                     'model': 'fixture-model', 'effort': 'low'}
        self.driver = self.backend.connectors['fake']

    def counts(self):
        obs = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        return tuple(len(obs[key]) for key in ('starts', 'runs', 'launches')) + (
            len(set(self.driver.sessions) - self.initial_sessions),)

    def controller_calls(self):
        from core.backend import graph_dispatch
        return patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller)

    def assert_controller_calls(self, calls, count):
        self.assertEqual(sum(call.args[1] == 'start' for call in calls.call_args_list), count)

    def test_admission_order_and_lease_reuse(self):
        from core.backend import dispatching, graph_dispatch
        steps, leases, recorded = [], [], []
        self.initial_sessions = set(self.driver.sessions)

        def trace(name, original):
            def call(*args, **kwargs):
                self.assertTrue(self.store._conn.in_transaction)
                steps.append(name)
                if name == 'record_input':
                    recorded.append(args[2])
                result = original(*args, **kwargs)
                if name == 'lease':
                    leases.append(result)
                return result
            return call

        with ExitStack() as stack:
            for obj, method, label in (
                (self.backend.dispatch_ledger, 'check_workdir', 'workdir'),
                (self.backend.dispatch_ledger, 'check_turn_available', 'turn_check'),
                (dispatching, '_lease', 'lease'),
                (self.store, 'create_turn', 'turn'),
                (graph_dispatch, 'start', 'graph_start'),
                (self.backend.run_stops, 'record_input', 'record_input'),
            ):
                stack.enter_context(patch.object(obj, method, side_effect=trace(label, getattr(obj, method))))
            self.assertEqual(self.call_dispatch('ordered'), 201)
            self.assertEqual(self.wait_for_counts(1), (1, 1, 1, 0))
        self.assertEqual(steps, ['workdir', 'turn_check', 'lease', 'turn', 'graph_start', 'record_input'])
        self.assertEqual(recorded, leases)
        self.assertEqual(len(leases), 1)

    def test_failed_admission_stages_roll_back_and_discard_prepared_session(self):
        from core.backend import graph_dispatch
        before_native = set(self.driver.sessions)
        tables = ('sessions', 'input_resources', 'input_leases', 'session_turns', 'runs')
        before = {table: rows(self.store, f'SELECT * FROM {table}') for table in tables}
        stages = (
            (self.backend.dispatch_ledger, 'check_turn_available', StoreError('TURN_STOP_UNCONFIRMED')),
            (self.store, 'acquire_lease', StoreError('CONFLICT')),
            (self.store, 'create_turn', StoreError('TURN_STOP_UNCONFIRMED')),
            (graph_dispatch, 'start', APIError(409, 'CONFLICT')),
        )
        for index, (obj, method, failure) in enumerate(stages):
            with self.subTest(stage=method), self.controller_calls() as calls, \
                    patch.object(obj, method, side_effect=failure):
                status, _ = self.backend.handle(
                    'post_task_dispatch', {'id': self.case['task']}, {}, self.case['body'],
                    {'Idempotency-Key': f'failed-stage-{index}', **self.case['headers']})
                self.assertEqual(status, 409)
                self.assert_controller_calls(calls, 0)
                self.assertEqual({table: rows(self.store, f'SELECT * FROM {table}') for table in tables}, before)
                self.assertEqual(set(self.driver.sessions), before_native)
                self.assertEqual(self.fixture._launches(), [])
        status, _ = self.backend.handle(
            'post_task_dispatch', {'id': self.case['task']}, {}, self.case['body'],
            {'Idempotency-Key': 'after-failures', **self.case['headers']})
        self.assertEqual(status, 201)
        self.assertEqual(self.fixture.settle({'op': 'm4', 'cmd': 'settle'}), {'idle': True})
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))
        self.assertEqual(len(set(self.driver.sessions) - before_native), 1)

    def test_writer_lock_spans_turn_check_and_lease_acquisition(self):
        from core.backend import dispatching
        other = ledger(self.store.path.parent)
        self.addCleanup(other.close)
        entered, finished = threading.Event(), threading.Event()
        results = []

        def compete():
            entered.set()
            try:
                other.create_turn('competing-turn', self.target['id'])
                results.append('created')
            except StoreError as exc:
                results.append(exc.code)
            finally:
                finished.set()

        thread = threading.Thread(target=compete)
        original = self.backend.dispatch_ledger.check_turn_available

        def after_check(*args):
            original(*args)
            thread.start()
            self.assertTrue(entered.wait(3))
            self.assertFalse(finished.wait(.2), 'another writer passed between check and lease')

        with patch.object(self.backend.dispatch_ledger, 'check_turn_available', side_effect=after_check), \
                patch.object(dispatching, '_activate'):
            self.assertEqual(self.call_dispatch('competing-writer'), 201)
        self.assertTrue(finished.wait(5))
        thread.join(timeout=5)
        self.assertEqual(results, ['TURN_STOP_UNCONFIRMED'])

    def test_expired_terminal_lease_still_requires_stop_confirmation(self):
        resource = self.store.lease_status(self.target['id'])['resource_id']
        lease = self.store.acquire_lease(resource, 'local', 'terminal', '2000-01-01T00:00:00Z')
        self.initial_sessions = set(self.driver.sessions)
        with self.controller_calls() as calls:
            self.assertEqual(self.call_dispatch('expired-terminal'), 409)
            self.assertEqual(self.wait_for_counts(0), (0, 0, 0, 0))
            self.assert_controller_calls(calls, 0)
            self.store.release_lease(resource, lease['lease_id'], lease['generation'])
            self.assertEqual(self.call_dispatch('terminal-released'), 201)
            self.assertEqual(self.wait_for_counts(1), (1, 1, 1, 0))
            self.assert_controller_calls(calls, 1)

    def test_graph_does_not_start_or_create_a_test_held_run(self):
        self.initial_sessions = set(self.driver.sessions)
        with self.controller_calls() as calls:
            for status in ('queued', 'running', 'unknown'):
                with self.subTest(held=status):
                    self.backend.probe.hold_status = status
                    self.assertEqual(self.call_dispatch('held-' + status), 409)
                    self.assertEqual(self.wait_for_counts(0), (0, 0, 0, 0))
                    self.assert_controller_calls(calls, 0)
            self.backend.probe.hold_status = None
            self.assertEqual(self.call_dispatch('held-cleared'), 201)
            self.assertEqual(self.wait_for_counts(1), (1, 1, 1, 0))
            self.assert_controller_calls(calls, 1)


def matrix_test(lease_state, turn_state):
    def test(self):
        self.exercise(lease_state, turn_state)
    return test


def turn_guard_test(state, shared, resolved):
    def test(self):
        self.initial_sessions = set(self.driver.sessions)
        sid = self.target['id']
        if shared:
            resource = self.store.lease_status(sid)['resource_id']
            old = self.target
            self.store.create_session('shared-session', old['bot_id'], old['cli'], 'human', old['workdir'],
                                      bot_version=old['bot_version'], cli_session_id='synthetic-shared')
            self.store.link_session_resource('shared-session', resource)
            sid = 'shared-session'
        self.store.create_turn('previous-turn', sid)
        if state != 'running':
            self.store.transition_turn('previous-turn', state)
        if resolved:
            self.store.add_turn_stop_evidence('previous-turn', 'execution_stopped',
                                              {'path': 'synthetic-proof', 'sha256': 'a' * 64})
            self.store.register_principal('synthetic-owner', 'human', 'mac_signed')
            self.store.register_owner('synthetic-owner')
            self.store.resolve_unknown_turn('previous-turn', 'synthetic-owner')
        allowed = shared and resolved
        if allowed:
            self.backend.dispatch_ledger.check_turn_available(self.target['id'], 'probe-turn')
            self.store.create_turn('probe-turn', self.target['id'])
            self.store.transition_turn('probe-turn', 'succeeded')
        else:
            for check in (self.backend.dispatch_ledger.check_turn_available,
                          lambda session_id, turn_id: self.store.create_turn(turn_id, session_id)):
                with self.assertRaises(StoreError) as denied:
                    check(self.target['id'], 'probe-turn')
                self.assertEqual(denied.exception.code, 'TURN_STOP_UNCONFIRMED')
        with self.controller_calls() as calls:
            self.assertEqual(self.call_dispatch('guard-parity'), 201 if allowed else 409)
            self.assertEqual(self.wait_for_counts(int(allowed)), (int(allowed), int(allowed), int(allowed), 0))
            self.assert_controller_calls(calls, int(allowed))
    return test


for matrix_class in (GraphAdmissionMatrix, NonGraphAdmissionMatrix):
    for lease_state in LEASES:
        for turn_state in TURNS:
            name = f'test_{lease_state}_{turn_state}'
            setattr(matrix_class, name, matrix_test(lease_state, turn_state))

for state in ('running', 'cancel_pending', 'unknown'):
    for shared in (False, True):
        name = f'test_turn_guard_{"shared" if shared else "same"}_{state}'
        setattr(GraphAdmissionMatrix, name, turn_guard_test(state, shared, False))
for shared in (False, True):
    name = f'test_turn_guard_{"shared" if shared else "same"}_resolved_unknown'
    setattr(GraphAdmissionMatrix, name, turn_guard_test('unknown', shared, True))
