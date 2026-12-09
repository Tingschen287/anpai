"""Trusted action entry points and background writer for shared-memory batches."""
import copy
import hashlib
import json
import logging
import threading
import uuid

from core.api import APIError
from core.backend.events import atomic
from core.backend.registry import caller
from core.backend.sessions import load_text, save_text
from core.memory.batch import BatchError, Interrupted, area, inspect, undo, verify, write_all
from core.memory.workspace import batch_root, capture, require, root as workspace
from core.plugin_host.schema import valid
from core.store import StoreError
from core.store.memory_batch import ROLLBACKABLE, MemoryBatches

MEMORY_PROPOSE = ('core', None, 'memory_propose')
MEMORY_ROLLBACK = ('core', None, 'memory_rollback')
PROPOSE_PARAMETERS = {'type': 'object', 'properties': {
    'preview_id': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'},
    'items': {'type': 'array', 'items': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'},
              'minItems': 1, 'uniqueItems': True}},
    'required': ['preview_id', 'items'], 'additionalProperties': False}
ROLLBACK_PARAMETERS = {'type': 'object', 'properties': {'batch_id': {'type': 'string', 'pattern': '^[0-9a-f]{32}$'}},
                       'required': ['batch_id'], 'additionalProperties': False}
REGISTRATIONS = {
    MEMORY_PROPOSE: {'effect': 'local', 'outcome': 'decision', 'parameters': copy.deepcopy(PROPOSE_PARAMETERS)},
    MEMORY_ROLLBACK: {'effect': 'local', 'outcome': 'allow', 'parameters': copy.deepcopy(ROLLBACK_PARAMETERS)},
}


def _raw(text):
    """规则 B2、B3：原文照原样；超过 2000 个字留头尾各 1000 个字，中间单独一行。"""
    if len(text) <= 2000:
        return text
    return text[:1000] + f'\n…中间省略 {len(text) - 2000} 个字…\n' + text[-1000:]


def _propose_context(targets):
    """决定正文：第一行说要写什么，之后每个路径单独一行（顾问 §21.1）。

    发起方只有本机窗口（caller 拒绝会话头），查不到员工名，所以不写「{谁}」。
    """
    lines = [f'要把 {len(targets)} 条内容写进共享记忆']
    lines += [_raw(row['path']) for row in targets[:3]]
    if len(targets) > 3:
        lines.append(f'还有 {len(targets) - 3} 个')
    return '\n'.join(lines)


def start_batches(backend):
    """Register the batch actions and start recovery before the HTTP listener accepts requests."""
    for key, registration in REGISTRATIONS.items():
        backend.action_gate.catalog.setdefault(key, copy.deepcopy(registration))
    if getattr(backend, 'memory_writer', None) is None:
        backend.memory_writer = _Writer(backend)


def memory_propose(backend, params, query, body, headers):
    """POST /v1/actions {target: core, action: memory_propose, arguments: {preview_id, items}}.

    Every id must be a shareable item of the preview and no target may hold other bytes. The
    gate records the invocation bound to a Decision; `record_answer` stages the batch when a
    human approves, and the writer applies it after that commit.
    """
    from core.backend.memory_actions import _view

    principal = caller(headers)
    gate, store = backend.action_gate, backend.store

    def record():
        try:
            request = gate.filter_request(body)
            item = gate.catalog.get(MEMORY_PROPOSE)
            if item is None or item['effect'] != 'local' or not valid(PROPOSE_PARAMETERS, request['arguments']):
                raise ValueError('invalid propose request')
            verdict = gate.evaluate(request)
            if verdict['outcome'] == 'allow':
                raise APIError(403, 'FORBIDDEN')  # a shared write binds to a Decision
            origin = capture(workspace(backend))
            targets = _targets(backend, _selection(backend, request['arguments'], origin=origin), require(origin))
            decision_id = None
            if verdict['outcome'] == 'decision':
                from core.backend.decisions import create_decision
                decision_id = create_decision(backend, _propose_context(targets), ['批准', '拒绝'], '拒绝',
                                              action=request, action_approve_option='批准',
                                              caller={'principal': principal})['id']
                MemoryBatches(store).bind_origin('decision', decision_id, origin)
            saved = gate.record_action(store, principal, request, decision_id=decision_id)
        except ValueError:
            raise APIError(400, 'INVALID_REQUEST') from None
        except BatchError as error:
            raise StoreError(error.code, error.detail) from None
        return 201, _view(backend, saved)

    status, recorded, fresh = backend.once('post_actions', params, headers, body, record)
    return status, _view(backend, store.get_action_invocation(recorded['id']))


