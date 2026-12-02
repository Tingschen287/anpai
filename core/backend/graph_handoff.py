"""Submit only the persisted successful Run's own Graph handoff."""
import hashlib
import json
import logging
import subprocess
import uuid

from core.api import APIError
from core.store import StoreError

from . import graph_dispatch
from .events import atomic, rows
from .sessions import load_text, save_text

_LOG = logging.getLogger(__name__)
_CLAIM = ('@anpai-graph-handoff', 'INTERNAL', '/graph/handoff/run')

_STATUS = ('@anpai-graph-handoff', 'INTERNAL', '/graph/handoff/status')
_ERRORS = (APIError, StoreError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError)
_STAGES = {'handoff': '读取交回', 'project': '确认项目', 'submit': '提交',
           'confirm': '保存回执', 'reconcile': '核对账本'}
_DIAGNOSES = {
    'HANDOFF_MISSING': '执行结束时没有可提交的交回。请检查执行输出。',
    'HANDOFF_UNAVAILABLE': '无法读取交回正文。请检查执行记录。',
    'PROJECT_UNAVAILABLE': '无法确认 Graph 项目。请检查项目绑定和 Graph 插件状态。',
    'GRAPH_READ_CHANGED': '读取时 Graph 已变化。请核对节点状态。',
    'GRAPH_INVALID': 'Graph 定义无效。请检查项目的 Graph 配置。',
    'GRAPH_HISTORY_INVALID': 'Graph 账本未通过校验。请检查项目账本。',
    'NODE_NOT_FOUND': '项目里找不到该节点。请检查项目的 Graph 配置。',
    'LOOP_LOG_NOT_UPDATED': '控制器拒绝提交。本次开工后，Loop 日志缺失、为空或内容未变化。'
                            '请补写本次尝试的记录，再由原执行者提交。',
    'VERIFICATION_FAILED': '节点验证未通过。请查看该尝试的验证结果，再处理失败项。',
    'ATTEMPT_CHANGED': '执行对应的 Graph 尝试已变化。请打开节点查看当前尝试。',
    'GRAPH_CHANGED': 'Graph 或节点约定已变化。请打开节点核对当前约定。',
    'VERIFICATION_BUDGET_EXHAUSTED': '节点的验证时间预算已用完。请检查项目和节点的预算。',
    'CONTROLLER_TIMEOUT': '控制器调用超时。',
    'CONTROLLER_RESPONSE_INVALID': '控制器回执无法识别。',
    'CONTROLLER_READ_FAILED': '控制器无法读取 Graph 数据。请核对节点状态。',
    'CONTROLLER_REFUSED': '控制器拒绝了请求。',
    'CONTROLLER_UNAVAILABLE': '无法运行 Graph 控制器。',
    'RECEIPT_NOT_SAVED': '服务未能保存提交回执。',
    'HANDOFF_ERROR': 'Graph 提交未完成。请检查项目节点和执行记录。',
}
_AMBIGUOUS = {'CONTROLLER_TIMEOUT', 'CONTROLLER_RESPONSE_INVALID', 'CONTROLLER_UNAVAILABLE',
              'CONTROLLER_REFUSED', 'RECEIPT_NOT_SAVED', 'HANDOFF_ERROR'}


def _notice(backend, run, attempt, status, detail):
    def record():
        mid = uuid.uuid4().hex
        ref = save_text(backend, f'Graph 第 {attempt} 次尝试{detail}', _STATUS[0])
        backend.store.append_message(run['session_id'], {
            'mid': mid, 'thread': run['task_id'], 'from': _STATUS[0], 'to': run['executor'],
            'kind': 'notice', 'trust': 'owner', 'hop': 0, 'body_ref': ref,
        }, turn_id=run['id'])
        backend.store.append_stream_event('task.updated', backend.store.get_task(run['task_id']))
        return 201, {'mid': mid}

    backend.store.execute_idempotent(*_STATUS, f"{run['id']}:{status}", {'run_id': run['id'], 'status': status},
                                     record, expires_at='9999-12-31T23:59:59Z')


