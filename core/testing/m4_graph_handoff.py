"""Point 04: real Runs, fake CLI, and synthetic controller projects."""
import json
from pathlib import Path

from .safe_temp import fixture_data, isolated_fixture
import threading
import time

from core.backend import graph_dispatch, graph_handoff

from .fake_claude import write_private
from .m4_graph_ready import control, write, write_project


class GraphHandoff:
    def __init__(self, testmode):
        self.testmode, self.backend = testmode, testmode.backend
        self.store = self.backend.store
        self.data = fixture_data(self.backend.data_dir)
        self.root = self.data.parent
        self.workspace = self.root / 'workspace'
        self.cases, self.active = {}, None

    def call(self, operation, body, key, headers=None, **params):
        return self.backend.handle(operation, params, {}, body,
                                   {'Idempotency-Key': key, **(headers or {})})[1]

    def wait(self, predicate):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            time.sleep(.02)
        raise ValueError('Graph handoff fixture did not settle')

    def setup(self, request):
        if (request != {'op': 'm4', 'cmd': 'setup', 'point': '04'} or self.cases
                or not isolated_fixture(self.root, Path('/private/tmp')) or self.data.name != 'data'
                or self.backend.m3.graph_builtin is None
                or getattr(self.backend.connectors.get('fake'), 'workspace', None) != self.workspace):
            raise ValueError('point 04 requires an isolated Graph fixture service')
        projects = {}
        for name in ('pass', 'fail', 'wrong-actor', 'stale-attempt'):
            project = 'handoff-' + name
            root = self.workspace / 'm4-handoff' / project
            if root.resolve() != root:
                raise ValueError('invalid fixture project path')
            write_project(root, project)
            control(root, 'init', '--actor', 'fixture-planner')
            projects[project] = str(root.relative_to(self.workspace))
            self.cases[name] = {'project': project, 'node': 'build', 'attempt': 1,
                                'project_path': str(root.relative_to(self.root)), 'baseline': 0}
        connection = self.backend.m3.graph_builtin
        write(connection.cwd, 'projects.json', json.dumps(projects))
        plugin = self.store.get_plugin_access('graph')
        if not plugin['enabled'] or 'events.emit' not in plugin['grants']:
            self.backend.handle('patch_v1_plugins_id', {'id': 'graph'}, {},
                                {'enabled': True, 'grants': ['events.emit']},
                                {'If-Match': f'"{plugin["revision"]}"',
                                 'Idempotency-Key': 'm4-04-enable-graph'})
        for name in ('handoff-lead', 'handoff-worker'):
            write(self.workspace, name + '/brief.md', 'Synthetic handoff brief\n')
            bot = self.call('post_bots', {
                'name': name, 'avatar': 'S', 'type': 'supervisor' if name.endswith('lead') else 'worker',
                'mode': 'resident', 'executors': [{'cli': 'fake', 'model': 'fixture-model', 'effort': 'low'}],
                'studio': name, 'brief': name + '/brief.md', 'trust': 'owner',
                'listen': {'version': 1, 'rules': []}}, 'm4-04-bot-' + name)
            if name.endswith('lead'):
                lead = bot
        session = self.call('post_sessions', {'bot_id': lead['id'], 'workdir': lead['studio']}, 'm4-04-lead')
        self.headers = {'X-Anpai-Session': self.backend.identities.token(session['id'])}
        for name, case in self.cases.items():
            task = self.call('post_tasks', {'title': 'Synthetic ' + name, 'owner_bot': lead['id'],
                             'change': True, 'graph_ref': {k: case[k] for k in ('project', 'node')}},
                             'm4-04-task-' + name, self.headers)
            case.update(task=task['id'], body={'task_revision': task['revision'], 'role': 'code'})
        fake = {'scripts': [], 'default': {'name': 'm4-04', 'match': '', 'on_interrupt': [],
                                           'steps': [{'wait': True}, {'text': 'Synthetic handoff\n'},
                                                     {'result': 'success'}]}}
        write_private(self.data / 'run/test/fake.json', json.dumps(fake))
        # Acceptance needs the persisted handoff ID in its setup receipt.
        self.run_case('pass')
        self.cases['pass']['handoff_id'] = graph_handoff.handoff_id(self.backend, self.cases['pass']['run_id'])
        if not self.cases['pass']['handoff_id']:
            raise ValueError('missing persisted pass handoff')
        self.cases['replay'] = dict(self.cases['pass'])
        self.cases['replay']['baseline'] = len(self.events(self.cases['pass']))
        return self.cases

    def project(self, case):
        return self.root / case['project_path']

    def events(self, case):
        ledger = self.project(case) / '4.eval/control/events.jsonl'
        return [json.loads(line) for line in ledger.read_text(encoding='utf-8').splitlines()]

    def run_case(self, name, *, omit_artifact=False):
        case = self.cases[name]
        status, response = self.backend.handle('post_task_dispatch', {'id': case['task']}, {}, case['body'],
                                               {'Idempotency-Key': 'm4-04-dispatch-' + name, **self.headers})
        if status != 201:
            raise ValueError('fixture dispatch refused')
        run = response['run']
        case['run_id'] = run['id']
        self.active = run['id']
        self.wait(lambda: any(row.name == 'anpai-run-' + run['id'][:8] for row in threading.enumerate()))
        root = self.project(case)
        if not omit_artifact:
            write(root, '2.code/build.txt', '' if name == 'fail' else 'Synthetic artifact\n')
        write(root, '4.eval/loops/build.md', 'Synthetic completed work\n')
        if name in ('wrong-actor', 'stale-attempt'):
            receipt = self.backend.dispatch_ledger.graph_run(run['id'])
            if name == 'wrong-actor':
                if graph_handoff.submit(self.backend, run['id'], self.cases['pass']['handoff_id']):
                    raise ValueError('foreign handoff was accepted')
                try:
                    graph_dispatch._controller(root, 'submit', 'build', '--actor', 'fixture-other',
                                               '--summary', 'Wrong executor', '--expected-attempt', '1',
                                               '--expected-start-event-id', receipt['event_id'])
                except ValueError:
                    pass
                else:
                    raise ValueError('wrong executor was accepted')
            control(root, 'submit', 'build', '--actor', run['executor'], '--summary', 'Prior attempt')
            write(root, '4.eval/reports/build-review.md', 'Synthetic independent rework\n')
            control(root, 'review', 'build', '--decision', 'rework', '--reviewer', 'fixture-reviewer',
                    '--route-class', 'balanced', '--model', 'fixture-model',
                    '--report', '4.eval/reports/build-review.md', '--reason', 'Synthetic rework',
                    '--blocker', 'Synthetic revision')
            control(root, 'start', 'build', '--actor', run['executor'], '--model', 'fixture-model')
            write(root, '4.eval/loops/build.md', 'Synthetic new attempt\n')
            case['baseline'] = len(self.events(case))
        self.testmode.inject(run['session_id'], {'steps': []})
        self.wait(lambda: self.store.get_run(run['id'])['status'] == 'done'
                  and not any(row.name == 'anpai-run-' + run['id'][:8] for row in threading.enumerate()))
        self.active = None

    def step(self, request):
        name = request.get('name')
        if request.keys() != {'op', 'cmd', 'name'} or name not in self.cases:
            raise ValueError('unsupported handoff step')
        if name == 'replay':
            case = self.cases[name]
            graph_handoff.submit(self.backend, case['run_id'], case['handoff_id'])
        elif name != 'pass':
            self.run_case(name)
        return {}

    def settle(self, request):
        if request != {'op': 'm4', 'cmd': 'settle'}:
            raise ValueError('unsupported handoff settle')
        return {'idle': self.active is None}

    def observe(self, request):
        name = request.get('name')
        if request.keys() != {'op', 'cmd', 'name'} or name not in self.cases:
            raise ValueError('unsupported handoff observation')
        case = self.cases[name]
        root = self.project(case)
        events = self.events(case)[case['baseline']:]
        checks, submits = [], []
        for event in events:
            if event['event_type'] not in ('node_submitted', 'verification_failed'):
                continue
            manifest = json.loads((root / event['metadata']['manifest_path']).read_text(encoding='utf-8'))
            for check in manifest['checks']:
                checks.append({'result': 'passed' if check['passed'] else 'verification_failed',
                               'order': (root / check['log_path']).stat().st_mtime_ns})
            if event['event_type'] == 'node_submitted':
                submits.append({'project': event['project_id'], 'node': event['node_id'],
                                'attempt': event['attempt'], 'event_id': event['event_id'],
                                'handoff_id': event['reason'], 'project_path': case['project_path'],
                                'order': (root / '4.eval/control/events.jsonl').stat().st_mtime_ns,
                                'artifact_sha256': {str((root / a['snapshot_path']).relative_to(self.root)): a['sha256']
                                                    for a in manifest['artifacts']}})
        return {'observation': {'checks': checks, 'submits': submits,
                                'accepts': [e for e in events if e['event_type'] == 'node_accepted'],
                                'state': control(root, 'read-node', 'build')['node']['status']}}
