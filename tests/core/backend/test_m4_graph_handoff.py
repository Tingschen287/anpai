"""Graph handoffs exercise real controller checks in /private/tmp projects."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from core.backend import Backend, graph_dispatch, graph_handoff, ledger
from core.testing import TestMode, load
from core.testing.m4_graph_handoff import GraphHandoff
from core.testing.m4_graph_ready import CONTROLLER, control, write, write_project


class GraphHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='m4-handoff-', dir='/private/tmp')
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
        self.fixture = GraphHandoff(self.testmode)
        self.cases = self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '04'})

    def observe(self, name):
        return self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': name})['observation']

    def test_success_failure_wrong_actor_stale_and_replay(self):
        passed = self.observe('pass')
        self.assertEqual((len(passed['checks']), len(passed['submits']), passed['state']), (1, 1, 'submitted'))
        submit = passed['submits'][0]
        self.assertLess(passed['checks'][0]['order'], submit['order'])
        self.assertEqual(submit['handoff_id'], self.cases['pass']['handoff_id'])
        for path, digest in submit['artifact_sha256'].items():
            self.assertEqual(hashlib.sha256((self.root / path).read_bytes()).hexdigest(), digest)
        for name in ('fail', 'wrong-actor', 'stale-attempt', 'replay'):
            self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': name})
            result = self.observe(name)
            self.assertEqual(result['submits'], [], name)
            self.assertEqual(result['accepts'], [], name)
            if name == 'fail':
                self.assertEqual((len(result['checks']), result['checks'][0]['result'], result['state']),
                                 (1, 'verification_failed', 'running'))
                case = self.cases[name]
                with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as ctl:
                    self.assertFalse(graph_handoff.submit(self.backend, case['run_id'],
                                                          self.cases['pass']['handoff_id']))
                    ctl.assert_not_called()
                self.assertFalse(graph_handoff.submit(self.backend, case['run_id'],
                                                      graph_handoff.handoff_id(self.backend, case['run_id'])))
                self.assertEqual(len(self.observe(name)['checks']), 1)
            elif name != 'replay':
                self.assertEqual((result['checks'], result['state']), ([], 'running'))
                self.assertEqual(control(self.fixture.project(self.cases[name]), 'read-node', 'build')
                                 ['node']['attempts'][-1]['attempt'], 2)

    def test_concurrent_replay_claims_run_once_and_uses_persisted_binding(self):
        with patch.object(graph_handoff, 'submit_finished', return_value=False):
            self.fixture.run_case('fail')
        case = self.cases['fail']
        write(self.fixture.project(case), '2.code/build.txt', 'Synthetic artifact\n')
        mid = graph_handoff.handoff_id(self.backend, case['run_id'])
        receipt = self.backend.dispatch_ledger.graph_run(case['run_id'])
        barrier = threading.Barrier(2)

        def submit():
            barrier.wait(timeout=5)
            return graph_handoff.submit(self.backend, case['run_id'], mid)

        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as ctl:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(submit) for _ in range(2)]
                self.assertEqual(sorted(f.result(timeout=30) for f in futures), [False, True])
            submits = [c for c in ctl.call_args_list if c.args[1] == 'submit']
        self.assertEqual(len(submits), 1)
        argv = submits[0].args
        self.assertEqual(argv[argv.index('--expected-attempt') + 1], str(receipt['attempt']))
        self.assertEqual(argv[argv.index('--expected-start-event-id') + 1], receipt['event_id'])
        self.assertEqual(argv[argv.index('--summary') + 1], mid)
        result = self.observe('fail')
        self.assertEqual((len(result['checks']), len(result['submits']), result['state']), (1, 1, 'submitted'))


class ControllerAttemptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='m4-attempt-', dir='/private/tmp')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'synthetic-project'
        write_project(self.root, 'synthetic-project')

    def start(self):
        control(self.root, 'init', '--actor', 'fixture-planner')
        started = control(self.root, 'start', 'build', '--actor', 'fixture-worker', '--model', 'fixture-model')
        write(self.root, '2.code/build.txt', 'Synthetic artifact\n')
        write(self.root, '4.eval/loops/build.md', 'Synthetic work completed\n')
        return started

    def cli(self, *args):
        return subprocess.run([sys.executable, '-I', '-B', str(CONTROLLER), '--project', str(self.root),
                               '--format', 'json', *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=30, check=False)

    def events(self):
        return (self.root / '4.eval/control/events.jsonl').read_bytes()

    def test_mismatches_reject_before_evidence_or_events(self):
        graph_file = self.root / 'work-graph.yaml'
        graph = json.loads(graph_file.read_text())
        graph['nodes'][1]['depends_on'] = []
        for node in graph['nodes']:
            node['write_scope'][0] = node['deliverables'][0]
        graph_file.write_text(json.dumps(graph))
        started = self.start()
        other = control(self.root, 'start', 'followup', '--actor', 'fixture-worker', '--model', 'fixture-model')
        self.assertEqual(other['attempt'], started['attempt'])
        before = self.events()
        base = ('submit', 'build', '--actor', 'fixture-worker', '--summary', 'Synthetic handoff')
        bad = [('--expected-attempt', '2'), ('--expected-start-event-id', 'wrong-event'),
               ('--expected-attempt', '1', '--expected-start-event-id', 'wrong-event')]
        for values in bad:
            with self.subTest(values=values):
                result = self.cli(*base, *values)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.events(), before)
                self.assertFalse((self.root / '4.eval/control/evidence').exists())
        wrong_actor = self.cli('submit', 'build', '--actor', 'fixture-other', '--summary', 'wrong',
                               '--expected-attempt', '1', '--expected-start-event-id', started['event_id'])
        wrong_node = self.cli('submit', 'followup', '--actor', 'fixture-worker', '--summary', 'wrong',
                              '--expected-attempt', '1', '--expected-start-event-id', started['event_id'])
        self.assertNotEqual(wrong_actor.returncode, 0)
        self.assertNotEqual(wrong_node.returncode, 0)
        self.assertEqual(self.events(), before)
        self.assertFalse((self.root / '4.eval/control/evidence').exists())
        good = self.cli(*base, '--expected-attempt', '1', '--expected-start-event-id', started['event_id'])
        self.assertEqual(good.returncode, 0, good.stdout.decode())

    def test_old_attempt_is_rejected_after_same_actor_rework(self):
        old = self.start()
        control(self.root, 'submit', 'build', '--actor', 'fixture-worker', '--summary', 'First result')
        write(self.root, '4.eval/reports/review.md', 'Synthetic rework\n')
        control(self.root, 'review', 'build', '--decision', 'rework', '--reviewer', 'fixture-reviewer',
                '--route-class', 'balanced', '--model', 'fixture-model', '--report', '4.eval/reports/review.md',
                '--reason', 'Rework', '--blocker', 'Revision')
        new = control(self.root, 'start', 'build', '--actor', 'fixture-worker', '--model', 'fixture-model')
        write(self.root, '4.eval/loops/build.md', 'Synthetic attempt two\n')
        self.assertEqual((old['attempt'], new['attempt']), (1, 2))
        before = self.events()
        evidence = set((self.root / '4.eval/control/evidence').rglob('*'))
        for values in (('--expected-attempt', '1'), ('--expected-start-event-id', old['event_id']),
                       ('--expected-attempt', '1', '--expected-start-event-id', old['event_id'])):
            self.assertNotEqual(self.cli('submit', 'build', '--actor', 'fixture-worker', '--summary', 'Stale',
                                         *values).returncode, 0)
            self.assertEqual(self.events(), before)
            self.assertEqual(set((self.root / '4.eval/control/evidence').rglob('*')), evidence)
        self.assertEqual(control(self.root, 'read-node', 'build')['node']['status'], 'running')

    def test_changed_start_during_check_rejects_submission(self):
        graph_file = self.root / 'work-graph.yaml'
        graph = json.loads(graph_file.read_text())
        graph['nodes'][0]['verification']['commands'] = [
            'touch 4.eval/check-started; while [ ! -f 4.eval/check-release ]; do sleep 0.05; done']
        graph_file.write_text(json.dumps(graph))
        started = self.start()
        proc = subprocess.Popen([sys.executable, '-I', '-B', str(CONTROLLER), '--project', str(self.root),
                                '--format', 'json', 'submit', 'build', '--actor', 'fixture-worker',
                                '--summary', 'Stale during check', '--expected-attempt', '1',
                                '--expected-start-event-id', started['event_id']],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        deadline = time.monotonic() + 15
        while not (self.root / '4.eval/check-started').exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue((self.root / '4.eval/check-started').exists())
        control(self.root, 'block', 'build', '--actor', 'fixture-worker', '--reason', 'Fixture pause',
                '--required-action', 'Restart')
        control(self.root, 'resume', 'build', '--actor', 'fixture-planner', '--reason', 'Fixture resume')
        second = control(self.root, 'start', 'build', '--actor', 'fixture-worker', '--model', 'fixture-model')
        self.assertEqual(second['attempt'], 2)
        before = self.events()
        write(self.root, '4.eval/check-release', 'release\n')
        stdout, _ = proc.communicate(timeout=20)
        self.assertNotEqual(proc.returncode, 0, stdout.decode())
        self.assertEqual(self.events(), before)
        self.assertEqual(control(self.root, 'read-node', 'build')['node']['status'], 'running')

    def test_old_cli_without_expectations_still_submits(self):
        self.start()
        result = self.cli('submit', 'build', '--actor', 'fixture-worker', '--summary', 'Legacy')
        self.assertEqual(result.returncode, 0, result.stdout.decode())
        self.assertEqual(json.loads(result.stdout)['result']['state'], 'submitted')

    def test_legacy_help_does_not_expose_integration_options(self):
        result = self.cli('submit', '--help')
        self.assertEqual(result.returncode, 0)
        self.assertNotIn(b'--expected-attempt', result.stdout)
        self.assertNotIn(b'--expected-start-event-id', result.stdout)