def _failure(backend, run, receipt, stage, code):
    attempt = receipt['attempt']
    _LOG.warning('Graph handoff stage=%s reason=%s run_id=%s task_id=%s attempt=%d',
                 stage, code, run['id'], run['task_id'], attempt)
    text = f' · {_STAGES[stage]}失败。{_DIAGNOSES[code]}'
    if stage in ('submit', 'confirm', 'reconcile') and code in _AMBIGUOUS:
        text = f' · {_STAGES[stage]}结果未确认。{_DIAGNOSES[code]}请先在 Graph 核对本次尝试的提交状态。'
    elif stage == 'project' and code in _AMBIGUOUS:
        text += '请检查项目绑定和 Graph 插件状态。'
    try:
        with atomic(backend.store):
            if backend.dispatch_ledger.graph_submission(run['id']) is None:
                _notice(backend, run, attempt, 'failure', text)
    except (StoreError, OSError, ValueError):
        _LOG.warning('Graph handoff stage=notice reason=STATUS_NOT_SAVED run_id=%s task_id=%s attempt=%d',
                     run['id'], run['task_id'], attempt)


def _error_code(error, stage):
    if isinstance(error, graph_dispatch.ControllerError):
        return error.code
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return 'CONTROLLER_TIMEOUT'
    if stage == 'handoff':
        return 'HANDOFF_UNAVAILABLE'
    if stage == 'project' and isinstance(error, (OSError, ValueError)):
        return 'PROJECT_UNAVAILABLE'
    if stage == 'confirm':
        return 'RECEIPT_NOT_SAVED'
    if isinstance(error, (OSError, subprocess.SubprocessError)):
        return 'CONTROLLER_UNAVAILABLE'
    return 'HANDOFF_ERROR'


def handoff_id(backend, run_id):
    """Find the message actually persisted for this turn, never a supplied body."""
    found = rows(backend.store, """SELECT m.mid FROM messages m
        JOIN session_messages sm ON sm.mid=m.mid JOIN idempotency i ON i.key=m.mid
        JOIN runs r ON r.session_id=sm.session_id AND r.id=?
        WHERE m.kind='handoff' AND i.principal='@anpai-turns' AND i.method='INTERNAL'
          AND i.path='/messages/turn' AND json_extract(i.response,'$.turn_id')=r.id
        ORDER BY sm.seq""", run_id)
    return found[0]['mid'] if len(found) == 1 else None


def _recover_submission(backend, root, run, receipt, mid):
    if backend.dispatch_ledger.graph_submission(run['id']) is not None:
        return False
    node = graph_dispatch._controller(root, 'read-node', receipt['node'])['node']
    history = node['status_history']
    starts = [event for event in history if event['event_type'] == 'node_started'
              and event['event_id'] == receipt['event_id'] and event['attempt'] == receipt['attempt']
              and (event.get('actor') or {}).get('id') == run['executor']]
    digest = hashlib.sha256(mid.encode('utf-8', 'surrogatepass')).hexdigest()
    found = [event for event in history if event['event_type'] == 'node_submitted'
             and event['attempt'] == receipt['attempt'] and (event.get('actor') or {}).get('id') == run['executor']
             and (event.get('reason_digest') or {}).get('length') == len(mid)
             and (event.get('reason_digest') or {}).get('sha256') == digest]
    if node['id'] != receipt['node'] or len(starts) != 1 or len(found) != 1:
        return False
    return _confirm(backend, run, receipt, mid, found[0]['event_id'], recovered=True)


def _confirm(backend, run, receipt, mid, event_id, *, recovered=False):
    with atomic(backend.store):
        if backend.dispatch_ledger.graph_submission(run['id']) is not None:
            return False
        backend.dispatch_ledger.confirm_graph_submission(run['id'], mid, event_id)
        detail = ('提交已确认。服务已从 Graph 账本找回原提交回执。' if recovered else '已提交。')
        _notice(backend, run, receipt['attempt'], 'confirmed', detail)
    if recovered:
        _LOG.warning('Graph handoff stage=reconcile reason=SUBMISSION_RECOVERED run_id=%s task_id=%s attempt=%d',
                     run['id'], run['task_id'], receipt['attempt'])
    return True


