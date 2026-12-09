"""Core memory actions. The preview reads a CLI cache and records per-item proposals; it never
writes the shared area. Propose and rollback belong to the batch tickets and stay unimplemented."""
import copy
import hashlib
import json
import re
import time
import uuid
from pathlib import Path

from core.api import APIError
from core.backend.events import atomic
from core.backend.redact import action_history
from core.backend.registry import caller
from core.backend.sessions import content_ref, load_text, save_text
from core.memory import check_root, preview
from core.memory.workspace import capture, root as workspace
from core.store.memory_batch import MemoryBatches
from core.memory.batch_actions import (
    memory_propose as memory_propose,
    memory_rollback as memory_rollback,
    record_answer as record_answer,
    start_batches,
)
from core.plugin_host.schema import valid

MEMORY_PREVIEW = ('core', None, 'memory_preview')
PARAMETERS = {'type': 'object', 'properties': {'path': {'type': 'string'}},
              'required': ['path'], 'additionalProperties': False}
REGISTRATION = {'effect': 'local', 'outcome': 'allow', 'parameters': copy.deepcopy(PARAMETERS)}


def _abbrev(text):
    """规则 A3：短写超过 40 个字，留开头 20 个字、结尾 19 个字，中间放「…」。"""
    return text if len(text) <= 40 else text[:20] + '…' + text[-19:]


def _path_short(path):
    """规则 A1：路径短写只留最后一段；去掉末尾「/」后是空的，就写整个路径。"""
    trimmed = path.rstrip('/')
    return _abbrev(trimmed.rsplit('/', 1)[-1]) if trimmed else _abbrev(path)


def _raw(text):
    """规则 B2、B3：原文照原样；超过 2000 个字留头尾各 1000 个字，中间单独一行。"""
    if len(text) <= 2000:
        return text
    return text[:1000] + f'\n…中间省略 {len(text) - 2000} 个字…\n' + text[-1000:]


def _preview_context(path):
    """决定正文三行：短写、完整路径、影响（顾问 §21.1）。

    发起方只有本机窗口（caller 拒绝会话头），查不到员工名，所以不写「{谁}」。
    """
    short = _path_short(path)
    lines = [f'要读取 {short}，整理出要记住的内容']
    if path != short:  # 规则 B4：原文和短写一模一样时不另起这一行
        lines.append(_raw(path))
    lines.append('批准后只生成预览。写进记忆还要你再批一次')
    return '\n'.join(lines)


def startup(backend):
    """Advertise the preview in the trusted catalog from the first start; an operator rule stays."""
    _advertise_preview(backend)
    start_batches(backend)


def _advertise_preview(backend):
    backend.action_gate.catalog.setdefault(MEMORY_PREVIEW, copy.deepcopy(REGISTRATION))


def memory_preview(backend, params, query, body, headers):
    """POST /v1/actions {target: core, action: memory_preview, arguments: {path}}.

    The gate records the invocation inside the idempotent transaction; the scan runs after it,
    outside the ledger, and its output is attached before the invocation succeeds.
    """
    principal = caller(headers)
    gate, store = backend.action_gate, backend.store
    _advertise_preview(backend)
    forbidden = [backend.data_dir]
    try:
        forbidden.append(Path.home())
    except RuntimeError:
        pass  # no home to protect
    roots = []

    def record():
        try:
            request = gate.filter_request(body)
            item = gate.catalog.get(MEMORY_PREVIEW)
            if item is None or item['effect'] != 'local' or not valid(PARAMETERS, request['arguments']):
                raise ValueError('invalid preview request')
            verdict = gate.evaluate(request)
            roots.append(check_root(request['arguments']['path'], forbidden=forbidden))
            decision_id = None
            if verdict['outcome'] == 'decision':
                from .decisions import create_decision
                decision_id = create_decision(backend, _preview_context(request['arguments']['path']),
                                              ['批准', '拒绝'], '拒绝',
                                              action=request, action_approve_option='批准',
                                              caller={'principal': principal})['id']
            if verdict['outcome'] == 'allow':
                saved = store.create_action_invocation(uuid.uuid4().hex, principal, request['target'],
                    request['action'], request['arguments'], effect='local', outcome='allow',
                    status='queued', shadow=False)
                MemoryBatches(store).bind_origin('preview', saved['id'], capture(workspace(backend), missing_ok=True))
            else:
                saved = gate.record_action(store, principal, request, decision_id=decision_id)
        except ValueError:
            raise APIError(400, 'INVALID_REQUEST') from None
        return 201, _view(backend, saved)

    status, recorded, fresh = backend.once('post_actions', params, headers, body, record)
    if recorded['outcome'] == 'allow':
        if fresh:
            _finish(backend, recorded['id'], roots[0], principal)
        else:
            _await(store, recorded['id'])  # another process may still own the recorded invocation
    return status, _view(backend, store.get_action_invocation(recorded['id']))


def load_preview(backend, preview_id):
    """The saved preview body; its content hash is the preview id a later proposal refers to."""
    if not isinstance(preview_id, str) or not re.fullmatch('[0-9a-f]{64}', preview_id):
        raise APIError(400, 'INVALID_REQUEST')
    text = load_text(backend, content_ref(backend, preview_id, backend.local_principal))
    if hashlib.sha256(text.encode('utf-8')).hexdigest() != preview_id:
        raise APIError(409, 'CONFLICT')
    return json.loads(text)


def _finish(backend, invocation_id, root, principal):
    """Claim the queued invocation, build the preview outside the ledger, then attach its output."""
    store = backend.store
    store.start_local_action(invocation_id)
    try:
        _, text = preview(root, lambda text: _flagged(backend, text),
                          lambda text: save_text(backend, text, principal))
        ref = save_text(backend, text, principal)
    except Exception:
        with atomic(store):
            if store.get_action_invocation(invocation_id)['status'] == 'running':
                store.finish_local_action(invocation_id, 'failed')
        raise APIError(409, 'CONFLICT', '迁移预览未完成。') from None
    store.finish_local_action(invocation_id, 'succeeded', output_ref=ref)


def _flagged(backend, text):
    """Content the content filter would alter, raw or once embedded in the preview JSON."""
    filtered = backend.intake.files.filter
    embedded = json.dumps(text, ensure_ascii=False)
    return filtered(text) != text or filtered(embedded) != embedded


def _await(store, invocation_id):
    deadline = time.monotonic() + 35
    while store.get_action_invocation(invocation_id)['status'] in ('queued', 'running'):
        if time.monotonic() >= deadline:
            raise APIError(409, 'CONFLICT')
        time.sleep(.02)


def _view(backend, saved):
    from .m3_routes import _action_view
    return action_history(_action_view(backend, saved), backend.redaction_values())
