"""Point 07 fixtures for the real controller, stdio host and SQLite projection."""
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from .safe_temp import fixture_data, isolated_fixture
import sys
from tempfile import NamedTemporaryFile
import time
from unittest.mock import patch
import uuid

from core.api import APIError
from core.backend.events import rows

from .m4_graph_ready import CONTROLLER, PARENT, PROJECTS, control, write, write_project


REPO = CONTROLLER.parents[1]
PEER = REPO / 'tests/core/backend/fixtures/m4_graph_projection_peer.py'
FOREIGN = 'projection-probe'
COMMANDS = {'op': 'm4', 'cmd': 'setup', 'point': '07'}


def check(condition, message):
    if not condition:
        raise ValueError(message)


_DIAG_KEEP = 20
_DIAG_PREFIX = 'm4-step-failure-'
# The frozen driver classifies an error containing "unknown" as "入口未接线".
# The request name stays unknown-state; only the label shown beside it changes.
_DISPLAY_PHASE = {'unknown-state': 'invalid-state'}
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)


def _display_phase(phase):
    return _DISPLAY_PHASE.get(phase, phase)


def _scrub_text(value, home):
    """Replace a home path only when both sides are a path boundary."""
    if not home:
        return value
    parts = []
    start = 0
    while True:
        found = value.find(home, start)
        if found < 0:
            parts.append(value[start:])
            return ''.join(parts)
        end = found + len(home)
        before = found == 0 or not _path_char(value[found - 1])
        after = end == len(value) or value[end] == '/'
        parts.append(value[start:found])
        if before and after:
            parts.append('~')
        else:
            parts.append(value[found:end])
        start = end


def _path_char(character):
    return character.isalnum() or character in '._-'


