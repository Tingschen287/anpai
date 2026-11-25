"""Exercise Graph projection on the shipped controller, real stdio and local ledger."""
from hashlib import sha256
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, ledger
from core.backend.events import rows
from core.testing.m4_graph_projection import COMMANDS, GraphProjection
from core.testing.m4_graph_ready import PARENT, control, write


class GraphProjectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir='/private/tmp')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        data = root / 'data'
        workspace = root / 'workspace'
        workspace.mkdir()
        self.store = ledger(data)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.backend = Backend(self.store, data, {'claude-code': SimpleNamespace(workspace=workspace)})
        self.addCleanup(self.backend.close)
        self.backend.m3.start()
        self.fixture = GraphProjection(SimpleNamespace(backend=self.backend))

    def phase(self, name):
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': name})
        self.assertEqual(self.fixture.settle({'op': 'm4', 'cmd': 'settle'}), {'idle': True})
        raw = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': name})['observation']
        self.assertEqual(raw['direct_writes'], {'sqlite': 0, 'control': 0, 'graph': 0})
        return self.fixture.current(), self.store.get_task(self.fixture.task), raw

    def assert_controller(self, projection):
        target = self.fixture.left
        self.assertEqual(projection['source_ref'], self.fixture.ref)
        self.assertEqual(projection['source_state'], control(target, 'read-node', PARENT)['node']['status'])
        self.assertEqual(projection['source_revision'],
                         max(e['seq'] for e in control(target, 'read-events')['events'] if e['node_id'] == PARENT))

    def test_controller_projection_permissions_and_completion(self):
        f = self.fixture.setup(COMMANDS)
        untouched = [self.store.get_task(f[name]) for name in ('other_task', 'ordinary_task')]
        original, task, raw = self.phase('advance')
        count = raw['observation_count']
        self.assert_controller(original)
        self.assertEqual((original['applied'], original['state'], task['state']), (True, 'waiting', 'waiting'))
        self.fixture.record_review()
        _, submitted, _ = self.phase('duplicate')
        self.assertEqual(submitted['state'], 'waiting')  # A local Review alone cannot close a submitted node.
        self.fixture.review = None

        for desired in ('waiting', 'running', 'done', 'dropped'):
            with self.subTest(desired=desired), self.assertRaises(APIError) as cm:
                self.fixture.call('patch_tasks_id', {'state': desired}, {'If-Match': f'"{task["revision"]}"'},
                                  id=f['task'])
            self.assertEqual((cm.exception.status, cm.exception.code), (409, 'GRAPH_OWNED'))
        with self.assertRaises(APIError) as cm:
            self.fixture.call('patch_tasks_id', {'state': 'running'}, id=f['task'])
        self.assertEqual((cm.exception.status, cm.exception.code), (400, 'INVALID_REQUEST'))

        for name in ('duplicate', 'backwards', 'same-revision-changed', 'wrong-project', 'wrong-node',
                     'unknown-state', 'bad-mapping', 'unregistered', 'disabled', 'revoked'):
            with self.subTest(name=name):
                now, current, raw = self.phase(name)
                self.assertEqual((now, current, raw['observation_count']), (original, task, count))
                self.assertEqual(bool(raw['source_unavailable']), name == 'disconnect')

        trace = self.fixture.audit / 'source.jsonl'
        before = len(trace.read_text().splitlines())
        now, current, raw = self.phase('disconnect')
        self.assertEqual((now, current, raw['observation_count']), (original, task, count))
        self.assertTrue(raw['source_unavailable'])
        self.assertEqual(len(trace.read_text().splitlines()), before)
        now, current, raw = self.phase('reconnect')
        self.assertEqual((now, current, raw['observation_count']), (original, task, count))
        self.assertFalse(raw['source_unavailable'])
        observed = [json.loads(line) for line in trace.read_text().splitlines()[before:]]
        self.assertEqual(observed, [{key: original[key] for key in
                                    ('task_id', 'source_ref', 'source_revision', 'source_state', 'state')}])

        for name in ('accepted-open-run', 'accepted-no-review', 'stale-review', 'independent-review'):
            with self.subTest(name=name):
                current, task, raw = self.phase(name)
                self.assert_controller(current)
                self.assertEqual((current['source_state'], current['state']), ('accepted', 'done'))
                self.assertEqual(raw['observation_count'], count + 1)
                self.assertEqual(raw['open_runs'], int(name == 'accepted-open-run'))
                if name == 'independent-review':
                    self.assertEqual((current['applied'], current['blocked_reason'], task['state']),
                                     (True, None, 'done'))
                    self.assertEqual(raw['review']['task_revision'], task['revision'])
                    self.assertEqual(raw['review']['run_watermark'], raw['run_watermark'])
                    self.assertNotEqual(raw['review']['reviewer'], raw['review']['executor'])
                else:
                    self.assertEqual((current['applied'], current['blocked_reason'], task['state']),
                                     (False, 'REVIEW_REQUIRED', 'waiting'))
                    if name == 'stale-review':
                        self.assertLess(raw['review']['task_revision'], task['revision'])
                        self.assertLess(raw['review']['run_watermark'], raw['run_watermark'])

        applications = rows(self.store, 'SELECT source_revision FROM task_projection_applications WHERE task_id=?',
                            f['task'])
        self.assertEqual(len(applications), count + 1)
        self.assertEqual(max(row['source_revision'] for row in applications), current['source_revision'])
        notices = rows(self.store, """SELECT type FROM stream_events WHERE type='task.updated'
                       AND json_extract(data,'$.id')=? AND json_extract(data,'$.state')='done'""", f['task'])
        self.assertEqual(len(notices), 1)
        self.assertEqual([self.store.get_task(f[name]) for name in ('other_task', 'ordinary_task')], untouched)

    def test_previous_bundled_release_preserves_settings(self):
        fresh = self.fixture.root / 'upgrade' / 'data'
        fresh.mkdir(parents=True)
        prior_store = ledger(fresh)
        self.addCleanup(prior_store.close)
        prior = {'manifest.json': b'previous manifest', 'plugin.py': b'previous entry'}
        previous_hashes = {name: sha256(content).hexdigest() for name, content in prior.items()}
        digest = previous_hashes['manifest.json']
        prior_store.register_plugin('graph', digest, enabled=False, declared_permissions=['events.emit'])
        access = prior_store.update_plugin_access('graph', expected_revision=1, enabled=False,
                                                  grants=['events.emit'])
        for name, content in prior.items():
            write(fresh / 'plugins/graph', name, content.decode())
        write(fresh / 'plugins/graph', 'projects.json', '{}')
        adopted = Backend(prior_store, fresh)
        self.addCleanup(adopted.close)
        with patch('core.backend._m3_runtime._LEGACY_GRAPH', previous_hashes):
            adopted.m3.start()
        after = prior_store.get_plugin_access('graph')
        self.assertIsNotNone(adopted.m3.graph_builtin)
        self.assertNotEqual(after['manifest_hash'], digest)
        self.assertEqual(after['revision'], access['revision'] + 1)
        self.assertEqual((after['enabled'], after['grants']), (False, ['events.emit']))
        self.assertIn('tasks.project', after['declared_permissions'])
        self.assertEqual(json.loads((fresh / 'plugins/graph/projects.json').read_text()), {})
