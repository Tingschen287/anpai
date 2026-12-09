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
# 顾问 §21.1：整个目录查不了时，卡上没有「这里」指的那个目录，所以不照搬第 20.6 节的原句。
_FAILED = {
    'path_not_found': '工作空间的目录找不到了，可能被挪走或删掉了',
    'permission_denied': '工作空间的目录读不了',
    'path_conflict': '工作空间的目录不能用了，可能被换成了文件或链接',
}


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


def _raw(text):
    """规则 B2、B3：原文照原样；超过 2000 个字留头尾各 1000 个字，中间单独一行。"""
    if len(text) <= 2000:
        return text
    return text[:1000] + f'\n…中间省略 {len(text) - 2000} 个字…\n' + text[-1000:]


def _project(path):
    """chain_hash 的项目名：路径第一段是 00.projects 时取第二段，否则没有项目名。"""
    parts = path.split('/')
    return parts[1] if len(parts) > 1 and parts[0] == '00.projects' else None


def _issue_text(issue):
    """一条问题一句话：六种已知的码照 §5.5 和第 20.4 节，没见过的走兜底。"""
    code, path = issue.get('code'), _raw(issue.get('path') or '')
    if code == 'root_extra':
        return f'根目录多了「{path}」'
    if code == 'frontmatter_invalid':
        return f'「{path}」的内容看不懂' if path.endswith('work-graph.yaml') else f'「{path}」开头的信息格式不对'
    if code == 'number_conflict':
        return f'「{path}」的编号和别的重复了'
    if code == 'chain_hash':
        project = _project(path)
        return f'「{project}」的账本对不上' if project else f'「{path}」的账本对不上'
    if code == 'symlink_broken':
        return f'「{path}」这个链接指向的东西不在了'
    if code == 'symlink_escape':
        return f'「{path}」这个链接指到了工作空间外面'
    if path in ('', '.'):
        return '工作空间有个问题，没认出来是哪一种'
    return f'「{path}」有个问题，没认出来是哪一种'


def _check_context(issues, check_id):
    """决定正文两行（顾问 §21.1）：整个目录查不了和正常查出问题分开写。

    检查编号留在句尾：设置页要凭它把这条决定和这次检查对上。
    """
    if len(issues) == 1 and (issues[0].get('path') or '') in ('', '.'):
        first = '工作空间检查没做成'
        second = _FAILED.get(issues[0].get('code'), '工作空间有个问题，没认出来是哪一种')
    else:
        first = f'工作空间检查发现 {len(issues)} 个问题'
        items = [_issue_text(issue) for issue in issues[:3]]
        if len(issues) > 3:
            items.append('等')
        second = '、'.join(items)
    return f'{first}\n{second}（检查 {check_id}）'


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
            decision = create_decision(backend, _check_context(report['issues'], check_id),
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
