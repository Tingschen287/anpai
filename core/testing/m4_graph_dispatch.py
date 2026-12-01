"""Point 03: drive real dispatch and observe the controller and fake process."""
import json
from collections import Counter
from pathlib import Path

from .safe_temp import fixture_data, isolated_fixture
import time

from core.backend.events import rows

from .m4_graph_ready import control, write, write_project


class GraphDispatch:
    def __init__(self, testmode):
        self.backend = testmode.backend
        self.data = fixture_data(self.backend.data_dir)
        self.root = self.data.parent
        self.workspace = self.root / 'workspace'
        self.projects = {name: self.workspace / 'm4-dispatch' / name
                         for name in ('dispatch-left', 'dispatch-right')}
        self.cases = {}

    def call(self, operation, body, key, headers=None, **params):
        return self.backend.handle(operation, params, {}, body,
                                   {'Idempotency-Key': key, **(headers or {})})[1]

    def setup(self, request):
        if (request != {'op': 'm4', 'cmd': 'setup', 'point': '03'} or self.cases
                or not isolated_fixture(self.root, Path('/private/tmp'))
                or self.data.name != 'data' or self.backend.m3.graph_builtin is None
                or getattr(self.backend.connectors.get('fake'), 'workspace', None) != self.workspace):
            raise ValueError('point 03 requires an isolated Graph fixture service')
        for project, root in self.projects.items():
            if root.resolve() != root:
                raise ValueError('invalid fixture project path')
            write_project(root, project)
            control(root, 'init', '--actor', 'fixture-planner')
        connection = self.backend.m3.graph_builtin
        write(connection.cwd, 'projects.json', json.dumps({
            name: str(path.relative_to(self.workspace)) for name, path in self.projects.items()}))
        plugin = self.backend.store.get_plugin_access('graph')
        if not plugin['enabled'] or 'events.emit' not in plugin['grants']:
            self.backend.handle('patch_v1_plugins_id', {'id': 'graph'}, {},
                                {'enabled': True, 'grants': ['events.emit']},
                                {'If-Match': f'"{plugin["revision"]}"',
                                 'Idempotency-Key': 'm4-03-enable-graph'})
        for studio in ('graph-lead', 'graph-other', 'graph-worker'):
            write(self.workspace, studio + '/brief.md', 'Synthetic dispatch brief\n')

        def bot(name, kind):
            return self.call('post_bots', {
                'name': name, 'avatar': 'S', 'type': kind, 'mode': 'resident',
                'executors': [{'cli': 'fake', 'model': 'fixture-model', 'effort': 'low'}],
                'studio': name, 'brief': name + '/brief.md', 'trust': 'owner',
                'listen': {'version': 1, 'rules': []}}, 'm4-03-bot-' + name)

        lead, other = bot('graph-lead', 'supervisor'), bot('graph-other', 'supervisor')
        bot('graph-worker', 'worker')

        def session(owner):
            result = self.call('post_sessions', {'bot_id': owner['id'], 'workdir': owner['studio']},
                               'm4-03-session-' + owner['name'])
            return {'X-Anpai-Session': self.backend.identities.token(result['id'])}

        headers, other_headers = session(lead), session(other)
        for case, project, node in (('waiting', 'dispatch-left', 'followup'),
                                    ('unauthorized', 'dispatch-left', 'build'),
                                    ('legal', 'dispatch-right', 'build')):
            task = self.call('post_tasks', {
                'title': 'Synthetic ' + case, 'owner_bot': lead['id'], 'change': True,
                'graph_ref': {'project': project, 'node': node}}, 'm4-03-task-' + case, headers)
            self.cases[case] = {
                'task': task['id'], 'body': {'task_revision': task['revision'], 'role': 'code'},
                'headers': other_headers if case == 'unauthorized' else headers,
                'project': project, 'node': node, 'attempt': 1,
                'project_path': str(self.projects[project].relative_to(self.root)),
            }
        return self.cases

    def _runs(self):
        found = rows(self.backend.store, 'SELECT r.id,r.task_id,s.cli_session_id FROM runs r '
                     'JOIN sessions s ON s.id=r.session_id ORDER BY r.rowid')
        for row in found:
            row['graph'] = self.backend.dispatch_ledger.graph_run(row['id'])
        return found

    def _launches(self):
        audit = self.data / 'run/test/audit.jsonl'
        if not audit.is_file():
            return []
        return [row for line in audit.read_text(encoding='utf-8').splitlines()
                if (row := json.loads(line)).get('event') == 'start']

    def _inbox_launch_counts(self):
        """Count armed inbox turns by native session and turn ID.

        Each armed record can explain at most one matching launch. Earlier, later, or
        duplicate launches in the same native session still need their own explanation.
        """
        found = rows(self.backend.store,
                     "SELECT s.cli_session_id,a.turn_id FROM sessions s JOIN inbox_starts a "
                     "ON a.target_session_id=s.id WHERE a.state IN ('unconfirmed','started') "
                     "AND s.cli_session_id IS NOT NULL")
        return Counter((row['cli_session_id'], row['turn_id']) for row in found)

    def settle(self, request):
        if request != {'op': 'm4', 'cmd': 'settle'} or not self.cases:
            raise ValueError('unsupported Graph dispatch settle')
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            runs, launches = self._runs(), self._launches()
            if all(any(item['native_id'] == run['cli_session_id'] for item in launches) for run in runs):
                return {'idle': True}
            time.sleep(.02)
        return {'idle': False}

    def observe(self, request):
        if request.keys() != {'op', 'cmd', 'name'} or request['name'] not in self.cases:
            raise ValueError('unsupported Graph dispatch observation')
        case = self.cases[request['name']]
        # An inbox start is armed before its process writes the audit. Snapshot the audit first,
        # so any supervisor launch included here also has an inbox record when queried below.
        audit_launches = self._launches()
        ledger = self.projects[case['project']] / '4.eval/control/events.jsonl'
        events = [json.loads(line) for line in ledger.read_text(encoding='utf-8').splitlines()]
        starts = [{'project': row['project_id'], 'node': row['node_id'], 'attempt': row['attempt'],
                   'event_id': row['event_id'], 'project_path': case['project_path'],
                   'order': ledger.stat().st_mtime_ns}
                  for row in events if row['event_type'] == 'node_started' and row['node_id'] == case['node']]
        all_runs = self._runs()
        selected = [row for row in all_runs if row['task_id'] == case['task']]
        run_rows = [{'id': row['id'], **{key: (row['graph'] or {}).get(key)
                                        for key in ('project', 'node', 'attempt')}} for row in selected]
        by_native = {row['cli_session_id']: row for row in all_runs}
        inbox_launches = self._inbox_launch_counts()
        launches = []
        for launch in audit_launches:
            run = by_native.get(launch['native_id'])
            inbox_key = (launch['native_id'], launch.get('turn_id'))
            if run is None and inbox_launches[inbox_key]:
                inbox_launches[inbox_key] -= 1
                continue  # the supervisor's own inbox turn, not this dispatch
            if run is not None and run['task_id'] != case['task']:
                continue
            link = (run or {}).get('graph') or {}
            launches.append({'run_id': (run or {}).get('id'),
                             **{key: link.get(key) for key in ('project', 'node', 'attempt')},
                             'order': int(launch['time'] * 1_000_000_000)})
        return {'observation': {'starts': starts, 'runs': run_rows, 'launches': launches}}