def memory_rollback(backend, params, query, body, headers):
    """POST /v1/actions {target: core, action: memory_rollback, arguments: {batch_id}}.

    Undoes a batch that finished, failed or came back `unknown` from recovery: the files it
    alone created go, its index rows return to what they were, and the receipt carries the
    per-item report. A pending or writing batch conflicts. The catalog outcome is `allow`; a
    policy of `decision` cannot carry this local action and is refused.
    """
    from core.backend.memory_actions import _await, _view

    principal = caller(headers)
    gate, store = backend.action_gate, backend.store

    def record():
        try:
            request = gate.filter_request(body)
            item = gate.catalog.get(MEMORY_ROLLBACK)
            if item is None or item['effect'] != 'local' or not valid(ROLLBACK_PARAMETERS, request['arguments']):
                raise ValueError('invalid rollback request')
            verdict = gate.evaluate(request)
            if verdict['outcome'] == 'decision':
                raise APIError(403, 'FORBIDDEN')
            if verdict['outcome'] == 'allow':
                batch = MemoryBatches(store).get(request['arguments']['batch_id'])
                if batch['state'] not in ROLLBACKABLE:
                    raise StoreError('CONFLICT', 'only a finished, failed or unknown batch rolls back')
                saved = store.create_action_invocation(uuid.uuid4().hex, principal, request['target'],
                    request['action'], request['arguments'], effect='local', outcome='allow',
                    status='queued', shadow=False)
            else:
                saved = gate.record_action(store, principal, request)
        except ValueError:
            raise APIError(400, 'INVALID_REQUEST') from None
        return 201, _view(backend, saved)

    status, recorded, fresh = backend.once('post_actions', params, headers, body, record)
    if recorded['outcome'] == 'allow':
        if fresh:
            _rollback(backend, recorded['id'], recorded['arguments']['batch_id'], principal)
        else:
            _await(store, recorded['id'])
            if store.get_action_invocation(recorded['id'])['status'] == 'failed':
                raise APIError(409, 'CONFLICT', '批次回滚未完成。')
    return status, _view(backend, store.get_action_invocation(recorded['id']))


def record_answer(ctx, updated, kind, checked):
    """Inside the answer's proof transaction: an approval stages the batch with its target snapshot
    and a rejection stages nothing. Files are written by the batch writer only after this commits."""
    if kind != 'approval':
        return
    if checked is None or checked['outcome'] != 'allow':  # decisions.py checks this first; the rule may change
        raise StoreError('FORBIDDEN')
    arguments = updated['action']['arguments']
    try:
        origin = MemoryBatches(ctx.store).origin('decision', updated['id'])
        target_root = require(origin)
        items = _targets(ctx, _selection(ctx, arguments, origin=origin), target_root)
    except BatchError as error:
        raise StoreError(error.code, error.detail) from None
    MemoryBatches(ctx.store).stage(uuid.uuid4().hex, decision_id=updated['id'], preview_id=arguments['preview_id'],
                                   principal=updated['answered_by'], items=items, origin=origin)
    ctx.memory_writer.wake()


def _selection(backend, arguments, *, origin=None):
    """The preview's shareable items for the requested ids, in request order; any other id is refused."""
    from core.backend.memory_actions import load_preview

    preview_id = arguments['preview_id']
    try:
        document = load_preview(backend, preview_id)
    except ValueError:
        raise APIError(404, 'NOT_FOUND') from None
    if not isinstance(document, dict) or document.keys() != {'items', 'excluded'}:
        raise APIError(404, 'NOT_FOUND')
    output = json.dumps({**document, 'id': preview_id}, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    output_sha256 = hashlib.sha256(output.encode('utf-8')).hexdigest()
    journal = MemoryBatches(backend.store)
    if not journal.has_preview_output(output_sha256):
        raise APIError(404, 'NOT_FOUND')
    if origin is not None and not journal.preview_in_origin(output_sha256, origin):
        raise APIError(409, 'CONFLICT', '请在当前工作空间重新预览。')
    shareable = {item['id']: item for item in document['items']}
    if any(item_id not in shareable for item_id in arguments['items']):
        raise APIError(400, 'INVALID_REQUEST')
    return [shareable[item_id] for item_id in arguments['items']]


def _targets(backend, selected, target_root=None):
    """The write list with each target's state now; a same-name entry holding other bytes conflicts."""
    folder = area(target_root if target_root is not None else workspace(backend))
    rows = []
    for seq, item in enumerate(selected, 1):
        current = inspect(folder, item['path'])
        if current['existed'] and current['sha256'] != item['content_ref']['sha256']:
            raise StoreError('CONFLICT', f'{item["path"]}: same-name shared entry holds other bytes')
        rows.append({'seq': seq, 'item_id': item['id'], 'path': item['path'], 'sha256': item['content_ref']['sha256'],
                     'kind': item['kind'], 'source': item['source'], 'existed': current['existed'],
                     'prior_sha256': current['sha256'], 'prior_mode': current['mode']})
    return rows


def _rollback(backend, invocation_id, batch_id, principal):
    """Claim the queued invocation, undo the batch's files and index rows, then attach the report."""
    store, journal = backend.store, MemoryBatches(backend.store)
    store.start_local_action(invocation_id)
    try:
        with backend.action_gate.local_action_lock:
            batch = journal.get(batch_id)
            if batch['state'] not in ROLLBACKABLE:
                raise StoreError('CONFLICT', 'batch state changed before rollback')
            target_root = batch_root(backend, batch)
            from core.store.candidate_approval import CandidateApprovals
            CandidateApprovals(store).prepare_rollback(batch_id)
            folder = area(target_root, path=batch['items'][0]['path'])

            def index_owner(row):
                if row['batch_id'] is None:
                    return require(journal.origin('index', row['path']))
                return batch_root(backend, journal.get(row['batch_id']))

            result = {'batch_id': batch_id, 'was': batch['state'], 'before': verify(folder, batch['items']),
                      **undo(folder, batch_id, batch['items'], journal, index_owner=index_owner),
                      'state': 'rolled_back'}
            journal.rollback(batch_id, result['items'])
    except (BatchError, StoreError, OSError, ValueError):
        with atomic(store):
            if store.get_action_invocation(invocation_id)['status'] == 'running':
                store.finish_local_action(invocation_id, 'failed')
        raise APIError(409, 'CONFLICT', '批次回滚未完成。') from None
    ref = save_text(backend, json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(',', ':')), principal)
    store.finish_local_action(invocation_id, 'succeeded', output_ref=ref)


