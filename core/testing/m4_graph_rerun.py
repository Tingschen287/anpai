"""Point 05: drive the real window action, controller, fake CLI, and handoff."""
import json
from pathlib import Path

from .safe_temp import isolated_fixture
import threading

from core.backend import graph_dispatch

from .fake_claude import write_private
from .m4_graph_dispatch import GraphDispatch
from .m4_graph_handoff import GraphHandoff
from .m4_graph_ready import control, write, write_project


class GraphRerun(GraphHandoff, GraphDispatch):
    def __init__(self, testmode):
        super().__init__(testmode)
        self.projects = {}
        self.settles = 0

    def review(self, case, decision='rework', reviewer='fixture-reviewer'):
        root = self.project(case)
        write(root, '4.eval/reports/review.md', 'Synthetic independent review\n')
        return control(root, 'review', 'build', '--decision', decision, '--reviewer', reviewer,
                       '--route-class', 'balanced', '--model', 'fixture-model',
                       '--report', '4.eval/reports/review.md', '--reason', 'Synthetic review',
                       *(['--blocker', 'Synthetic revision'] if decision == 'rework' else []))

    def settings(self, enabled, grants):
        access = self.store.get_plugin_access('graph')
        self.backend.handle('patch_v1_plugins_id', {'id': 'graph'}, {},
                            {'enabled': enabled, 'grants': grants},
                            {'If-Match': f'"{access["revision"]}"',
                             'Idempotency-Key': 'm4-05-settings-' + str(self.settles)})

    def setup(self, request):
        if (request != {'op': 'm4', 'cmd': 'setup', 'point': '05'} or self.cases
                or not isolated_fixture(self.root, Path('/private/tmp')) or self.data.name != 'data'
                or self.backend.m3.graph_builtin is None
                or getattr(self.backend.connectors.get('fake'), 'workspace', None) != self.workspace):
            raise ValueError('point 05 requires an isolated Graph fixture service')
        for name in ('legal', 'submitted', 'accepted', 'stale-attempt', 'hard-denied'):
            project = 'rerun-' + name
            root = self.workspace / 'm4-rerun' / project
            write_project(root, project)
            if name in ('legal', 'hard-denied'):
                graph = json.loads((root / 'work-graph.yaml').read_text())
                graph['nodes'][0]['budget']['max_worker_rounds'] = 1 if name == 'hard-denied' else 3
                write(root, 'work-graph.yaml', json.dumps(graph))
            control(root, 'init', '--actor', 'fixture-planner')
            control(root, 'start', 'build', '--actor', 'fixture-previous', '--model', 'fixture-model')
            write(root, '2.code/build.txt', 'Synthetic old artifact\n')
            write(root, '4.eval/loops/build.md', 'Synthetic old evidence\n')
            control(root, 'submit', 'build', '--actor', 'fixture-previous', '--summary', 'Old submission')
            case = {'project': project, 'node': 'build', 'attempt': 2,
                    'project_path': str(root.relative_to(self.root)), 'baseline': 0}
            self.projects[project] = root
            self.cases[name] = case
            if name not in ('legal', 'submitted'):
                self.review(case, 'accept' if name == 'accepted' else 'rework')
        connection = self.backend.m3.graph_builtin
        write(connection.cwd, 'projects.json', json.dumps({p: str(r.relative_to(self.workspace))
                                                          for p, r in self.projects.items()}))
        self.settings(True, ['events.emit', 'actions.invoke'])
        for name, kind in (('rerun-lead', 'supervisor'), ('rerun-worker', 'worker')):
            write(self.workspace, name + '/brief.md', 'Synthetic rerun brief\n')
            bot = self.call('post_bots', {'name': name, 'avatar': 'S', 'type': kind, 'mode': 'resident',
                'executors': [{'cli': 'fake', 'model': 'fixture-model', 'effort': 'low'}],
                'studio': name, 'brief': name + '/brief.md', 'trust': 'owner',
                'listen': {'version': 1, 'rules': []}}, 'm4-05-bot-' + name)
            if kind == 'supervisor':
                lead = bot
        for name, case in list(self.cases.items()):
            task = self.call('post_tasks', {'title': 'Synthetic ' + name, 'owner_bot': lead['id'],
                'change': True, 'graph_ref': {k: case[k] for k in ('project', 'node')}}, 'm4-05-task-' + name)
            args = {k: case[k] for k in ('project', 'node')}
            args.update(expected_status='rework', expected_attempt=2 if name == 'stale-attempt' else 1)
            case.update(task=task['id'], body={'target': {'kind': 'plugin', 'plugin_id': 'graph'},
                                             'action': 'rerun_node', 'arguments': args},
                        baseline=len(self.events(case)))
        legal = self.cases['legal']
        submit = next(e for e in self.events(legal) if e['event_type'] == 'node_submitted')
        manifest = json.loads((self.project(legal) / submit['metadata']['manifest_path']).read_text())
        legal['old_evidence'] = [str((self.project(legal) / item['snapshot_path']).relative_to(self.root))
                                 for item in manifest['artifacts']]
        for name in ('self-review', 'rework', 'handoff', 'independent-review', 'extra-param',
                     'cross-project', 'disabled', 'revoked', 'unregistered', 'spoof-effect'):
            self.cases[name] = {**legal, 'body': json.loads(json.dumps(legal['body']))}
        self.cases['extra-param']['body']['arguments']['extra'] = 'invalid'
        self.cases['cross-project']['body']['arguments']['project'] = 'outside-allowlist'
        self.cases['unregistered']['body']['action'] = 'unregistered'
        self.cases['spoof-effect']['body']['effect'] = 'local'
        fake = {'scripts': [], 'default': {'name': 'm4-05', 'match': '', 'on_interrupt': [],
                                           'steps': [{'wait': True}, {'text': 'Synthetic handoff\n'},
                                                     {'result': 'success'}]}}
        write_private(self.data / 'run/test/fake.json', json.dumps(fake))
        return self.cases

    def step(self, request):
        if request.keys() != {'op', 'cmd', 'name'}:
            raise ValueError('unsupported rerun step')
        name = request['name']
        legal = self.cases['legal']
        if name == 'self-review':
            try:
                self.review(legal, 'accept', 'fixture-previous')
            except ValueError:
                pass
            else:
                raise ValueError('self-review unexpectedly accepted')
        elif name == 'rework':
            self.review(legal)
            baseline = len(self.events(legal))
            for case in self.cases.values():
                if case['project'] == legal['project']:
                    case['baseline'] = baseline
        elif name == 'handoff':
            run = self.wait(lambda: next((r for r in self._runs() if r['task_id'] == legal['task']), None))
            self.wait(lambda: any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
            write(self.project(legal), '2.code/build.txt', 'Synthetic revised artifact\n')
            write(self.project(legal), '4.eval/loops/build.md', 'Synthetic revised evidence\n')
            session = self.store.get_run(run['id'])['session_id']
            self.testmode.inject(session, {'steps': []})
            self.wait(lambda: self.store.get_run(run['id'])['status'] == 'done'
                      and not any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
        elif name == 'independent-review':
            self.review(legal, 'accept')
        else:
            raise ValueError('unsupported rerun step')
        return {}

    def settle(self, request):
        if request != {'op': 'm4', 'cmd': 'settle'}:
            raise ValueError('unsupported rerun settle')
        self.settles += 1
        # The acceptance driver exercises these settings in sequence. Each change
        # uses the real plugin settings API, before the corresponding request.
        if self.settles == 8:
            self.settings(False, ['events.emit', 'actions.invoke'])
        elif self.settles == 9:
            self.settings(True, ['events.emit'])
        elif self.settles == 10:
            self.settings(True, ['events.emit', 'actions.invoke'])
        return GraphDispatch.settle(self, request)

    def observe(self, request):
        name = request.get('name')
        if request.keys() != {'op', 'cmd', 'name'} or name not in self.cases:
            raise ValueError('unsupported rerun observation')
        case = self.cases[name]
        root = self.project(case)
        ledger = root / '4.eval/control/events.jsonl'
        events = self.events(case)[case['baseline']:]
        starts = [{'project': e['project_id'], 'node': e['node_id'], 'attempt': e['attempt'],
                   'event_id': e['event_id'], 'project_path': case['project_path'],
                   'order': ledger.stat().st_mtime_ns} for e in events if e['event_type'] == 'node_started']
        all_runs = self._runs()
        selected = [r for r in all_runs if r['task_id'] == case['task']]
        runs = [{'id': r['id'], **{k: (r['graph'] or {}).get(k) for k in ('project', 'node', 'attempt')}}
                for r in selected]
        by_native = {r['cli_session_id']: r for r in selected}
        launches = [{'run_id': r['id'], **{k: (r['graph'] or {}).get(k) for k in ('project', 'node', 'attempt')},
                     'order': int(item['time'] * 1_000_000_000)} for item in self._launches()
                    if (r := by_native.get(item['native_id'])) is not None]
        result = GraphHandoff.observe(self, request)['observation']
        actors = {e['event_id']: e['actor']['id'] for e in events if e['event_type'] == 'node_submitted'}
        for submission in result['submits']:
            submission['actor'] = actors[submission['event_id']]
        result.update(starts=starts, runs=runs, launches=launches)
        result['accepts'] = [{'project': e['project_id'], 'node': e['node_id'], 'attempt': e['attempt'],
                              'event_id': e['event_id'], 'project_path': case['project_path'],
                              'actor': e['actor']['id']} for e in events if e['event_type'] == 'node_accepted']
        return {'observation': result}
