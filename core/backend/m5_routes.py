"""M5 dispatch for routes already in A2. Missing domains fail closed.

Domain modules export the named entry point with the standard backend handler
signature. Keep HTTP registration here for these operations. Domain handlers
own their validation and authorization. Action handlers must use the action
gate and, for plugin execution, the authenticated plugin host.
"""
import json
import re
import sys
import time
import uuid
from functools import partial
from importlib import import_module
from urllib.parse import unquote

from core.api import APIError
from core.api.service import Handler, LocalService
from core.plugin_host.schema import valid

from .events import atomic
from .registry import API, ROUTES, caller
from .workspace_project import ensure


_HTTP = {
    'views_routes': ('get_views_board', 'get_views_stop', 'get_views_handoff',
                     'get_views_inbox', 'get_views_handoff_export'),
    'distribution_routes': ('get_distribution', 'post_distribution',
                            'post_distribution_sync', 'get_distribution_check'),
    'lines_routes': ('get_lines', 'post_lines'),
    'memory_read_routes': ('get_memory',),
    'memory_write_routes': ('post_memory',),
}
_WORKSPACE_ACTIONS = frozenset({'initialize', 'mount', 'check'})
_WORKSPACE_TITLES = {'initialize': '新建工作空间', 'mount': '接入工作空间', 'check': '检查工作空间'}
_CORE_ACTIONS = {
    'rebuild_views': 'views_routes',
    'start_connector': 'distribution_routes',
    'guarded_tool': 'guarded_actions',
    'set_gate_policy': 'guarded_actions',
    'wrap': 'candidate_actions',
    'memory_preview': 'memory_actions',
    'memory_propose': 'memory_actions',
    'memory_rollback': 'memory_actions',
    'read_shared_memory': 'memory_read_actions',
}
_DECISIONS = {
    'accept_candidate': 'candidate_approval',
    'memory_propose': 'memory_actions',
    'set_gate_policy': 'guarded_actions',
}


def _entry(module, name, *, required):
    qualified = f'{__package__}.{module}'
    try:
        domain = import_module(qualified)
    except ModuleNotFoundError as exc:
        if exc.name != qualified:
            raise
        domain = None
    handler = getattr(domain, name, None)
    if handler is None and required:
        raise APIError(501, 'NOT_IMPLEMENTED')
    return handler


def _http(module, operation, backend, params, query, body, headers):
    if module not in ('memory_read_routes', 'memory_write_routes'):
        caller(headers)
    return _entry(module, operation, required=True)(backend, params, query, body, headers)


def _workspace_view(backend, saved):
    from .m3_routes import _action_view
    from .redact import action_history
    return action_history(_action_view(backend, saved), backend.redaction_values())


def _raw(text):
    """规则 B2、B3：原文照原样；超过 2000 个字留头尾各 1000 个字，中间单独一行。"""
    if len(text) <= 2000:
        return text
    return text[:1000] + f'\n…中间省略 {len(text) - 2000} 个字…\n' + text[-1000:]


def _workspace_context(action, arguments):
    """决定正文两行：第一行说要做什么，第二行是完整路径（顾问 §21.1）。

    发起方只有本机窗口（caller 拒绝会话头），查不到员工名，所以不写「{谁}」。
    """
    path = arguments.get('path') or ''
    return f'要{_WORKSPACE_TITLES[action]}' + ('\n' + _raw(path) if path else '')


def _record_workspace(backend, action, body, headers):
    from .decisions import create_decision
    from .m3_routes import _descriptor
    principal = caller(headers)
    path = ('workspace', action)
    gate = backend.action_gate
    try:
        effect = _descriptor(backend, body, path)
        request = gate.filter_request(body)
        item = gate.catalog.get(('plugin', 'workspace', action))
        if item is None or not valid(item['parameters'], request['arguments']):
            raise ValueError('invalid workspace action')
        verdict = gate.evaluate(request, path=path, declared_effect=effect)
        decision_id = None
        if verdict['outcome'] == 'decision':
            decision = create_decision(backend, _workspace_context(action, request['arguments']),
                ['批准', '拒绝'], '拒绝', action=request, action_approve_option='批准',
                caller={'principal': principal})
            decision_id = decision['id']
        if verdict['outcome'] == 'allow':
            saved = backend.store.create_action_invocation(uuid.uuid4().hex, principal,
                request['target'], action, request['arguments'], effect='local', outcome='allow',
                status='queued', shadow=False)
        else:
            saved = gate.record_action(backend.store, principal, request, decision_id=decision_id,
                                       path=path, declared_effect=effect)
    except ValueError:
        raise APIError(400, 'INVALID_REQUEST') from None
    return 201, _workspace_view(backend, saved)


def _finish_workspace(backend, invocation_id, principal, result):
    from .sessions import save_text
    text = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    ref = save_text(backend, text, principal)
    return backend.store.finish_local_action(invocation_id,
        'failed' if 'error' in result else 'succeeded', output_ref=ref)