class _Writer:
    """Applies approved batches once their staging committed: one batch at a time, files outside the store lock."""

    def __init__(self, backend):
        self.backend, self.journal = backend, MemoryBatches(backend.store)
        self.ready, self.lock, self.active = threading.Event(), threading.Lock(), set()
        from core.lines_knowledge.candidate_approval import recover_interrupted
        with backend.action_gate.local_action_lock:
            recover_interrupted(backend)
            self.journal.recover()
        # Settle already-approved batches before generic action recovery runs: their
        # durable journal, rather than the generic unknown fence, owns the outcome.
        self.drain()
        backend.spawn(self.run, name='memory-batches', wake=self.ready.set)

    def wake(self):
        self.ready.set()

    def idle(self):
        """False while a batch is being written or one waits for the writer; a batch a crash left
        `writing` waits for a person and is not work in progress. One lock hold covers both reads:
        a batch is either still `approved` or already in `active` before it leaves `approved`."""
        with self.lock:
            if self.active:
                return False
            return self.journal.pending() is None

    def run(self):
        backend = self.backend
        self.drain()
        while not backend.closing.is_set():
            self.ready.wait()
            self.ready.clear()
            if backend.closing.is_set():
                return
            self.drain()

    def drain(self):
        try:
            for batch in self.journal.list(state='approved'):
                if self.write(batch['id']):
                    return  # an interrupted batch stands for a crash: recovery comes before any other batch
        except Exception:  # noqa: BLE001 - the writer outlives a bad round; the batch keeps its state for recovery
            logging.getLogger(__name__).exception('memory batch writer round failed')

    def write(self, batch_id):
        """True when the fault checkpoint interrupted the batch; the batch then stays `writing`."""
        backend = self.backend
        with self.lock:
            self.active.add(batch_id)
        files_written = False
        candidate_batch = False
        try:
            with backend.action_gate.local_action_lock:
                self.journal.start(batch_id)
                # Capture the durable binding before writing, while SQLite is healthy.
                from core.store.candidate_approval import CandidateApprovals
                decision_id = self.journal.get(batch_id)['decision_id']
                candidate_batch = any(row['batch_id'] == batch_id for row in
                                      CandidateApprovals(backend.store).list(decision_id=decision_id))
                batch = self.journal.get(batch_id)
                items = batch['items']
                folder = area(batch_root(backend, batch), create=True, path=items[0]['path'])
                write_all(folder, batch_id, items, self.journal, self._content, self._checkpoint)
                files_written = True
                # No observer can see a done candidate batch before its candidate and
                # original action are recorded in the same store transaction.
                with atomic(backend.store):
                    self.journal.finish(batch_id, 'done')
                    CandidateApprovals(backend.store).complete(batch_id)
        except Interrupted:
            return True
        except Exception as error:  # noqa: BLE001 - preserve a recoverable candidate accounting interruption
            if files_written and candidate_batch:
                # Candidate recovery verifies ownership and hashes before accounting.
                logging.getLogger(__name__).warning('memory batch accounting deferred until recovery')
            else:
                # Ordinary batches retain their immediately rollbackable failure state.
                self._fail(batch_id, error)
        finally:
            try:
                # Completion belongs to the writer itself, including its first startup
                # drain; attaching a wrapper after the thread starts races recovery.
                from core.store.candidate_approval import CandidateApprovals
                CandidateApprovals(backend.store).complete(batch_id)
            finally:
                with self.lock:
                    self.active.discard(batch_id)
        return False

    def _fail(self, batch_id, error):
        try:
            self.journal.finish(batch_id, 'failed', detail={'error': str(error) or type(error).__name__})
        except StoreError:
            pass  # the batch is no longer writing; recovery or rollback owns it

    def _content(self, item):
        item_id = item['item_id']
        try:
            return load_text(self.backend, {'path': f'content/{item_id[:2]}/{item_id}.txt', 'sha256': item_id}).encode('utf-8')
        except APIError:
            raise BatchError(f'{item["path"]}: approved content is unavailable') from None

    def _checkpoint(self, name):
        hook = getattr(self.backend, 'memory_checkpoint', None)
        if hook is not None:
            hook(name)