def submit(backend, run_id, mid):
    """Claim once; recover a lost reply by reading, never repeating the checks."""
    store = backend.store
    stage = None
    root = None
    try:
        run = store.get_run(run_id)
        receipt = backend.dispatch_ledger.graph_run(run_id)
        if receipt is None:
            return False
        task = store.get_task(run['task_id'])
        session = store.get_session(run['session_id'])
        turn = store.get_turn(run_id)
        found = rows(store, """SELECT m.* FROM messages m JOIN session_messages sm ON sm.mid=m.mid
            JOIN idempotency i ON i.key=m.mid WHERE m.mid=? AND sm.session_id=?
              AND m.kind='handoff' AND i.principal='@anpai-turns' AND i.method='INTERNAL'
              AND i.path='/messages/turn' AND json_extract(i.response,'$.turn_id')=?""",
                     mid, run['session_id'], run_id)
        if (len(found) != 1 or handoff_id(backend, run_id) != mid
                or run['status'] != 'done' or turn['state'] != 'succeeded'
                or turn['session_id'] != run['session_id'] or session['bot_id'] != run['executor']
                or found[0]['from'] != run['executor'] or found[0]['to'] != task['owner_bot']
                or found[0]['thread'] != run['task_id']
                or receipt.get('run_id') != run_id
                or task.get('graph_ref') != {key: receipt.get(key) for key in ('project', 'node')}
                or type(receipt.get('attempt')) is not int or receipt['attempt'] < 1
                or not isinstance(receipt.get('event_id'), str) or not receipt['event_id']):
            return False
        # Ensure the persisted handoff itself is readable; its text never supplies identity.
        stage = 'handoff'
        load_text(backend, json.loads(found[0]['body_ref']))
        stage = 'project'
        if backend.dispatch_ledger.graph_submission(run_id) is not None:
            return False
        root = graph_dispatch._project_root(backend, task['graph_ref'])
        project = graph_dispatch._controller(root, 'read-project')
        if project['project_root'] != str(root) or project['project']['id'] != receipt['project']:
            raise graph_dispatch.ControllerError('PROJECT_UNAVAILABLE')
        claimed = []

        def claim():
            claimed.append(True)
            return 201, {'run_id': run_id, 'handoff_id': mid}

        store.execute_idempotent(*_CLAIM, run_id, {'run_id': run_id, 'handoff_id': mid}, claim,
                                 expires_at='9999-12-31T23:59:59Z')
        if not claimed:
            stage = 'reconcile'
            return _recover_submission(backend, root, run, receipt, mid)
        stage = 'submit'
        result = graph_dispatch._controller(
            root, 'submit', receipt['node'], '--actor', run['executor'], '--summary', mid,
            '--expected-attempt', str(receipt['attempt']),
            '--expected-start-event-id', receipt['event_id'], timeout=None)
        if (result.get('created') is True and result.get('state') == 'submitted'
                and result.get('node_id') == receipt['node'] and result.get('attempt') == receipt['attempt']
                and isinstance(result.get('event_id'), str) and result['event_id']):
            stage = 'confirm'
            return _confirm(backend, run, receipt, mid, result['event_id'])
        raise graph_dispatch.ControllerError('CONTROLLER_RESPONSE_INVALID')
    except _ERRORS as error:
        if stage is None:
            return False
        code = _error_code(error, stage)
        _failure(backend, run, receipt, stage, code)
        if stage in ('submit', 'confirm') and code in _AMBIGUOUS:
            # A lost reply is not proof that verification or submission did not run.
            try:
                return _recover_submission(backend, root, run, receipt, mid)
            except _ERRORS as recovery_error:
                _failure(backend, run, receipt, 'reconcile', _error_code(recovery_error, 'reconcile'))
        return False


def submit_finished(backend, run_id):
    mid = handoff_id(backend, run_id)
    if mid:
        return submit(backend, run_id, mid)
    receipt = backend.dispatch_ledger.graph_run(run_id)
    if receipt is not None:
        run = backend.store.get_run(run_id)
        if run['status'] == 'done':
            _failure(backend, run, receipt, 'handoff', 'HANDOFF_MISSING')
    return False


def recover_finished(backend, run_id):
    """Replay only an existing claim; never initiate checks on an explicit Run replay."""
    mid = handoff_id(backend, run_id)
    if not mid or not backend.dispatch_ledger.graph_handoff_claimed(run_id, mid):
        return False
    return submit(backend, run_id, mid)
