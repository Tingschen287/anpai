"""Exercise Graph projection on the shipped controller, real stdio and local ledger."""
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, ledger
from core.backend.events import rows
from core.plugin_host.host import PluginError
from core.store.sqlite import StoreError
from core.testing.m4_graph_projection import COMMANDS, FOREIGN, GraphProjection
from core.testing.m4_graph_ready import PARENT, control, write

from core.testing.safe_temp import test_directory


class GraphProjectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=test_directory('/private/tmp'))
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
        self.assertEqual(observed, [])  # The host already confirmed this exact observation.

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

    def test_offline_review_applies_saved_observation_once(self):
        self.fixture.setup(COMMANDS)
        self.phase('advance')
        pending, _, _ = self.phase('accepted-open-run')
        self.assertFalse(pending['applied'])
        self.phase('accepted-no-review')
        self.phase('disconnect')
        with patch.object(self.fixture.runtime.host, 'start', side_effect=PluginError('offline')):
            self.fixture.call_host('stop', 'graph')
            self.fixture.record_review()

            self.fixture.current()  # Still readable before the next host retry.
            self.fixture.wait(lambda: self.store.get_task(self.fixture.task)['state'] == 'done')
            projection = self.fixture.current()
            task = self.store.get_task(self.fixture.task)
            self.assertEqual((projection['applied'], projection['blocked_reason'], task['state']),
                             (True, None, 'done'))
            self.assertNotEqual(self.fixture.connection.state, 'running')
            for _ in range(2):
                self.assertEqual(self.fixture.current(), projection)
        applications = rows(self.store, 'SELECT * FROM task_projection_applications WHERE task_id=? AND source_revision=?',
                            self.fixture.task, projection['source_revision'])
        notices = rows(self.store, """SELECT type FROM stream_events WHERE type='task.updated'
                       AND json_extract(data,'$.id')=? AND json_extract(data,'$.state')='done'""", self.fixture.task)
        self.assertEqual((len(applications), len(notices)), (1, 1))

    def test_offline_review_applies_without_plugin_directory_and_repairs_files(self):
        self.fixture.setup(COMMANDS)
        self.phase('advance')
        pending, _, _ = self.phase('accepted-open-run')
        self.phase('accepted-no-review')
        self.assertFalse(pending['applied'])

        runtime = self.fixture.runtime
        refresh = runtime._refresh_graph_bindings
        plugin = self.fixture.plugin
        parked = plugin.with_name('graph-unavailable')

        def assert_closed_once():
            projection = self.fixture.current()
            task = self.store.get_task(self.fixture.task)
            self.assertEqual((projection['applied'], projection['blocked_reason'], task['state']),
                             (True, None, 'done'))
            applications = rows(self.store, 'SELECT * FROM task_projection_applications WHERE task_id=? AND source_revision=?',
                                self.fixture.task, pending['source_revision'])
            notices = rows(self.store, """SELECT type FROM stream_events WHERE type='task.updated'
                           AND json_extract(data,'$.id')=? AND json_extract(data,'$.state')='done'""", self.fixture.task)
            lifecycle = rows(self.store, """SELECT kind FROM lifecycle_events WHERE kind='task.updated'
                             AND json_extract(data,'$.id')=? AND json_extract(data,'$.state')='done'""", self.fixture.task)
            self.assertEqual((len(applications), len(notices), len(lifecycle)), (1, 1, 1))
            return projection

        with patch.object(runtime.host, 'start', side_effect=PluginError('offline')):
            # Keep the background poll from racing the two explicit refreshes.
            with patch.object(runtime, '_refresh_graph_bindings'):
                self.fixture.call_host('stop', 'graph')
                plugin.rename(parked)
                try:
                    for name in ('task-bindings.json', 'task-receipts.json'):
                        (parked / name).unlink(missing_ok=True)
                    self.fixture.record_review()
                    for _ in range(2):
                        try:
                            refresh()
                        except OSError:
                            pass  # The next host poll can retry the unavailable files.
                        projection = assert_closed_once()
                    self.assertNotEqual(self.fixture.connection.state, 'running')
                finally:
                    parked.rename(plugin)
                self.assertFalse((plugin / 'task-bindings.json').exists())
                self.assertFalse((plugin / 'task-receipts.json').exists())

            # Once the directory returns, the real host poll repairs both files.
            self.fixture.wait(lambda: (plugin / 'task-bindings.json').is_file()
                              and (plugin / 'task-receipts.json').is_file())
            self.assertEqual(assert_closed_once(), projection)
            refresh()
            self.assertEqual(assert_closed_once(), projection)
            bindings = json.loads((plugin / 'task-bindings.json').read_text())
            receipts = json.loads((plugin / 'task-receipts.json').read_text())
            self.assertEqual(bindings[self.fixture.task], self.fixture.ref)
            self.assertEqual(receipts[self.fixture.task], {key: projection[key] for key in
                             ('task_id', 'source_ref', 'source_revision', 'source_state', 'state')})

    def test_offline_retry_rechecks_current_grant(self):
        self.fixture.setup(COMMANDS)
        self.phase('advance')
        self.phase('accepted-open-run')
        self.phase('accepted-no-review')
        self.phase('disconnect')
        self.fixture.configure_graph(project=False)
        self.fixture.record_review()
        self.fixture.runtime._refresh_graph_bindings()
        pending = self.fixture.current()
        self.assertEqual((pending['applied'], self.store.get_task(self.fixture.task)['state']),
                         (False, 'waiting'))
        self.fixture.configure_graph()
        self.fixture.wait(lambda: self.store.get_task(self.fixture.task)['state'] == 'done')
        self.assertTrue(self.fixture.current()['applied'])
        self.assertTrue(self.fixture.call('get_v1_plugins_id', id='graph')['runtime'].get('reason'))

    def test_unregistered_source_has_grant_and_cannot_project(self):
        self.fixture.setup(COMMANDS)
        original, task, _ = self.phase('advance')
        access = self.store.get_plugin_access(FOREIGN)
        self.assertTrue(access['enabled'])
        self.assertIn('tasks.project', access['grants'])
        params = {key: original[key] for key in ('task_id', 'source_ref', 'source_revision', 'source_state', 'state')}
        params['source_revision'] += 1
        before = rows(self.store, 'SELECT * FROM task_projection_observations WHERE task_id=?', self.fixture.task)
        self.fixture.send(params, foreign=True, error=-32003)
        with self.assertRaises(StoreError) as denied:
            with self.store._write():
                self.store.graph_projection.observe(FOREIGN, params)
        self.assertEqual(denied.exception.code, 'FORBIDDEN')
        self.assertEqual(self.store.get_task(self.fixture.task), task)
        self.assertEqual(rows(self.store, 'SELECT * FROM task_projection_observations WHERE task_id=?',
                              self.fixture.task), before)

    def test_bulk_bindings_progress_across_connection_budgets(self):
        self.fixture.setup(COMMANDS)
        self.phase('advance')
        data = {'owner_bot': 'fixture-owner', 'change': True, 'title': 'Synthetic bulk task',
                'graph_ref': self.fixture.ref}
        with self.store._write():
            for number in range(4100):
                self.store.create_task(f'bulk-{number:04}', data, 'local')

        connection = self.fixture.connection
        pids = set()
        deadline = time.monotonic() + 90
        changed = time.monotonic()
        count = -1
        while time.monotonic() < deadline:
            if connection.process is not None:
                pids.add(connection.process.pid)
            current = rows(self.store, "SELECT count(*) AS n FROM task_projection_applications WHERE task_id LIKE 'bulk-%'")[0]['n']
            if current != count:
                count, changed = current, time.monotonic()
            if count == 4100:
                break
            if len(pids) >= 3 and time.monotonic() - changed > 8:
                break
            time.sleep(.2)
        self.assertEqual(count, 4100, f'only {count} of 4100 tasks applied across {len(pids)} connections')
        self.assertGreaterEqual(len(pids), 2)
        self.assertEqual(self.store.get_task('bulk-4099')['state'], 'waiting')
        previous_pid = connection.process.pid
        self.fixture.call_host('stop', 'graph')
        self.fixture.wait(lambda: connection.state == 'running' and connection.process.pid != previous_pid)
        def restarted_scan():
            status = self.fixture.read(self.fixture.plugin / 'scan-status.json')
            return status and status.get('pid') == connection.process.pid and status['projections'].get('bulk-4099') == 'settled'
        self.fixture.wait(restarted_scan)
        self.assertEqual(len(rows(self.store, "SELECT task_id FROM task_projection_observations WHERE task_id LIKE 'bulk-%'")), 4100)
        self.assertEqual(len(rows(self.store, "SELECT task_id FROM task_projection_applications WHERE task_id LIKE 'bulk-%'")), 4100)
