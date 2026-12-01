"""Exercise the shipped Graph process, true projectctl and the real Event ledger."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.backend import Backend, ledger
from core.testing.m4_graph_ready import CONTROLLER, GraphReady, PARENT, TARGET, control, write, write_project
from plugins.graph import plugin

from core.testing.safe_temp import test_directory


class ControllerBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_configured_graph_does_not_read_ancestor(self):
        with tempfile.TemporaryDirectory(dir=test_directory('/tmp')) as path:
            parent = Path(path)
            write(parent, 'work-graph.yaml', '{}')
            child = parent / 'nested'
            child.mkdir()
            with patch.object(plugin, 'read_projectctl') as read:
                with self.assertRaisesRegex(ValueError, 'has no regular work-graph.yaml'):
                    await plugin.project_summary('controller', 'project', child)
                read.assert_not_awaited()


class GraphReadyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=test_directory('/tmp'))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.store = self.backend = None
        self.addCleanup(self.stop)
        self.start(fresh=True)

    def start(self, *, fresh=False):
        data = self.root / 'data'
        self.store = ledger(data)
        if fresh:
            self.store.register_principal('local', 'human', 'mac_signed')
            self.store.register_owner('local')
        self.backend = Backend(self.store, data,
                               {'claude-code': SimpleNamespace(workspace=self.workspace)})
        self.backend.m3.start()
        self.fixture = GraphReady(SimpleNamespace(backend=self.backend))

    def stop(self):
        if self.backend is not None:
            self.backend.close()
            self.backend = None
        if self.store is not None:
            self.store.close()
            self.store = None

    def step(self, phase):
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': phase})
        self.assertEqual(self.fixture.settle({'op': 'm4', 'cmd': 'settle'}), {'idle': True})

    def setup_projects(self):
        return self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '02'})

    def readiness(self):
        _, result = self.backend.handle('get_events', {}, {}, None, {})
        ready = [event for event in result['items'] if event['source'] == 'graph']
        return [(event, json.loads(self.backend.intake.event_text(event))) for event in ready]

    def assert_next(self, config, key, expected):
        project = self.root / config['projects'][config[key]['project']]
        ready = [row['id'] for row in control(project, 'next')]
        self.assertEqual(ready, expected)

    def scan_after(self, after):
        path = self.fixture.plugin_dir / 'scan-status.json'
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                status = json.loads(path.read_bytes())
                if status['started_ns'] >= after:
                    return status
            except FileNotFoundError:
                pass
            time.sleep(.05)
        self.fail('Graph did not complete a scan after the fixture changed')

    def test_passive_scan_requires_acceptance_and_deduplicates_on_restart(self):
        _, plugins = self.backend.handle('get_plugins', {}, {}, None, {})
        self.assertIn('graph', {row['id'] for row in plugins['items']})
        config = self.setup_projects()
        self.assertNotEqual(config['left']['project'], config['right']['project'])
        self.assertEqual(config['left']['node'], config['right']['node'])

        self.step('submitted')
        left = self.fixture.projects['graph-left']
        events = control(left, 'read-events')['events']
        self.assertIn('node_submitted', {row['event_type'] for row in events})
        self.assert_next(config, 'left', [])
        self.assert_next(config, 'right', [])
        self.assertEqual(self.readiness(), [])

        self.step('accepted')
        events = control(left, 'read-events')['events']
        actors = {row['event_type']: row['actor']['id'] for row in events if row['node_id'] == PARENT}
        self.assertNotEqual(actors['node_accepted'], actors['node_submitted'])
        self.assert_next(config, 'left', [TARGET])
        self.assert_next(config, 'right', [])
        initial = self.readiness()
        [(event, body)] = initial
        self.assertTrue(event['id'])
        self.assertEqual(event['dedupe_key'], 'node.ready:graph-left:followup')
        self.assertEqual(body, {'kind': 'node.ready', 'graph_ref': config['left']})
        self.assertEqual(self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'ready'}),
                         {'observation': [event]})

        self.step('refresh')
        self.assertEqual(self.readiness(), initial)
        old_host = self.backend.m3.host.connections['graph']
        self.stop()
        self.assertTrue(old_host.reaped)
        self.start()
        self.assertTrue(self.fixture.restore())
        self.step('restart')
        # initialize plus a fresh event.emit RPC reached this restarted host.
        self.assertEqual(len(self.backend.m3.host.connections['graph'].used), 2)
        self.assertEqual(self.readiness(), initial)

    def test_failed_next_does_not_emit_and_can_recover(self):
        self.setup_projects()
        broken = self.workspace / 'missing-goal'
        healthy = self.workspace / 'healthy-graph'
        for root in (healthy, broken):
            write_project(root, root.name)
            control(root, 'init', '--actor', 'fixture-planner')
        goal = broken / f'3.prompts/goals/{PARENT}.md'
        goal.unlink()
        run = subprocess.run(
            [sys.executable, '-I', '-B', str(CONTROLLER), '--project', str(broken), '--format', 'json', 'next'],
            capture_output=True, timeout=10,
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn(goal.name, json.loads(run.stdout)['error'])

        connection = self.backend.m3.host.connections['graph']
        used = set(connection.used)
        write(self.fixture.plugin_dir, 'projects.json', json.dumps({root.name: root.name for root in (healthy, broken)}))
        status = self.scan_after(time.monotonic_ns())
        self.assertEqual(self.readiness(), [])
        self.assertEqual(connection.used, used)
        self.assertEqual(status['projects']['missing-goal'], 'unavailable')
        self.assertEqual(status['controller_errors']['missing-goal'], {'command': 'next', 'exit_code': 1})

        goal.write_text('# Synthetic goal\n', encoding='utf-8')
        status = self.scan_after(time.monotonic_ns())
        self.assertEqual(status['projects'], dict.fromkeys(('healthy-graph', 'missing-goal'), 'settled'))
        self.assertCountEqual([event['dedupe_key'] for event, _ in self.readiness()],
                              ['node.ready:healthy-graph:build', 'node.ready:missing-goal:build'])

    def test_invalid_binding_and_symlink_are_rejected(self):
        self.setup_projects()
        config = self.fixture.plugin_dir / 'projects.json'
        link = self.workspace / 'linked'
        link.symlink_to(self.fixture.projects['graph-left'], target_is_directory=True)
        for binding, expected in (({'wrong-id': 'm4-graph-ready/graph-left'}, {'wrong-id': 'unavailable'}),
                                  ({'graph-left': 'linked'}, {'@configuration': 'unavailable'})):
            with self.subTest(binding=binding):
                write(config.parent, config.name, json.dumps(binding))
                self.assertEqual(self.scan_after(time.monotonic_ns())['projects'], expected)
        self.assertEqual(self.readiness(), [])

    def test_custom_plugin_cannot_claim_graph_source(self):
        self.stop()
        custom = self.root / 'custom'
        fake = custom / 'graph'
        fake.mkdir(parents=True)
        shipped = Path(__file__).resolve().parents[3] / 'plugins/graph'
        for name in ('manifest.json', 'plugin.py'):
            write(fake, name, (shipped / name).read_text())
        data = self.root / 'data'
        self.store = ledger(data)
        self.backend = Backend(self.store, data, m3_config={
            'plugin_dir': custom, 'plugin_sources': {'graph': ['graph']},
        })
        self.backend.m3.start()
        runtime = self.backend.m3
        self.assertTrue(runtime.host.connections['graph'].load_error)
        self.assertIsNone(runtime.graph_builtin)
        self.assertEqual(runtime.authorize('graph').sources, frozenset())
