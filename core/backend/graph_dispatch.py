"""Start a configured Graph node through the repository's controller."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

from core.api import APIError
from core.store import StoreError

from . import briefs

CONTROLLER = Path(__file__).resolve().parents[2] / 'project-control' / 'projectctl.py'
PROJECT = re.compile(r'[a-z0-9][a-z0-9-]{0,63}')
NODE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}')
MAX_CONFIG = 64 * 1024
CONTROLLER_CALL_TIMEOUT_SECONDS = 30
# A repeated attempt also needs read-node, so allow up to three calls.
CONTROLLER_TOTAL_BUDGET_SECONDS = 3 * CONTROLLER_CALL_TIMEOUT_SECONDS


class ControllerTimeout(APIError):
    def __init__(self):
        super().__init__(409, 'CONFLICT', 'Graph 控制器调用超时，未创建 Run。')


class ControllerError(ValueError):
    """An allowlisted diagnosis with no controller-provided text."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _controller_error(command, result):
    error = result.get('error') if isinstance(result, dict) and result.get('ok') is False else None
    if not isinstance(error, str):
        return 'CONTROLLER_RESPONSE_INVALID'
    if command == 'submit':
        if error.startswith('durable Loop log must be non-empty and updated after start: '):
            return 'LOOP_LOG_NOT_UPDATED'
        if error.startswith('verification failed; node remains running; inspect '):
            return 'VERIFICATION_FAILED'
        if error in ('expected attempt does not match current start',
                     'expected start event does not match current start',
                     'node attempt changed during verification'):
            return 'ATTEMPT_CHANGED'
        if error in ('work-graph.yaml changed during verification; evidence was not submitted',
                     'work-graph.yaml changed before submission event; evidence was not submitted',
                     'node contract changed during verification; evidence was not submitted',
                     'node contract changed after start; block/resume and start a new attempt'):
            return 'GRAPH_CHANGED'
        if error == 'no elapsed-time budget remains for verification':
            return 'VERIFICATION_BUDGET_EXHAUSTED'
    if command.startswith('read-'):
        code = error.partition(': ')[0]
        return {
            'graph_changed_retry': 'GRAPH_READ_CHANGED',
            'graph_invalid': 'GRAPH_INVALID',
            'history_invalid': 'GRAPH_HISTORY_INVALID',
            'ledger_chain_invalid': 'GRAPH_HISTORY_INVALID',
            'project_unresolved': 'PROJECT_UNAVAILABLE',
            'node_not_found': 'NODE_NOT_FOUND',
        }.get(code, 'CONTROLLER_READ_FAILED')
    return 'CONTROLLER_REFUSED'


def _project_root(backend, ref):
    if (not isinstance(ref, dict) or set(ref) != {'project', 'node'}
            or not isinstance(ref['project'], str) or not PROJECT.fullmatch(ref['project'])
            or not isinstance(ref['node'], str) or not NODE.fullmatch(ref['node'])):
        raise ValueError('invalid Graph reference')
    runtime = backend.m3
    connection = runtime.graph_builtin
    if connection is None or runtime.host.connections.get('graph') is not connection:
        raise ValueError('built-in Graph unavailable')
    access = backend.store.get_plugin_access('graph')
    if not access['enabled']:
        raise ValueError('Graph disabled')
    config = connection.cwd / 'projects.json'
    fd = os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('invalid Graph configuration')
        raw = stream.read(MAX_CONFIG + 1)
    if len(raw) > MAX_CONFIG:
        raise ValueError('oversized Graph configuration')
    projects = json.loads(raw)
    if not isinstance(projects, dict):
        raise ValueError('invalid Graph configuration')
    workspace = briefs.workspace(backend)
    roots = {}
    for project, relative in projects.items():
        if (not isinstance(project, str) or not PROJECT.fullmatch(project)
                or not isinstance(relative, str) or not relative):
            raise ValueError('invalid Graph binding')
        path = Path(relative)
        if path.is_absolute() or '..' in path.parts:
            raise ValueError('invalid Graph path')
        root = workspace / path
        if root.resolve() != root or not root.is_dir():
            raise ValueError('invalid Graph project root')
        roots[project] = root
    if len(roots) != len(set(roots.values())) or ref['project'] not in roots:
        raise ValueError('missing or ambiguous Graph project')
    root = roots[ref['project']]
    graph = root / 'work-graph.yaml'
    lock = root / '4.eval/control/.projectctl.lock'
    if (graph.is_symlink() or not graph.is_file() or lock.resolve() != lock
            or (lock.exists() and not lock.is_file())):
        raise ValueError('unsafe Graph controller path')
    return root


