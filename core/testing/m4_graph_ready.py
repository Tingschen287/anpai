"""Point 02 drives an isolated project pair and waits for the real Graph scanner."""

import json
from pathlib import Path

from .safe_temp import fixture_data, isolated_fixture
import shutil
import subprocess
import sys
import time


REPO = Path(__file__).resolve().parents[2]
CONTROLLER = REPO / 'project-control' / 'projectctl.py'
PROJECT_SCAFFOLD = REPO / 'tests/core/backend/fixtures/m4_graph_ready'
PARENT = 'build'
TARGET = 'followup'
PROJECTS = {name: 'm4-graph-ready/' + name for name in ('graph-left', 'graph-right')}


def write(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def control(root, *args):
    run = subprocess.run(
        [sys.executable, '-I', '-B', str(CONTROLLER), '--project', '.', '--format', 'json', *args],
        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=10, check=False,
    )
    response = json.loads(run.stdout)
    if run.returncode != 0 or response.get('ok') is not True:
        raise ValueError('fixture projectctl command failed: ' + args[0])
    return response['result']


def node(name, deps):
    deliverable = f'2.code/{name}.txt'
    goal = f'3.prompts/goals/{name}.md'
    loop = f'4.eval/loops/{name}.md'
    return {
        'id': name, 'title': name, 'kind': 'task', 'objective': f'Create {deliverable}',
        'depends_on': deps, 'risk': 'low', 'route_class': 'economy', 'owner_role': 'executor',
        'read_scope': ['README.md'], 'write_scope': ['2.code', loop],
        'resources': [goal], 'deliverables': [deliverable],
        'verification': {
            'commands': [f'test -s {deliverable}'],
            'acceptance_criteria': [f'{deliverable} reviewed'], 'evidence_paths': [deliverable, loop],
        },
        'budget': {
            'max_worker_rounds': 2, 'max_frontier_calls': 0, 'soft_token_budget': 1000,
            'max_cost_cny': None, 'max_elapsed_minutes': 2,
        },
        'review_policy': {
            'required': True, 'reviewer_role': 'reviewer', 'route_class': 'balanced',
            'independent_from_executor': True,
        },
        'stop_conditions': {
            'success': 'reviewed', 'blocked': 'dependency unavailable', 'failed': 'check failed',
            'budget': 'declared budget exhausted', 'safety': 'outside review scope',
        },
    }


def write_project(root, project):
    shutil.copytree(PROJECT_SCAFFOLD, root)
    template = (root / 'README.md.in').read_text(encoding='utf-8')
    write(root, 'README.md', template.format(project=project))
    (root / 'README.md.in').unlink()
    for relative in ('AGENTS.md', '0.context/README.md', '1.design/decision-log.md',
                     '1.design/model-routing.md', '4.eval/baseline.md'):
        write(root, relative, '# Synthetic fixture\n')
    for name in (PARENT, TARGET):
        write(root, f'3.prompts/goals/{name}.md', '# Synthetic goal\n')
        write(root, f'4.eval/loops/{name}.md', '# Synthetic evidence\n')
    write(root, 'work-graph.yaml', json.dumps({
        'schema_version': '1.0', 'project_id': project, 'graph_revision': 1,
        'state_control': {
            'event_log': '4.eval/control/events.jsonl', 'status_projection': 'PROJECT-STATUS.md',
            'loop_log_directory': '4.eval/loops',
        },
        'policies': {
            'max_parallel_nodes': 2, 'independent_review_required': True,
            'evidence_required_before_submission': True,
            'project_budget': {
                'max_worker_rounds': 5, 'max_frontier_calls': 0, 'soft_token_budget': 10000,
                'max_cost_cny': None, 'max_elapsed_hours': 8,
            },
        },
        'nodes': [node(PARENT, []), node(TARGET, [PARENT])],
    }))


class GraphReady:
    def __init__(self, testmode):
        self.backend = testmode.backend
        self.data = fixture_data(self.backend.data_dir)
        self.root = self.data.parent
        self.workspace = self.root / 'workspace'
        self.projects = {name: self.workspace / path for name, path in PROJECTS.items()}
        self.plugin_dir = self.data / 'plugins/graph'
        self.marker = self.data / 'run/test/m4-graph-ready'
        self.after_ns = time.monotonic_ns()

    def restore(self):
        return self.isolated() and self.marker.is_file()

    def isolated(self):
        connector = self.backend.connectors.get('claude-code')
        return (getattr(connector, 'workspace', None) == self.workspace
                and isolated_fixture(self.root, Path('/tmp').resolve())
                and self.data.name == 'data')

    def setup(self, request):
        if request != {'op': 'm4', 'cmd': 'setup', 'point': '02'} or self.restore():
            raise ValueError('expected a fresh M4 point 02 fixture')
        if not self.isolated() or self.backend.m3.graph_builtin is None:
            raise ValueError('point 02 expects the isolated Graph fixture service')
        for project, root in self.projects.items():
            if root.resolve() != root:
                raise ValueError('invalid fixture project path')
            write_project(root, project)
            control(root, 'init', '--actor', 'fixture-planner')
            control(root, 'start', PARENT, '--actor', 'fixture-worker', '--model', 'fixture-model')
        write(self.plugin_dir, 'projects.json', json.dumps(PROJECTS))
        _, plugin = self.backend.handle('get_v1_plugins_id', {'id': 'graph'}, {}, None, {})
        if not plugin['enabled'] or 'events.emit' not in plugin['grants']:
            self.backend.handle(
                'patch_v1_plugins_id', {'id': 'graph'}, {},
                {'enabled': True, 'grants': ['events.emit']},
                {'If-Match': f'"{plugin["revision"]}"', 'Idempotency-Key': 'm4-02-enable-graph'},
            )
        write(self.marker.parent, self.marker.name, '02\n')
        return {
            'left': {'project': 'graph-left', 'node': TARGET},
            'right': {'project': 'graph-right', 'node': TARGET},
            'projects': {name: str(path.relative_to(self.root)) for name, path in self.projects.items()},
        }

    def step(self, request):
        phase = request.get('name')
        if (not self.restore() or request.keys() != {'op', 'cmd', 'name'}
                or phase not in ('submitted', 'accepted', 'refresh', 'restart')):
            raise ValueError('unsupported M4 point 02 step')
        left = self.projects['graph-left']
        if left.resolve() != left:
            raise ValueError('invalid fixture project path')
        if phase == 'submitted':
            write(left, f'2.code/{PARENT}.txt', 'Synthetic result\n')
            write(left, f'4.eval/loops/{PARENT}.md', 'Synthetic work completed\n')
            control(left, 'submit', PARENT, '--actor', 'fixture-worker', '--summary', 'Fixture complete')
        elif phase == 'accepted':
            report = '4.eval/reports/fixture-review.md'
            write(left, report, 'Independent fixture acceptance\n')
            control(left, 'review', PARENT, '--decision', 'accept', '--reviewer', 'fixture-reviewer',
                    '--route-class', 'balanced', '--model', 'fixture-model', '--report', report,
                    '--reason', 'Synthetic review passed')
        self.after_ns = time.monotonic_ns()
        if not self.wait_for_scan():
            raise ValueError('Graph scan did not settle')
        return {}

    def wait_for_scan(self):
        deadline = time.monotonic() + 25
        expected = dict.fromkeys(self.projects, 'settled')
        while time.monotonic() < deadline:
            try:
                status = json.loads((self.plugin_dir / 'scan-status.json').read_bytes())
                if (status['started_ns'] >= self.after_ns and status['projects'] == expected
                        and all(row['processing']['status'] != 'pending' for row in self.events())):
                    return True
            except FileNotFoundError:
                pass
            time.sleep(.05)
        return False

    def settle(self, request):
        if request.keys() != {'op', 'cmd'}:
            raise ValueError('unexpected Graph settle parameters')
        return {'idle': self.wait_for_scan()}

    def observe(self, request):
        if request != {'op': 'm4', 'cmd': 'observe', 'name': 'ready'}:
            raise ValueError('unsupported M4 point 02 observation')
        return {'observation': self.events()}

    def events(self):
        return [row for row in self.backend.store.event_snapshot()['events'] if row['source'] == 'graph']
