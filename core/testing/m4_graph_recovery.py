"""Point 06: isolated fault injection around real Graph controller calls."""
import hashlib
import json
import threading
import time
from unittest.mock import patch

from core.api import APIError
from core.backend import graph_dispatch

from .fake_claude import write_private
from .m4_graph_dispatch import GraphDispatch
from .m4_graph_handoff import GraphHandoff
from .m4_graph_ready import write


BOUNDARIES = {'start': 'after_start_commit', 'submit': 'after_submit_commit',
              'unconfirmed-start': 'startup_unconfirmed'}


class GraphRecovery(GraphDispatch):
    def __init__(self, testmode):
        super().__init__(testmode)
        self.testmode = testmode
        self.state_file = self.data / 'run/test/m4-graph-recovery.json'

    def read(self):
        return json.loads(self.state_file.read_text(encoding='utf-8'))

    def save(self, state):
        write_private(self.state_file, json.dumps(state))

    def load_case(self, state):
        case = dict(state['case'])
        token = self.backend.identities.token(state['supervisor_session'])
        if not token:
            raise ValueError('fixture identity unavailable')
        case['headers'] = {'X-Anpai-Session': token}
        self.cases = {'legal': case}

    def restore(self):
        if not self.state_file.is_file():
            return False
        self.load_case(self.read())
        return True

    def setup(self, request):
        scenario = request.get('scenario')
        if (request.keys() != {'op', 'cmd', 'point', 'scenario'} or request['point'] != '06'
                or scenario not in BOUNDARIES or self.state_file.exists()):
            raise ValueError('invalid Graph recovery fixture')
        cases = super().setup({'op': 'm4', 'cmd': 'setup', 'point': '03'})
        case = dict(cases['legal'])
        session = self.backend.authenticate_session(case.pop('headers')['X-Anpai-Session'])['session_id']
        case['baseline'] = 0
        state = {'case': case, 'scenario': scenario, 'supervisor_session': session,
                 'request_id': 'm4-06-original-request', 'armed': False, 'fault_hits': []}
        if scenario == 'start':
            _, listing = self.backend.handle('get_bots', {}, {}, None, {})
            worker = next(bot for bot in listing['items'] if bot['name'] == 'graph-worker')
            prepared = self.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                 'm4-06-unused-worker-session')
            state['run_request'] = {'task_id': case['task'], 'task_revision': case['body']['task_revision'],
                                    'executor': worker['id'], 'bot_version': worker['version'],
                                    'session_id': prepared['id'], 'model': 'fixture-model', 'effort': 'low'}
        self.save(state)
        self.load_case(state)
        if scenario == 'unconfirmed-start':
            steps = [{'stream': 'synthetic {n}\n', 'interval': .05, 'count': 400}]
        else:
            steps = [{'wait': True}, {'text': 'Synthetic handoff\n'}, {'result': 'success'}]
        write_private(self.data / 'run/test/fake.json', json.dumps({
            'scripts': [], 'default': {'name': 'm4-06', 'match': '', 'on_interrupt': [], 'steps': steps}}))
        return {'task': case['task'], 'project_path': case['project_path']}

    def fault(self, request):
        state = self.read()
        boundary = BOUNDARIES[state['scenario']]
        if request != {'op': 'm4', 'cmd': 'fault', 'action': 'arm', 'boundary': boundary}:
            raise ValueError('unsupported Graph recovery fault')
        state['armed'] = True
        self.save(state)
        return {'armed': boundary}

    def hit(self, boundary):
        state = self.read()
        if not state['armed'] or BOUNDARIES[state['scenario']] != boundary:
            raise ValueError('unarmed recovery fault')
        state['armed'] = False
        state['fault_hits'].append(boundary)
        self.save(state)

    def wait(self, predicate):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            time.sleep(.02)
        raise ValueError('Graph recovery fixture did not settle')

    def send(self):
        case, state = self.cases['legal'], self.read()
        if state['scenario'] == 'start':
            status, run = self.backend.handle('post_runs', {}, {}, state['run_request'],
                                              {'Idempotency-Key': state['request_id']})
            return status, {'run': run}
        return self.backend.handle('post_task_dispatch', {'id': case['task']}, {}, case['body'],
                                   {'Idempotency-Key': state['request_id'], **case['headers']})

    def step(self, request):
        if request.keys() != {'op', 'cmd', 'name'} or request['name'] not in ('initial', 'same-request'):
            raise ValueError('unsupported Graph recovery step')
        state = self.read()
        if request['name'] == 'same-request':
            self.send()
            return {}
        if not state['armed']:
            raise ValueError('Graph recovery fault is not armed')
        scenario = state['scenario']
        if scenario == 'start':
            controller = graph_dispatch._controller

            def lose_start(root, *args, **kwargs):
                result = controller(root, *args, **kwargs)
                if args[0] == 'start':
                    self.hit('after_start_commit')
                    raise TimeoutError('synthetic lost start reply')
                return result

            with patch.object(graph_dispatch, '_controller', side_effect=lose_start):
                try:
                    self.send()
                except APIError as exc:
                    if exc.status != 409:
                        raise
                else:
                    raise ValueError('lost start was not blocked')
            return {}

        if scenario == 'unconfirmed-start':
            driver = self.backend.connectors['fake']
            send = driver.claude.send

            def lose_launch(*args, **kwargs):
                handle = send(*args, **kwargs)
                if handle.process is None or handle.process.pid <= 0:
                    raise ValueError('synthetic process was not spawned')
                self.uncertain_process = handle.process
                current = self.read()
                current['uncertain_launch'] = {'run_id': args[1], 'pid': handle.process.pid,
                                               'order': time.time_ns()}
                self.save(current)
                self.hit('startup_unconfirmed')
                raise RuntimeError('synthetic missing connector confirmation')

            with patch.object(driver.claude, 'send', side_effect=lose_launch):
                status, response = self.send()
            if status != 201:
                raise ValueError('unconfirmed launch was not admitted')
            self.wait(lambda: self.backend.store.get_run(response['run']['id'])['status'] == 'unknown')
            return {}

        status, response = self.send()
        if status != 201:
            raise ValueError('fixture submission dispatch failed')
        run = response['run']
        self.wait(lambda: any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
        root = self.projects[self.cases['legal']['project']]
        write(root, '2.code/build.txt', 'Synthetic artifact\n')
        write(root, '4.eval/loops/build.md', 'Synthetic completed work\n')
        controller = graph_dispatch._controller

        def lose_submit(root, *args, **kwargs):
            if args[0] == 'read-node':
                raise TimeoutError('synthetic reconciliation outage')
            result = controller(root, *args, **kwargs)
            if args[0] == 'submit':
                self.hit('after_submit_commit')
                raise TimeoutError('synthetic lost submit reply')
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=lose_submit):
            self.testmode.inject(run['session_id'], {'steps': []})
            self.wait(lambda: 'after_submit_commit' in self.read()['fault_hits'])
            self.wait(lambda: not any(t.name == 'anpai-run-' + run['id'][:8] for t in threading.enumerate()))
        return {}

    def settle(self, request):
        if request == {'op': 'm4', 'cmd': 'settle'} and self.read()['scenario'] == 'unconfirmed-start':
            launch = self.read().get('uncertain_launch')
            return {'idle': bool(launch and self.backend.store.get_run(launch['run_id'])['status'] == 'unknown')}
        return super().settle(request)

    def observe(self, request):
        if request.keys() != {'op', 'cmd', 'name'} or request['name'] not in ('initial', 'same-request'):
            raise ValueError('unsupported Graph recovery observation')
        state, case = self.read(), self.cases['legal']
        dispatch = super().observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        if launch := state.get('uncertain_launch'):
            matches = [item for item in dispatch['launches'] if item['run_id'] == launch['run_id']]
            if matches:
                matches[0]['order'] = launch['order']
            else:
                run = next(item for item in dispatch['runs'] if item['id'] == launch['run_id'])
                dispatch['launches'].append({'run_id': run['id'], 'project': run['project'],
                                             'node': run['node'], 'attempt': run['attempt'],
                                             'order': launch['order']})
        handoff = GraphHandoff(self.testmode)
        handoff.cases = {'legal': case}
        result = handoff.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        root = self.projects[case['project']]
        paths = set()
        for event in handoff.events(case):
            if event['event_type'] != 'node_submitted':
                continue
            manifest_path = event['metadata']['manifest_path']
            manifest = json.loads((root / manifest_path).read_text(encoding='utf-8'))
            paths.add(manifest_path)
            paths.update(check['log_path'] for check in manifest['checks'])
            paths.update(item['snapshot_path'] for key in ('artifacts', 'evidence') for item in manifest[key])
        evidence = sorted(str((root / path).relative_to(self.root.parent)) for path in paths)
        blocks = self.backend.dispatch_ledger.blocks(case['task'], None, 0, 100)['items']
        unknown = any(self.backend.store.get_run(item['id'])['status'] == 'unknown' for item in dispatch['runs'])
        result.update(dispatch, request_id=state['request_id'], fault_hits=state['fault_hits'],
                      blocked_reason=('旧执行状态未知，须先确认停稳。' if unknown else
                                      blocks[-1]['summary'] if blocks else ''),
                      evidence=evidence,
                      evidence_sha256={path: hashlib.sha256((self.root.parent / path).read_bytes()).hexdigest()
                                       for path in evidence})
        return {'observation': result}
