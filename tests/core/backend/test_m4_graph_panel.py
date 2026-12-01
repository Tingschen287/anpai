"""Bounded Graph panel through the shipped plugin, host and controller."""
import io
import http.client
import json
import os
import select
import sys
import tempfile
import threading
import unittest
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.api import APIError, LocalService
from core.backend import Backend, ledger
from core.testing.m4_graph_ready import control, write, write_project
from plugins.graph import plugin

from core.testing.safe_temp import test_directory


OTHER_PANEL = {'id': 'status', 'title': 'Other', 'slot': 'right', 'kind': 'list',
               'data': {'items': [{'id': 'ready', 'label': 'Ready'}]}}
OTHER_PEER = '''\
import json, sys
def send(value):
    print(json.dumps(value), flush=True)
for line in sys.stdin:
    packet = json.loads(line)
    if packet.get('method') == 'initialize':
        send({'jsonrpc': '2.0', 'id': packet['id'], 'result': {'protocol_version': 1, 'capabilities': []}})
        send({'jsonrpc': '2.0', 'id': 9000, 'method': 'panel.update', 'params': %s})
    elif packet.get('method') == 'shutdown':
        send({'jsonrpc': '2.0', 'id': packet['id'], 'result': {'accepted': True}})
        break
''' % repr(OTHER_PANEL)

# Run the shipped Graph module with a controlled poll clock. Each completed
# scan signals the test; the next scan starts only after the test sends a tick.
GRAPH_CLOCK = '''\
import asyncio, os, runpy, sys
ticks = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK)
completed = os.open(sys.argv[2], os.O_WRONLY | os.O_NONBLOCK)
module = runpy.run_path('plugin.py', run_name='graph_test_clock')

class Clock:
    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, seconds):
        os.write(completed, b'x')
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        def receive():
            try:
                os.read(ticks, 1)
            except BlockingIOError:
                return
            if not ready.done():
                ready.set_result(None)
        loop.add_reader(ticks, receive)
        try:
            await ready
        finally:
            loop.remove_reader(ticks)

module['Graph'].poll.__globals__['asyncio'] = Clock()
asyncio.run(module['main'](*sys.argv[3:]))
'''


class PanelBoundTests(unittest.IsolatedAsyncioTestCase):
    async def test_updates_are_sorted_bounded_and_skipped_without_permission(self):
        graph = plugin.Graph('controller', Path('/private/tmp'), io.BytesIO())
        graph.request = AsyncMock(return_value={'accepted': True})
        projects = {f'project-{i:03}': Path('/private/tmp') for i in reversed(range(60))}
        summaries = {project: {'project': {'short_name': project}, 'graph': {}, 'event_cursor': None}
                     for project in projects}
        with patch.object(plugin, 'task_file', return_value={'enabled': True}):
            await graph.publish_panel(projects, summaries)
            await graph.publish_panel(projects, summaries)
        graph.request.assert_awaited_once()
        panel = graph.request.await_args.args[1]
        self.assertEqual(panel['id'], 'directory')
        self.assertEqual(len(panel['data']['items']), 50)
        self.assertEqual([row['id'] for row in panel['data']['items']], sorted(projects)[:50])
        with patch.object(plugin, 'task_file', return_value={'enabled': True}):
            summaries['project-059']['event_cursor'] = 'synthetic-graph-change'
            await graph.publish_panel(projects, summaries)
        self.assertEqual(graph.request.await_count, 2)
        self.assertEqual(graph.request.await_args.args, ('panel.update', panel))
        with patch.object(plugin, 'task_file', return_value={'enabled': False}):
            await graph.publish_panel(projects, summaries)
        self.assertIsNone(graph.published_panel)
        self.assertEqual(graph.request.await_count, 2)


class GraphPanelHostTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=test_directory('/private/tmp'))
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        other = self.root / 'data/plugins/other'
        descriptor = {key: OTHER_PANEL[key] for key in ('id', 'title', 'slot', 'kind')}
        manifest = {'id': 'other', 'name': 'Other', 'version': '1.0', 'run': [sys.executable, '-B', 'plugin.py'],
                    'activation': ['startup'], 'events': [], 'panels': [descriptor], 'actions': [],
                    'permissions': ['panels.update'], 'subscriptions': []}
        write(other, 'manifest.json', json.dumps(manifest))
        write(other, 'plugin.py', OTHER_PEER)
        self.store = ledger(self.root / 'data')
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.backend = Backend(self.store, self.root / 'data',
                               {'claude-code': SimpleNamespace(workspace=self.workspace)})
        self.addCleanup(self.backend.close)
        self.backend.m3.start()
        self.panel_dir = self.root / 'data/plugins/graph'
        self.service = LocalService(self.root / 'data', backend=self.backend,
                                    events=self.backend.events).start()
        self.addCleanup(self.service.close)

    def settings(self, enabled, grants, key, plugin_id='graph'):
        access = self.store.get_plugin_access(plugin_id)
        return self.backend.handle('patch_v1_plugins_id', {'id': plugin_id}, {},
                                   {'enabled': enabled, 'grants': grants},
                                   {'If-Match': f'"{access["revision"]}"', 'Idempotency-Key': key})

    def panel(self):
        return self.backend.handle('get_plugins_id_panels_panel',
                                   {'id': 'graph', 'panel': 'directory'}, {}, None, {})

    def http_get(self, path):
        client = http.client.HTTPConnection(*self.service.address, timeout=10)
        try:
            client.request('GET', path, headers={'Authorization': 'Bearer ' + self.service.token})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def http_panel(self):
        return self.http_get('/v1/plugins/graph/panels/directory')

    def read_sidebar(self):
        status, page = self.http_get('/v1/plugins?limit=100')
        self.assertEqual(status, 200)
        panels = {}
        for item in page['items']:
            if item['enabled']:
                for descriptor in item['panels']:
                    status, panel = self.http_get(f"/v1/plugins/{item['id']}/panels/{descriptor['id']}")
                    self.assertIn(status, (200, 404))
                    if status == 200:
                        panels[(item['id'], descriptor['id'])] = panel
        return panels

    def test_real_plugin_panel_and_grant_revocation(self):
        other_ready = threading.Event()
        host = self.backend.m3.host
        panel_handler = host.handlers['panel.update']

        async def observe_panel(plugin_id, params, authorization):
            result = await panel_handler(plugin_id, params, authorization)
            if plugin_id == 'other' and params == OTHER_PANEL:
                other_ready.set()
            return result

        handler_patch = patch.dict(host.handlers, {'panel.update': observe_panel})
        handler_patch.start()
        self.addCleanup(handler_patch.stop)

        ticks, completed = self.root / 'graph-ticks', self.root / 'graph-scans'
        os.mkfifo(ticks)
        os.mkfifo(completed)
        tick_fd = os.open(ticks, os.O_RDWR | os.O_NONBLOCK)
        completed_fd = os.open(completed, os.O_RDWR | os.O_NONBLOCK)

        def close_clock():
            try:
                self.backend.close()
            finally:
                os.close(tick_fd)
                os.close(completed_fd)
        self.addCleanup(close_clock)

        driver = self.root / 'graph-test-clock.py'
        driver.write_text(GRAPH_CLOCK)
        connection = host.connections['graph']
        controller, workspace = connection.manifest['run'][-2:]
        connection.manifest['run'] = [sys.executable, '-I', '-B', str(driver),
                                      str(ticks), str(completed), controller, workspace]

        def scan_complete():
            ready, _, _ = select.select([completed_fd], [], [], 30)
            if not ready:
                # A descheduled test thread may resume after the scan completed.
                ready, _, _ = select.select([completed_fd], [], [], 0)
            self.assertTrue(ready, f"Graph scan did not finish: {host.status('graph')}")
            self.assertEqual(os.read(completed_fd, 1), b'x')

        def next_scan():
            os.write(tick_fd, b'x')
            scan_complete()

        self.settings(True, ['panels.update'], 'other-enable', plugin_id='other')
        self.assertTrue(other_ready.wait(30) or other_ready.is_set(), 'other panel did not update')
        self.assertEqual(self.store.stream_panel('other', 'status'), OTHER_PANEL)
        for project in ('graph-alpha', 'graph-beta', 'graph-third'):
            path = self.workspace / project
            write_project(path, project)
            if project == 'graph-alpha':
                readme = path / 'README.md'
                readme.write_text(readme.read_text().replace('stage: design', 'name_zh: Alpha\nstage: design'))
            control(path, 'init', '--actor', 'fixture-planner')
        config = self.panel_dir / 'projects.json'
        write(config.parent, config.name, json.dumps({'graph-beta': 'graph-beta', 'graph-alpha': 'graph-alpha',
                                                    'wrong-id': 'graph-third'}))
        self.settings(True, ['events.emit', 'panels.update'], 'panel-enable')
        expected = [{'id': 'graph-alpha', 'label': 'Alpha'}, {'id': 'graph-beta', 'label': 'graph-beta'}]
        scan_complete()
        status, panel = self.panel()
        self.assertEqual((status, panel['data']['items']), (200, expected))
        self.assertEqual(self.http_panel(), (200, panel))
        self.assertEqual(self.read_sidebar(), {('graph', 'directory'): panel, ('other', 'status'): OTHER_PANEL})
        watermark = self.store.stream_high_watermark()
        control(self.workspace / 'graph-alpha', 'start', 'build', '--actor', 'fixture-worker',
                '--model', 'fixture-model')
        next_scan()
        expected_update = {'plugin_id': 'graph', 'panel': panel}
        updated = self.store.stream_events(after=watermark)['items']
        self.assertEqual([item['data'] for item in updated if item['type'] == 'panel.updated'],
                         [expected_update])
        watermark = self.store.stream_high_watermark()
        next_scan()
        self.assertFalse(any(item['type'] == 'panel.updated'
                             for item in self.store.stream_events(after=watermark)['items']))

        with patch.object(self.backend.m3, 'graph_builtin', None), self.assertRaises(APIError) as error:
            self.panel()
        self.assertEqual((error.exception.status, error.exception.code), (403, 'FORBIDDEN'))

        self.settings(True, ['events.emit'], 'panel-revoke')
        with self.assertRaises(APIError) as error:
            self.panel()
        self.assertEqual((error.exception.status, error.exception.code), (403, 'FORBIDDEN'))
        self.assertEqual(self.http_panel()[0], 403)
        self.assertEqual(self.read_sidebar(), {('other', 'status'): OTHER_PANEL})
        write(config.parent, config.name, json.dumps({'graph-beta': 'graph-beta'}))
        next_scan()
        self.assertEqual(self.store.stream_panel('graph', 'directory'), panel)

        self.settings(True, ['events.emit', 'panels.update'], 'panel-regrant')
        next_scan()
        self.assertEqual(self.store.stream_panel('graph', 'directory')['data']['items'], expected[1:])
        self.settings(False, ['events.emit', 'panels.update'], 'panel-disable')
        with self.assertRaises(APIError) as error:
            self.panel()
        self.assertEqual((error.exception.status, error.exception.code), (403, 'FORBIDDEN'))
        self.assertEqual(self.http_panel()[0], 403)
        self.assertEqual(self.read_sidebar(), {('other', 'status'): OTHER_PANEL})

    def test_upgrade_previous_bundled_release_preserves_permissions(self):
        data = self.root / 'upgrade'
        store = ledger(data)
        self.addCleanup(store.close)
        previous = {'manifest.json': b'previous graph manifest', 'plugin.py': b'previous graph entry'}
        digests = {name: sha256(body).hexdigest() for name, body in previous.items()}
        store.register_plugin('graph', digests['manifest.json'], enabled=False,
                              declared_permissions=['events.emit', 'tasks.project'])
        old = store.update_plugin_access('graph', expected_revision=1, enabled=False,
                                         grants=['events.emit', 'tasks.project'])
        for name, body in previous.items():
            write(data / 'plugins/graph', name, body.decode())
        write(data / 'plugins/graph', 'projects.json', '{}')
        backend = Backend(store, data)
        self.addCleanup(backend.close)
        with patch('core.backend._m3_runtime._PREVIOUS_GRAPH', digests):
            backend.m3.start()
        new = store.get_plugin_access('graph')
        self.assertIsNotNone(backend.m3.graph_builtin)
        self.assertEqual((new['enabled'], new['grants']), (old['enabled'], old['grants']))
        self.assertEqual(new['revision'], old['revision'] + 1)
        self.assertIn('panels.update', new['declared_permissions'])
        self.assertEqual(json.loads((data / 'plugins/graph/projects.json').read_text()), {})


if __name__ == '__main__':
    unittest.main()
