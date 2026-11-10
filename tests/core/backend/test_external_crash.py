import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from core.api import APIError
from core.backend import Backend, ledger, seed
from core.backend.events import rows
from core.store import StoreError
from core.testing import activate


LIMITS = {'bot': {'tokens': 100, 'runs': 20}, 'source': {'wakeups': 20},
          'thread': {'turns': 20, 'hops': 8}, 'global': {'tokens': 100, 'runs': 20, 'wakeups': 20}}
RESULT = {'draft': 'synthetic draft', 'action': {
    'target': {'kind': 'core'}, 'action': 'notify', 'arguments': {'text': 'synthetic draft'}}}


async def triage(_):
    return {'category': 'notice', 'urgency': 'normal', 'summary': 'filtered summary'}


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.01)
    raise AssertionError('timed out waiting for crash fixture')


def make_backend(root, limits):
    config = root / 'test.json'
    config.write_text('{}')
    test = activate(config, {'ANPAI_TEST_MODE': '1'}, root)
    store = ledger(root)
    connectors = test.connectors(store, root, root)
    backend = Backend(store, root, connectors, m3_config={'triage': triage, 'limits': limits})
    test.attach(backend)
    return store, backend, connectors, test


def crash_child(root, boundary):
    store, backend, connectors, test = make_backend(root, LIMITS)
    store.register_principal('local', 'human', 'mac_signed')
    store.register_owner('local')
    definition = dict(seed.DEFAULT)
    definition['executors'] = [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}]
    definition['listen'] = {'version': 1, 'rules': [{'match': {'source': 'synthetic'}, 'route': 'wake'}]}
    store.create_bot('bot', 'Bot', definition)
    pending = []
    connectors['fake'].send = lambda turn, text: pending.append(turn)
    backend.start()

    def event(key):
        item = backend.intake.receive(source='synthetic', sender_id='sender', dedupe_key=key,
            raw_text='private ' + key, principal='local', trust='external')
        backend.m3.schedule(item['id'])
        return item['id']

    first = event('first')
    turn = wait_for(lambda: pending[0] if pending else None)
    second = event('second')
    wait_for(lambda: store.get_event(second).get('processing', {}).get('reason') == 'QUEUED')
    (root / 'ids.json').write_text(json.dumps({'first': first, 'second': second, 'turn': turn.id}))
    original = test.probe.reached
    def reached(name):
        if name == boundary:
            with (root / 'boundary').open('w') as marker:
                marker.write(name)
                marker.flush()
                os.fsync(marker.fileno())
        original(name)
    test.probe.reached = reached
    test.probe.armed = (boundary, 'exit')
    turn.event('usage', {'input_tokens': 2, 'output_tokens': 3})
    turn.output(json.dumps(RESULT))
    turn.finish('succeeded')
    time.sleep(10)
    raise AssertionError('armed crash boundary did not exit')


class ExternalCrashTests(unittest.TestCase):
    def crash(self, root, boundary):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=str(Path(__file__).resolve().parents[3]))
        result = subprocess.run([sys.executable, __file__, '--crash-child', str(root), boundary],
                                env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 86, result.stderr)
        self.assertEqual((root / 'boundary').read_text(), boundary)
        return json.loads((root / 'ids.json').read_text())

    def assert_first_accounted_once(self, store, ids):
        reports = store.list_event_usage(ids['first'])
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]['execution_id'], ids['turn'])
        self.assertEqual({c['amount'] for c in reports[0]['charges'] if c['metric'] == 'tokens'}, {5})
        self.assertEqual({c['amount'] for c in reports[0]['charges'] if c['metric'] == 'runs'}, {1})
        self.assertEqual(len(store.list_action_invocations(event_id=ids['first'])['items']), 1)

    def test_crash_changed_maximum_blocks_until_accounted_then_rechecks_queue(self):
        cases = [('source', 'wakeups', 1, False), ('global', 'wakeups', 1, False),
                 ('global', 'tokens', 2, False), ('source', 'wakeups', 3, True)]
        for scope, metric, maximum, allowed in cases:
            with self.subTest(scope=scope, metric=metric, maximum=maximum), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                ids = self.crash(root, 'quota_before_commit')
                limits = {name: dict(values) for name, values in LIMITS.items()}
                limits[scope][metric] = maximum
                store, backend, connectors, _ = make_backend(root, limits)
                original = store.record_event_usage
                def fail_usage(*args, **kwargs):
                    raise StoreError('CONFLICT')
                store.record_event_usage = fail_usage
                try:
                    backend.start()
                    self.assertEqual(store.get_event(ids['first'])['processing']['reason'], 'USAGE_UNRECORDED')
                    wait_for(lambda: store.get_event(ids['second'])['processing']['reason'] == '等待未结清用量入账')
                    for method in (backend.intake.turn_finished, backend.intake.drain):
                        asyncio.run_coroutine_threadsafe(method('bot'), backend.m3.loop).result(timeout=5)
                    self.assertEqual(connectors['fake'].external_starts, [])
                    with self.assertRaises(APIError) as error:
                        backend.handle('get_limits', {}, {}, None, {})
                    self.assertEqual((error.exception.status, error.exception.code), (409, 'CONFLICT'))
                    self.assertIn('USAGE_UNRECORDED', error.exception.message)
                    store.record_event_usage = original
                    asyncio.run_coroutine_threadsafe(backend.m3.work.finish(
                        ids['first'], 'bot', ids['turn']), backend.m3.loop).result(timeout=5)
                    self.assert_first_accounted_once(store, ids)
                    report = store.list_event_usage(ids['first'])[0]
                    old = next(c for c in report['charges'] if c['scope'] == scope and c['metric'] == metric)
                    self.assertEqual(old['maximum'], LIMITS[scope][metric])
                    if allowed:
                        wait_for(lambda: store.list_action_invocations(event_id=ids['second'])['items'])
                        second_report = store.list_event_usage(ids['second'])[0]
                        self.assertEqual(next(c['maximum'] for c in second_report['charges']
                                              if c['scope'] == scope and c['metric'] == metric), maximum)
                        self.assertEqual(len(connectors['fake'].external_starts), 1)
                    else:
                        self.assertEqual(store.get_event(ids['second'])['processing']['status'], 'limited')
                        self.assertEqual(connectors['fake'].external_starts, [])
                    self.assertEqual(backend.handle('get_limits', {}, {}, None, {})[0], 200)
                finally:
                    backend.close()
                    store.close()

    def test_real_exit_at_each_usage_and_draft_boundary_recovers_once(self):
        for boundary in ('quota_before_commit', 'quota_committed', 'draft_committed'):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                ids = self.crash(root, boundary)
                store, backend, connectors, _ = make_backend(root, LIMITS)
                try:
                    backend.start()
                    wait_for(lambda: store.list_action_invocations(event_id=ids['second'])['items'])
                    self.assert_first_accounted_once(store, ids)
                    self.assertEqual(len(store.list_event_usage(ids['second'])), 1)
                    self.assertEqual(len(connectors['fake'].external_starts), 1)
                    self.assertEqual(next(x['used'] for x in store.list_limits()
                                          if x['scope'] == 'global' and x['metric'] == 'tokens'), 10)
                finally:
                    backend.close()
                    store.close()


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--crash-child':
        crash_child(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