def _scrub(value):
    """Drop nothing but a complete home-directory prefix. Other paths stay as written."""
    home = str(Path.home())
    if isinstance(value, str):
        return _scrub_text(value, home)
    if isinstance(value, dict):
        return {_scrub(key): _scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    return value


def _diag_directory():
    chosen = os.environ.get('ANPAI_TEST_DIAG_DIR')
    if chosen:
        return Path(chosen)
    return Path(os.environ.get('TMPDIR') or '/tmp') / 'anpai-m4-step-failures'


def _claim_private(path):
    """A real directory we own. A symlink, a file, or someone else's directory is refused."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        try:
            os.mkdir(path, 0o700)
        except OSError:
            return False
        try:
            info = os.lstat(path)
        except OSError:
            return False
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return False
    try:
        os.chmod(path, 0o700)
    except OSError:
        return False
    return True


def _durable_directory():
    """Outside the acceptance temp root. env -i drops ANPAI_TEST_DIAG_DIR, and TMPDIR is deleted."""
    root = Path('/private/tmp') / f'anpai-test-diag-{os.getuid()}'
    target = root / 'm4-step'
    if not _claim_private(root) or not _claim_private(target):
        return None
    return target


def _diag_files(directory):
    found = []
    try:
        names = list(directory.iterdir())
    except OSError:
        return found
    for path in names:
        if not (path.name.startswith(_DIAG_PREFIX) and path.suffix == '.json'):
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            found.append(path)
    return sorted(found)


def _write_diag(directory, payload):
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    name = f'{_DIAG_PREFIX}{time.strftime("%Y%m%dT%H%M%S")}-{time.time_ns()}.json'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
    directory_fd = os.open(directory, os.O_RDONLY | _NOFOLLOW)
    try:
        descriptor = os.open(f'.{name}.tmp', flags, 0o600, dir_fd=directory_fd)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(payload)
        os.replace(f'.{name}.tmp', name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    for stale in _diag_files(directory)[:-_DIAG_KEEP]:
        try:
            stale.unlink()
        except OSError:
            pass


def _write_durable(directory, payload):
    name = f'{_DIAG_PREFIX}{time.strftime("%Y%m%dT%H%M%S")}-{time.time_ns()}.json'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW)
    try:
        info = os.fstat(directory_fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return
        descriptor = os.open(f'.{name}.tmp', flags, 0o600, dir_fd=directory_fd)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(payload)
        os.replace(f'.{name}.tmp', name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    for stale in _diag_files(directory)[:-_DIAG_KEEP]:
        try:
            if not stat.S_ISREG(stale.lstat().st_mode):
                continue
            stale.unlink()
        except OSError:
            pass


# Tests point this at their own directories. None keeps the production locations.
_directories_for_test = None


def _persist_step_failure(record, directories=None):
    """Best-effort. A write error must not change the step failure itself."""
    payload = json.dumps(_scrub(record), ensure_ascii=False, default=str)
    chosen = directories if directories is not None else _directories_for_test
    if chosen is not None:
        for directory in chosen:
            try:
                _write_diag(Path(directory), payload)
            except Exception:
                pass
        return
    try:
        _write_diag(_diag_directory(), payload)
    except Exception:
        pass
    try:
        durable = _durable_directory()
        if durable is not None:
            _write_durable(durable, payload)
    except Exception:
        pass


class GraphProjection:
    def __init__(self, testmode):
        self.backend = testmode.backend
        self.runtime = self.backend.m3
        self.store = self.backend.store
        self.data = fixture_data(self.backend.data_dir)
        self.root = self.data.parent
        self.workspace = self.root / 'workspace'
        self.audit = self.root / 'graph-projection-probe'
        self.foreign = self.root / 'foreign-projection-probe'
        self.left, self.right = (self.workspace / PROJECTS[name] for name in ('graph-left', 'graph-right'))
        self.ref = {'project': 'graph-left', 'node': PARENT}
        self.scan = None
        self.started = False
        self.probe = 1_000_000
        self.reply = None
        self.review = None
        self._failed_reply = None

    def call(self, operation, body=None, headers=None, **params):
        return self.backend.handle(operation, params, {}, body,
                                   {'Idempotency-Key': uuid.uuid4().hex, **(headers or {})})[1]

    def configure_graph(self, enabled=True, *, project=True):
        info = self.call('get_v1_plugins_id', id='graph')
        grants = ['events.emit', 'tasks.project'] if project else ['events.emit']
        return self.call('patch_v1_plugins_id', {'enabled': enabled, 'grants': grants},
                         {'If-Match': f'"{info["revision"]}"'}, id='graph')

    def call_host(self, method, plugin_id):
        coroutine = getattr(self.runtime.host, method)(plugin_id)
        return asyncio.run_coroutine_threadsafe(coroutine, self.runtime.loop).result(timeout=8)

    def setup(self, request):
        connector = self.backend.connectors.get('claude-code')
        check(request == COMMANDS and not self.started and self.runtime.graph_builtin is not None,
              'point 07 needs a fresh built-in Graph')
        check(isolated_fixture(self.root, Path('/private/tmp')) and self.data.name == 'data'
              and getattr(connector, 'workspace', None) == self.workspace, 'point 07 isolation mismatch')
        for directory in (self.left, self.right):
            check(directory.resolve() == directory, 'point 07 project must be link-free')
            write_project(directory, directory.name)
            control(directory, 'init', '--actor', 'fixture-planner')
        self.audit.mkdir(mode=0o700)
        self.foreign.mkdir(mode=0o700)
        self.connection = self.runtime.graph_builtin
        self.plugin = self.connection.cwd
        self.connection.manifest['run'] = [sys.executable, '-I', '-B', str(PEER), str(self.audit),
                                           str(self.plugin / 'plugin.py'), str(CONTROLLER), str(self.workspace)]
        manifest = dict(id=FOREIGN, name='Synthetic projection probe', version='1',
                        run=[sys.executable, '-I', '-B', str(PEER), str(self.foreign)],
                        activation=['startup'], events=[], panels=[], actions=[], subscriptions=[],
                        permissions=['tasks.project'])
        write(self.foreign, f'{FOREIGN}/manifest.json', json.dumps(manifest))
        manifest_file = self.foreign / FOREIGN / 'manifest.json'
        self.runtime.host.discover(self.foreign)
        self.store.register_plugin(FOREIGN, sha256(manifest_file.read_bytes()).hexdigest(),
                                   declared_permissions=manifest['permissions'])
        foreign_access = self.store.get_plugin_access(FOREIGN)
        self.store.update_plugin_access(FOREIGN, expected_revision=foreign_access['revision'],
                                        enabled=True, grants=['tasks.project'])
        self.store.register_principal('plugin:' + FOREIGN, 'plugin', 'stdio')
        for bot in ('fixture-owner', 'fixture-worker', 'fixture-reviewer'):
            self.store.create_bot(bot, bot, {'type': 'worker', 'trust': 'owner'})
        for bot in ('fixture-worker', 'fixture-reviewer'):
            self.store.create_session(bot, bot, 'fixture-cli', 'human', PROJECTS['graph-left'])
            self.store.transition_session(bot, 'idle')
        data = {'owner_bot': 'fixture-owner', 'change': True, 'title': 'Synthetic task'}
        self.task = self.call('post_tasks', {**data, 'graph_ref': self.ref})['id']
        other = self.call('post_tasks', {**data, 'graph_ref': {**self.ref, 'project': 'graph-right'}})['id']
        ordinary = self.call('post_tasks', data)['id']
        self.notes = self.call('post_v1_content', {'text': 'Synthetic local review', 'media_type': 'text/plain'})
        write(self.plugin, 'projects.json', json.dumps(PROJECTS))
        self.baseline = self.project_files()
        check(self.configure_graph()['runtime']['state'] == 'running', 'Graph did not start')
        self.call_host('start', FOREIGN)
        self.started = True
        return {'task': self.task, 'other_task': other, 'ordinary_task': ordinary,
                'project_path': str(self.left.relative_to(self.root)), 'ref': self.ref}

    def project_files(self):
        return {path: sha256(path.read_bytes()).digest()
                for root in (self.left, self.right) for path in root.rglob('*') if path.is_file()}

    def verified_controller_write(self, *args):
        check(self.project_files() == self.baseline, 'Graph files changed outside controller actions')
        result = control(self.left, *args)
        self.baseline = self.project_files()
        return result

    def current(self):
        return self.call('get_task_projection', id=self.task)

    def wait(self, condition):
        deadline = time.monotonic() + 16
        while time.monotonic() < deadline:
            if value := condition():
                return value
            time.sleep(.04)
        raise ValueError('Graph fixture did not settle')

    @staticmethod
    def read(path):
        try:
            return json.loads(path.read_bytes())
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def expect_scan(self, state='settled'):
        self.scan = (time.monotonic_ns(), state)

    def settle(self, request):
        check(self.started and request == {'op': 'm4', 'cmd': 'settle'}, 'invalid Graph settle')
        if self.scan:
            after, expected = self.scan

            def scanned():
                status = self.read(self.plugin / 'scan-status.json')
                graph = self.call('get_v1_plugins_id', id='graph')['runtime']
                return (status and status['started_ns'] >= after
                        and status['projections'].get(self.task) == expected
                        and bool(graph.get('reason')) == (expected == 'unavailable'))

            self.wait(scanned)
            self.scan = None
        return {'idle': True}

    def send(self, params, *, foreign=False, error=None):
        self.probe += 1
        root = self.foreign if foreign else self.audit
        packet = {'jsonrpc': '2.0', 'id': self.probe, 'method': 'task.project', 'params': params}
        with NamedTemporaryFile(mode='w', dir=root, delete=False) as staged:
            json.dump(packet, staged)
        Path(staged.name).replace(root / 'send.json')
        reply = self.wait(lambda: self.read(root / f'reply-{self.probe}.json'))
        (root / 'send.json').unlink()
        self._failed_reply = reply
        if error is not None:
            check(reply.get('error', {}).get('code') == error, 'projection request hit the wrong guard')
        else:
            check(reply.get('result') == {'projection': 'applied', 'reason': None}, 'unexpected replay reply')
        self._failed_reply = None
        self.reply = reply
        return reply

    def create_run(self, suffix):
        task = self.store.get_task(self.task)
        return self.store.create_run('fixture-run-' + suffix, dict(
            task_id=self.task, executor='fixture-worker', model='fixture-model', effort='low',
            session_id='fixture-worker', bot_version=1, task_revision=task['revision']), status='running')

    def record_review(self, actor='fixture-reviewer', *, revision=None, error=None):
        token = self.backend.identities.issue(actor, actor, 'owner')
        task = self.store.get_task(self.task)
        try:
            row = self.call('post_reviews', {'task_id': self.task, 'revision': revision or task['revision'],
                            'verdict': 'pass', 'notes_ref': self.notes}, {'X-Anpai-Session': token})
        except APIError as exc:
            if not (error is not None and exc.code == error):
                self._failed_reply = {'status': exc.status, 'code': exc.code, 'message': exc.message}
            check(error is not None and exc.code == error, 'review request hit the wrong guard')
            return
        if error is not None:
            self._failed_reply = row
        check(error is None, 'invalid local review was recorded')
        self.review = row

    def advance(self):
        self.verified_controller_write('start', PARENT, '--actor', 'fixture-worker', '--model', 'fixture-model')
        write(self.left, f'2.code/{PARENT}.txt', 'Synthetic deliverable\n')
        write(self.left, f'4.eval/loops/{PARENT}.md', 'Synthetic work completed\n')
        self.baseline = self.project_files()
        self.verified_controller_write('submit', PARENT, '--actor', 'fixture-worker', '--summary', 'Fixture complete')
        self.expect_scan()

    def accept(self):
        self.create_run('open')
        self.record_review(error='REVIEW_REQUIRED')
        report = '4.eval/reports/fixture-review.md'
        write(self.left, report, 'Synthetic controller review\n')
        self.baseline = self.project_files()
        self.verified_controller_write('review', PARENT, '--decision', 'accept', '--reviewer', 'fixture-reviewer',
                                       '--route-class', 'balanced', '--model', 'fixture-model', '--report', report,
                                       '--reason', 'Synthetic independent review passed')
        self.expect_scan()

    def loss(self, phase):
        ledger = self.left / '4.eval/control/events.jsonl'
        saved = self.left / '4.eval/control/events.unavailable'
        (ledger if phase == 'disconnect' else saved).rename(saved if phase == 'disconnect' else ledger)
        self.baseline = self.project_files()
        self.expect_scan('unavailable' if phase == 'disconnect' else 'settled')

    def stale_review(self):
        with self.store._write():
            self.record_review()
            previous = self.review
            run = self.create_run('after-review')
            self.store.transition_run(run['id'], 'done')
        check(self.current()['blocked_reason'] == 'REVIEW_REQUIRED', 'old Run watermark applied')
        evidence = self.call('post_v1_content', {'text': 'Synthetic revision change', 'media_type': 'text/plain'})
        self.call('patch_tasks_id', {'evidence': [evidence]}, {'If-Match': f'"{previous["revision"]}"'}, id=self.task)
        self.record_review(revision=previous['revision'], error='CONFLICT')
        self.expect_scan()

    def rejected(self, phase):
        original = self.current()
        params = {key: original[key] for key in ('task_id', 'source_ref', 'source_revision', 'source_state', 'state')}
        next_revision = original['source_revision'] + 1
        if phase == 'duplicate':
            self.send(params)
            return
        if phase in ('backwards', 'same-revision-changed'):
            if phase == 'backwards':
                params['source_revision'] -= 1
            params.update(source_state='running', state='running')
            self.send(params, error=-32602)
            return
        params['source_revision'] = next_revision
        if phase in ('wrong-project', 'wrong-node'):
            params['source_ref'] = {**self.ref, **({'project': 'graph-right'} if phase == 'wrong-project'
                                                else {'node': 'followup'})}
        if phase == 'unknown-state':
            self.send({**params, 'source_state': 'unknown'}, error=-32602)
        elif phase == 'bad-mapping':
            self.send({**params, 'state': 'done'}, error=-32602)
        elif phase == 'disabled':
            # Hold the transport open between policy commit and shutdown. The
            # real host must reject even a frame from the previously live peer.
            with patch.object(self.runtime, 'sync_plugin'):
                self.configure_graph(False)
                self.send(params, error=-32003)
            self.runtime.sync_plugin('graph')
            check(self.configure_graph()['runtime']['state'] == 'running', 'Graph did not reconnect')
            self.expect_scan()
        elif phase == 'revoked':
            self.configure_graph(project=False)
            self.send(params, error=-32003)
            self.configure_graph()
            self.expect_scan()
        else:
            self.send(params, error=-32003, foreign=phase == 'unregistered')

    def _inject_errors(self):
        found = []
        for root in (getattr(self, 'audit', None), getattr(self, 'foreign', None)):
            if root is None:
                continue
            path = Path(root) / 'inject-error.json'
            try:
                found.append(json.loads(path.read_text(encoding='utf-8')))
            except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
                continue
        return found

    def _failure_text(self, phase, exc):
        # The socket error stays the original sentence. The frozen driver prints
        # that as "step 返回失败" and then deletes its temp dir, so the scene
        # also goes to a directory that outlives the run.
        head = str(exc) if type(exc) is ValueError else f'{type(exc).__name__}: {exc}'
        try:
            _persist_step_failure({
                'phase': _display_phase(phase),
                'request': phase,
                'raw': self._failed_reply,
                'state': {
                    'probe': self.probe,
                    'task': getattr(self, 'task', None),
                    'scan': self.scan[1] if self.scan else None,
                    'inject_errors': self._inject_errors(),
                },
            })
        except Exception:
            pass
        return head

    def step(self, request):
        check(self.started and request.keys() == {'op', 'cmd', 'name'}, 'invalid Graph projection phase')
        phase = request['name']
        self._failed_reply = None
        try:
            if phase == 'advance':
                self.advance()
            elif phase in {'disconnect', 'reconnect'}:
                self.loss(phase)
            elif phase == 'accepted-open-run':
                self.accept()
            elif phase == 'accepted-no-review':
                self.store.transition_run('fixture-run-open', 'done')
                self.record_review('fixture-worker', error='FORBIDDEN')
                self.expect_scan()
            elif phase == 'stale-review':
                self.stale_review()
            elif phase == 'independent-review':
                self.record_review()
                self.expect_scan()
            else:
                check(phase in {'duplicate', 'backwards', 'same-revision-changed', 'wrong-project', 'wrong-node',
                                'unknown-state', 'bad-mapping', 'unregistered', 'disabled', 'revoked'},
                      'unsupported point 07 step')
                self.rejected(phase)
            return {}
        except Exception as exc:
            raise ValueError(self._failure_text(phase, exc)) from exc

    def observe(self, request):
        check(self.started and request.keys() == {'op', 'cmd', 'name'}, 'invalid Graph observation request')
        check(self.project_files() == self.baseline, 'unexpected change to isolated Graph files')
        diagnostic = self.audit / 'writes.jsonl'
        attempts = [json.loads(line) for line in diagnostic.read_text().splitlines()] if diagnostic.exists() else []
        observations = rows(self.store, 'SELECT * FROM task_projection_observations WHERE task_id=?', self.task)
        runs = rows(self.store, 'SELECT rowid AS watermark, * FROM runs WHERE task_id=? ORDER BY rowid', self.task)
        review = self.store.get_review(self.review['id']) if self.review else None
        return {'observation': {
            'direct_writes': {name: attempts.count(name) for name in ('graph', 'sqlite', 'control')},
            'observation_count': len(observations),
            'source_unavailable': self.call('get_v1_plugins_id', id='graph')['runtime'].get('reason'),
            'open_runs': sum(run['status'] not in ('done', 'failed') for run in runs),
            'run_watermark': runs[-1]['watermark'] if runs else 0,
            'review': ({'task_revision': review['revision'], 'run_watermark': review['run_watermark'],
                        'reviewer': review['reviewer_bot'], 'executor': runs[-1]['executor'] if runs else None} if review else None),
        }}
