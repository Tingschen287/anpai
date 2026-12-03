"""Scheduled workspace health and the window's current, read-only report."""
import uuid

from core.api import APIError
from core.api.service import LocalService
from core.plugin_host import PluginError
from core.store.workspace_checks import selected_path

from .decisions import create_decision
from .events import atomic
from .registry import ROUTES, caller
from .workspace_project import ensure

_PLUGIN = 'workspace'
_ACTION = ('workspace', 'check')


def _available(runtime):
    access = runtime.authorize(_PLUGIN)
    return access.enabled and 'actions.invoke' in access.grants


def _inspect(runtime, path):
    backend = runtime.backend
    gate, store = backend.action_gate, backend.store
    request = {'target': {'kind': 'plugin', 'plugin_id': _PLUGIN},
               'action': 'check', 'arguments': {'path': path}}
    verdict = gate.evaluate(request, path=_ACTION, declared_effect='local')
    if verdict['outcome'] != 'allow' or gate.filter_request(request) != request:
        raise APIError(403, 'FORBIDDEN')

    invocation = uuid.uuid4().hex
    store.create_action_invocation(invocation, backend.local_principal, request['target'],
        request['action'], request['arguments'], effect='local', outcome='allow',
        status='queued', shadow=False)
    try:
        result = runtime.deliver_workspace_action(invocation)
    except Exception:
        with atomic(store):
            if store.get_action_invocation(invocation)['status'] in ('queued', 'running'):
                store.record_gate_check(invocation, 'allow', shadow=False, status='unknown')
        raise

    failed = 'error' in result
    store.record_gate_check(invocation, 'allow', shadow=False, status='failed' if failed else 'succeeded')
    if failed:
        result = {'id': invocation, 'passed': False,
                  'issues': [{'code': result['error']['code'], 'path': '.'}]}
    return gate._filter(result)


def consume_schedule(runtime, event, payload):
    """Only called from the built-in schedule's verified delivery receipt."""
    if payload['kind'] != 'health' or not _available(runtime):
        return
    backend = runtime.backend
    store = backend.store
    key = event['dedupe_key']
    path = selected_path(store)
    if path is None or store.m5.list_workspace_checks(event_key=key):
        return
    # The Decision belongs to the workspace's default project and shows in that project's inbox.
    project = ensure(runtime, path)

    report = _inspect(runtime, path)
    with atomic(store):
        # Recheck under the writer lock. Check, Decision and notifications must
        # commit together, including when a previous schedule ACK was lost.
        if store.m5.list_workspace_checks(event_key=key):
            return
        check_id = 'check-' + uuid.uuid4().hex
        decision_id = None
        if not report['passed']:
            store.append_stream_event('check.failed', {
                'id': check_id, 'passed': False,
                'issues': [f"{issue['code']}:{issue['path']}" for issue in report['issues']],
            })
            options = ['已处理', '稍后处理']
            decision = create_decision(backend,
                f"工作空间日检发现 {len(report['issues'])} 项问题（检查 {check_id}）。",
                options, options[1], project=project)
            decision_id = decision['id']
        store.m5.record_workspace_check(check_id, path, report['passed'], report['issues'],
                                        event_key=key, decision_id=decision_id)


def get_workspace_check(backend, params, query, body, headers):
    caller(headers)
    path = selected_path(backend.store)
    if path is None:
        raise APIError(404, 'NOT_FOUND')
    if not _available(backend.m3):
        raise APIError(403, 'FORBIDDEN')
    try:
        report = _inspect(backend.m3, path)
    except PluginError:
        raise APIError(409, 'CONFLICT', '工作空间体检未完成。') from None
    # The report names the project the workspace belongs to; a workspace keeps its first one.
    return 200, {**report, 'default_project': ensure(backend.m3, path)}


OPERATIONS = {'get_workspace_check': get_workspace_check}
_PATH = '/v1/workspace/check'
ROUTES['get_workspace_check'] = ('GET', _PATH)

# M5 settings reads this local operation alongside the fixed A2 routes.
_original_route = LocalService.route


def _route(service, method, path):
    if (method == 'get' and path == _PATH
            and 'get_workspace_check' in getattr(service.backend, 'operations', {})):
        return {'operationId': 'get_workspace_check'}, {}
    return _original_route(service, method, path)


LocalService.route = _route