def _workspace_action(action, backend, params, query, body, headers):
    status, recorded, fresh = backend.once('post_plugins_id_actions_action', params, headers, body,
                                           partial(_record_workspace, backend, action, body, headers))
    store = backend.store
    invocation_id = recorded['id']
    if fresh and recorded['outcome'] == 'allow':
        try:
            result = backend.m3.deliver_workspace_action(invocation_id)
            if action != 'check' and 'error' not in result:
                # The receipt of a workspace that is set up or mounted names its default project.
                result = {**result, 'default_project': ensure(backend.m3, recorded['arguments']['path'])}
            saved = _finish_workspace(backend, invocation_id, caller(headers), result)
        except Exception:
            # Fence a delivery that failed before its claim as well as one that
            # failed while running. A timed-out worker must not claim it later.
            with atomic(store):
                if store.get_action_invocation(invocation_id)['status'] in ('queued', 'running'):
                    store.finish_local_action(invocation_id, 'unknown')
            raise APIError(409, 'CONFLICT', '工作空间动作未完成。') from None
    else:
        deadline = time.monotonic() + 35
        while True:
            saved = store.get_action_invocation(invocation_id)
            if saved['status'] not in ('queued', 'running'):
                break
            if recorded['outcome'] != 'allow' or time.monotonic() >= deadline:
                raise APIError(409, 'CONFLICT')
            time.sleep(.02)
    if saved['status'] == 'unknown':
        raise APIError(409, 'CONFLICT', '工作空间动作结果待核对。')
    return status, _workspace_view(backend, saved)


def uninstall_plugin(backend, params, query, body, headers):
    caller(headers)
    if body is not None:
        raise APIError(400, 'INVALID_REQUEST')
    if params['id'] in ('graph', 'schedule', 'workspace'):
        raise APIError(405, 'METHOD_NOT_ALLOWED')
    raise APIError(501, 'NOT_IMPLEMENTED')


def _install_uninstall_route():
    if getattr(LocalService.route, '_m5_uninstall', False):
        return
    original = LocalService.route

    def route(service, method, path):
        match = re.fullmatch('/v1/plugins/([^/]+)', path) if method.lower() == 'delete' else None
        if match:
            plugin_id = unquote(match[1])
            if plugin_id and '/' not in plugin_id and '\x00' not in plugin_id:
                operation = API['paths']['/v1/plugins/{id}']['get']
                return {'operationId': 'delete_v1_plugins_id',
                        'parameters': operation.get('parameters', [])}, {'id': plugin_id}
        return original(service, method, path)

    route._m5_uninstall = True
    LocalService.route = route
    Handler.do_DELETE = Handler.request


def _test_control(fixture, request):
    if request.get('cmd') != 'configure':
        raise ValueError(f"unknown m5 command {request.get('cmd')!r}")
    if set(request) != {'op', 'cmd'}:
        raise ValueError('unsupported m5 configuration')
    backend = fixture.backend
    if (backend.probe is not fixture.probe
            or fixture.state.resolve() != (backend.data_dir / 'run' / 'test').resolve()):
        raise ValueError('m5 configuration requires the isolated test runtime')
    fixture.m5_config = {'enabled': True, 'root': str(backend.data_dir.resolve().parent)}
    return {'enabled': True}


def startup(backend):
    testing = sys.modules.get('core.testing')
    if testing is None or backend.probe is None:
        return
    original = testing.TestMode.handle
    if getattr(original, '_m5_control', False):
        return

    def handle(fixture, request):
        # The M5 control framework owns every m5 command once it is attached to the
        # test mode; this stopgap only answers configure before that lands.
        if request.get('op') == 'm5' and getattr(fixture, 'm5', None) is None:
            return _test_control(fixture, request)
        return original(fixture, request)

    handle._m5_control = True
    testing.TestMode.handle = handle


OPERATIONS = {op: partial(_http, module, op) for module, operations in _HTTP.items()
              for op in operations}
OPERATIONS['delete_v1_plugins_id'] = uninstall_plugin
ROUTES['delete_v1_plugins_id'] = ('DELETE', '/v1/plugins/{id}')
_install_uninstall_route()


def _workspace_entry(action, backend, params, query, body, headers):
    runtime = backend.m3
    if runtime.started and runtime.workspace_builtin is not None:
        return _workspace_action(action, backend, params, query, body, headers)
    return _entry('workspace_actions', action, required=True)(backend, params, query, body, headers)


def action_handler(request, path):
    target, action = request['target'], request['action']
    if target == {'kind': 'plugin', 'plugin_id': 'workspace'} and action in _WORKSPACE_ACTIONS:
        if path != ('workspace', action):
            raise APIError(400, 'INVALID_REQUEST')
        return partial(_workspace_entry, action)
    if target == {'kind': 'core'} and action in _CORE_ACTIONS:
        return _entry(_CORE_ACTIONS[action], action, required=True)
    return None


def record_event(backend, event, inserted):
    """Record domain work in the intake transaction, once per new Event.

    Plugin and schedule receipt paths can use this same callback after their
    own source checks. Consumers use Event provenance and stage durable work
    here. Filesystem effects belong to their post-commit consumers.
    """
    if not inserted:
        return
    for module in ('views_events', 'lines_events'):
        handler = _entry(module, 'record_event', required=False)
        if handler is not None:
            handler(backend, event)


def flush_event(backend):
    """Finish domain effects only after intake has released its transaction."""
    handler = _entry('views_events', 'after_commit', required=False)
    if handler is not None:
        handler(backend)


def answer_handler(action):
    """Resolve a domain answer handler only for the exact stored core target.

    Its input is (backend, answered_decision, kind, checked_action). It runs
    inside proof consumption and must verify the durable proposal binding before
    staging work in the ledger. Effects run after commit.
    """
    if action['target'] == {'kind': 'core'} and action['action'] in _DECISIONS:
        return _entry(_DECISIONS[action['action']], 'record_answer', required=True)
    return None