def _controller(root, *args, timeout=CONTROLLER_CALL_TIMEOUT_SECONDS):
    python = [sys.executable, '-I', '-B']
    vendor = CONTROLLER.parent / 'vendor'
    if vendor.is_dir():
        python.extend(('-S', '-c',
                       "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
                       "runpy.run_path(sys.argv.pop(1), run_name='__main__')", str(vendor)))
    process = subprocess.run(
        [*python, str(CONTROLLER), '--project', str(root), '--format', 'json', *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=timeout, check=False,
    )
    try:
        result = json.loads(process.stdout)
    except (ValueError, UnicodeError):
        raise ControllerError('CONTROLLER_RESPONSE_INVALID') from None
    if process.returncode:
        raise ControllerError(_controller_error(args[0], result))
    expected_type = list if args and args[0] == 'next' else dict
    if (not isinstance(result, dict) or result.get('ok') is not True
            or not isinstance(result.get('result'), expected_type)):
        raise ControllerError('CONTROLLER_RESPONSE_INVALID')
    return result['result']


def start(backend, ref, actor, model, prior_attempts=(), *, deadline=None,
          expected_status=None, expected_attempt=None, start_reason=None, reconcile=None):
    """Return the real start receipt, or fail closed without creating a Run."""
    try:
        if deadline is None:
            deadline = time.monotonic() + CONTROLLER_TOTAL_BUDGET_SECONDS
        root = _project_root(backend, ref)

        def call(*args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Graph controller budget exhausted')
            result = _controller(root, *args, timeout=min(CONTROLLER_CALL_TIMEOUT_SECONDS, remaining))
            if time.monotonic() >= deadline:
                raise TimeoutError('Graph controller budget exhausted')
            return result

        project = call('read-project')
        if project['project_root'] != str(root) or project['project']['id'] != ref['project']:
            raise ValueError('Graph project identity mismatch')
        if prior_attempts or reconcile is not None:
            node = call('read-node', ref['node'])['node']
            history = node['status_history']
            for receipt in prior_attempts:
                if not any(event['event_type'] == 'node_started'
                           and event['event_id'] == receipt['event_id']
                           and event['attempt'] == receipt['attempt'] for event in history):
                    raise ValueError('Graph attempt receipt mismatch')
            if node['id'] != ref['node']:
                raise ValueError('Graph node mismatch')
            if start_reason:
                digest = hashlib.sha256(start_reason.encode('utf-8', 'surrogatepass')).hexdigest()
                matches = [event for event in history if event['event_type'] == 'node_started'
                           and (event.get('reason_digest') or {}).get('length') == len(start_reason)
                           and (event.get('reason_digest') or {}).get('sha256') == digest]
                # A request can only recover its own still-unconsumed start.
                # In particular, rework needs a new request and a new key.
                if matches and (len(matches) != 1 or node['status'] != 'running'
                                or history[-1]['event_id'] != matches[0]['event_id']):
                    raise ValueError('Graph request already started an attempt')
            if node['status'] == 'running' and reconcile is not None:
                return reconcile(node, prior_attempts)
            if prior_attempts and node['status'] != 'rework':
                raise ValueError('Graph attempt already dispatched')
        guards = ()
        if expected_status is not None or expected_attempt is not None:
            if expected_status != 'rework' or type(expected_attempt) is not int or expected_attempt < 1:
                raise ValueError('invalid expected Graph state')
            guards = ('--expected-status', expected_status, '--expected-attempt', str(expected_attempt))
        elif reconcile is not None:
            # The read and write belong to separate controller calls. Pin both
            # state and attempt so an intervening external start/rework cannot
            # turn an unknown start into a new attempt.
            attempts = node['attempts']
            previous = attempts[-1]['attempt'] if attempts else 0
            if type(previous) is not int or previous < 0:
                raise ValueError('invalid Graph attempt')
            guards = ('--expected-status', node['status'], '--expected-attempt', str(previous))
        reason = ('--reason', start_reason) if start_reason else ()
        result = call('start', ref['node'], '--actor', actor, '--model', model, *reason, *guards)
        if (result.get('node_id') != ref['node'] or result.get('state') != 'running'
                or type(result.get('attempt')) is not int or result['attempt'] < 1
                or not isinstance(result.get('event_id'), str) or not result['event_id']
                or result.get('created') is not True):
            raise ValueError('invalid Graph start receipt')
        return {'project': ref['project'], 'node': ref['node'],
                'attempt': result['attempt'], 'event_id': result['event_id']}
    except (TimeoutError, subprocess.TimeoutExpired):
        raise ControllerTimeout() from None
    except (OSError, ValueError, TypeError, KeyError, StoreError, subprocess.SubprocessError):
        # Controller diagnostics may contain private paths or other user data.
        raise APIError(409, 'CONFLICT', 'Graph 控制器未确认节点开工。') from None
