"""M3 HTTP operations; persistence and policy live in their respective components."""
import copy
import asyncio
import hashlib
import json
import subprocess
import time
import uuid
from functools import partial

from core.api import APIError
from core.gate import gate_for
from core.plugin_host.schema import valid
from core.store import schedule_rules

from .decisions import create_decision
from .events import atomic, rows
from .m5_routes import action_handler, flush_event, record_event
from .redact import action_history as safe_action_history
from .registry import API, caller, if_match, page_args, validate
from .sessions import LEASE_SECONDS, content_ref, now
from .tasks import header, identity


_PLAN_INPUT = API['paths']['/v1/plugins/schedule/plans']['post']['requestBody']['content']['application/json']['schema']
_PLAN_UPDATE_INPUT = API['paths']['/v1/plugins/schedule/plans/{id}']['patch']['requestBody']['content']['application/json']['schema']


def _m3(backend):
    m3 = getattr(backend, 'm3', None)
    if m3 is None:
        raise APIError(501, 'NOT_IMPLEMENTED')
    return m3


def startup(backend):
    # The runtime's plugin callbacks already pass their authenticated receipt
    # to this intake instance. Compose M5 work at that transaction boundary.
    intake = backend.intake
    receive = intake.receive
    if not isinstance(receive, partial) or receive.func is not _receive_plugin_event:
        intake.receive = partial(_receive_plugin_event, backend, receive)


def _receive_plugin_event(backend, receive, *, principal, source_receipt=None, **params):
    plugin = isinstance(principal, str) and principal.startswith('plugin:')
    if source_receipt is None or not plugin:
        return receive(principal=principal, source_receipt=source_receipt, **params)

    def receipt(event, inserted):
        source_receipt(event, inserted)
        record_event(backend, event, inserted)

    event = receive(principal=principal, source_receipt=receipt, **params)
    flush_event(backend)
    return event


def events(backend, params, query, body, headers):
    caller(headers)
    after, limit = page_args(query)
    return 200, backend.store.list_events(after=after, limit=limit, bot_id=query.get('bot'))


def receive(backend, params, query, body, headers):
    principal = caller(headers)
    validate('EventInput', body)
    # HTTP window writes have no host-verified source binding. Only event.emit
    # from an enabled, granted source plugin may join an upstream conversation.
    if body['source'] == 'schedule' or any(k in body for k in ('group_id', 'thread_id')):
        raise APIError(403, 'FORBIDDEN')
    ref = content_ref(backend, body['raw_ref']['sha256'], principal)
    if ref != body['raw_ref']:
        raise APIError(400, 'INVALID_REQUEST')
    text = backend.intake.files.read(ref)
    fresh = []

    def transaction(operation):
        def commit():
            fresh.append(True)
            return operation()
        return backend.store.execute_idempotent(
            principal, 'POST', '/v1/events', headers.get('Idempotency-Key'), body, commit)

    m3 = _m3(backend)
    event = backend.intake.receive(source=body['source'], sender_id=body['sender_id'],
        dedupe_key=body['dedupe_key'], raw_text=text, principal=principal,
        trust='external', transaction=transaction, source_receipt=partial(record_event, backend))
    if fresh:
        m3.schedule(event['id'])
    flush_event(backend)
    return 201, event


def retry_event(backend, params, query, body, headers):
    # Window bearer only, including requests with an empty session header.
    if header(headers, 'X-Anpai-Session') is not None:
        raise APIError(403, 'FORBIDDEN')
    caller(headers)
    if body != {}:
        raise APIError(400, 'INVALID_REQUEST')
    m3 = _m3(backend)
    event_id = params['id']

    def claim():
        event = backend.store.get_event(event_id)
        state = event.get('processing', {})
        links = event.get('links', [])
        triage_failures = {'PROCESSING_FAILED', 'PROCESSING_INTERRUPTED',
                           'RECOVERY_REQUIRED', 'TRIAGE_NOT_CONFIGURED'}
        if (event['route'] is not None or event['triage'] is not None
                or state.get('stage') != 'received' or state.get('status') != 'failed'
                or state.get('reason') not in triage_failures or not links
                or any(set(link) != {'bot_id'} for link in links)
                or len({link['bot_id'] for link in links}) != 1):
            raise APIError(409, 'CONFLICT')
        return 200, backend.store.set_event_processing(event_id, {
            'stage': 'received', 'status': 'pending', 'reason': 'TRIAGE_RETRY_REQUESTED'})

    status, result, fresh = backend.once('post_events_id_retry', params, headers, body, claim)
    if fresh:
        m3.schedule(event_id)
    return status, result


def _connections(backend):
    m3 = getattr(backend, 'm3', None)
    return m3.host.connections if m3 is not None else {}


def _graph_panel_access(backend, plugin):
    connection = _connections(backend).get('graph')
    return (connection is not None and connection is getattr(backend.m3, 'graph_builtin', None)
            and not getattr(connection, 'load_error', False) and plugin['enabled']
            and 'panels.update' in plugin['permissions'] and 'panels.update' in plugin['grants'])


def _plugin(backend, plugin_id, *, runtime=True):
    connections = _connections(backend)
    if plugin_id not in connections:
        raise APIError(404, 'NOT_FOUND')
    manifest = connections[plugin_id].manifest
    access = backend.store.get_plugin_access(plugin_id)
    fields = ('id', 'name', 'version', 'activation', 'events', 'panels', 'actions',
              'permissions', 'subscriptions', 'capabilities_v1')
    result = {key: copy.deepcopy(manifest[key]) for key in fields if key in manifest}
    result.update({key: access[key] for key in ('manifest_hash', 'enabled', 'grants', 'revision')})
    # The sidebar reads each listed descriptor as one batch. An inaccessible
    # Graph panel must not make an unrelated plugin's panels fail to refresh.
    if plugin_id == 'graph' and not _graph_panel_access(backend, result):
        result['panels'] = []
    if runtime:
        status = backend.m3.host.status(plugin_id)
        state = status['state']
        state = state if state in ('running', 'crashed', 'timed_out', 'quarantined') else 'disconnected'
        result['runtime'] = {'state': state}
        if status.get('reason'):
            result['runtime']['reason'] = status['reason']
    return result


def plugins(backend, params, query, body, headers):
    caller(headers)
    after, limit = page_args(query)
    ids = sorted(_connections(backend))
    selected = ids[after:after + limit + 1]
    return 200, {'items': [_plugin(backend, pid) for pid in selected[:limit]],
                 'next_after': after + limit if len(selected) > limit else None}


def plugin(backend, params, query, body, headers):
    caller(headers)
    return 200, _plugin(backend, params['id'])


def panel(backend, params, query, body, headers):
    caller(headers)
    plugin = _plugin(backend, params['id'])
    if params['id'] == 'graph':
        if header(headers, 'X-Anpai-Session') is not None or not _graph_panel_access(backend, plugin):
            raise APIError(403, 'FORBIDDEN')
    if not any(item['id'] == params['panel'] for item in plugin['panels']):
        raise APIError(404, 'NOT_FOUND')
    value = backend.store.stream_panel(params['id'], params['panel'])
    if value is None:
        raise APIError(404, 'NOT_FOUND')
    return 200, value


def update_plugin(backend, params, query, body, headers):
    caller(headers)
    validate('PluginSettingsInput', body)
    revision, plugin_id = if_match(headers), params['id']
    _plugin(backend, plugin_id)
    m3 = _m3(backend)
    rerouted = []

    def update():
        backend.store.update_plugin_access(plugin_id, expected_revision=revision,
                                           enabled=body['enabled'], grants=body['grants'])
        rerouted.extend(m3.bindings.reconcile(plugin_id=plugin_id))
        # The process transition happens after the transaction; its state is omitted
        # here so an idempotent replay cannot report a stale process state.
        return 200, _plugin(backend, plugin_id, runtime=False)

    request = {'body': body, 'if_match': revision}
    status, result, fresh = backend.once('patch_v1_plugins_id', params, headers, request, update)
    if fresh:
        for event_id in rerouted:
            m3.schedule(event_id)
        m3.sync_plugin(plugin_id)
    return status, {**result, 'runtime': _plugin(backend, plugin_id)['runtime']}


def _schedule_window(headers):
    if header(headers, 'X-Anpai-Session') is not None:
        raise APIError(403, 'FORBIDDEN')
    caller(headers)


def create_schedule_plan(backend, params, query, body, headers):
    _schedule_window(headers)
    if not header(headers, 'Idempotency-Key'):
        raise APIError(400, 'INVALID_REQUEST')
    if not valid(_PLAN_INPUT, body, API):
        raise APIError(400, 'INVALID_REQUEST')
    m3 = _m3(backend)

    def create():
        try:
            schedule_rules.Plan.parse(body)
        except ValueError:
            raise APIError(400, 'INVALID_REQUEST') from None
        if any(secret in field for secret in backend.redaction_values() for field in body.values()):
            raise APIError(400, 'INVALID_REQUEST')
        return 201, m3.plans.create(body, schedule_rules.utc_stamp(m3.schedule_now()))

    return backend.once('post_schedule_plans', params, headers, body, create)[:2]


def schedule_plans(backend, params, query, body, headers):
    _schedule_window(headers)
    after, limit = page_args(query)
    return 200, _m3(backend).plans.page(after, limit)


def schedule_plan(backend, params, query, body, headers):
    _schedule_window(headers)
    plan_id = params['id']
    if not schedule_rules.PLAN_ID.fullmatch(plan_id):
        raise APIError(400, 'INVALID_REQUEST')
    return 200, _m3(backend).plans.get(plan_id)


def update_schedule_plan(backend, params, query, body, headers):
    """Replace a saved plan's definition; the id stays and the revision must match."""
    _schedule_window(headers)
    revision, plan_id = if_match(headers), params['id']
    if not header(headers, 'Idempotency-Key') or not schedule_rules.PLAN_ID.fullmatch(plan_id):
        raise APIError(400, 'INVALID_REQUEST')
    if not valid(_PLAN_UPDATE_INPUT, body):
        raise APIError(400, 'INVALID_REQUEST')
    m3 = _m3(backend)

    def update():
        # The same rules as registration, applied to the saved id.
        try:
            schedule_rules.Plan.parse({'id': plan_id, **body})
        except ValueError:
            raise APIError(400, 'INVALID_REQUEST') from None
        if any(secret in field for secret in backend.redaction_values() for field in body.values()):
            raise APIError(400, 'INVALID_REQUEST')
        return 200, m3.plans.update(plan_id, body, revision, schedule_rules.utc_stamp(m3.schedule_now()))

    return backend.once('patch_schedule_plan', params, headers, {'body': body, 'if_match': revision}, update)[:2]


def schedule_attempts(backend, params, query, body, headers):
    _schedule_window(headers)
    plan_id = params['id']
    if not schedule_rules.PLAN_ID.fullmatch(plan_id) or query.keys() - {'limit', 'after', 'nominal_utc'}:
        raise APIError(400, 'INVALID_REQUEST')
    nominal = query.get('nominal_utc')
    if 'nominal_utc' in query:
        try:
            schedule_rules.parse_utc(nominal)
        except ValueError:
            raise APIError(400, 'INVALID_REQUEST') from None
    after, limit = page_args(query)
    return 200, _m3(backend).plans.attempts_page(plan_id, nominal, after, limit)


def _rerun_receipt(backend, action_id, stage):
    """Read immutable internal evidence belonging to one Graph action."""
    found = rows(backend.store, "SELECT response FROM idempotency WHERE principal=? AND method='INTERNAL' "
                 "AND path=? AND key=?", '@anpai-graph-rerun', '/graph/rerun/' + stage, action_id)
    return json.loads(found[0]['response']) if found else None


def _record_rerun_receipt(backend, action_id, stage, evidence):
    backend.store.execute_idempotent('@anpai-graph-rerun', 'INTERNAL', '/graph/rerun/' + stage,
                                     action_id, evidence, lambda: (201, evidence),
                                     expires_at='9999-12-31T23:59:59Z')


def _action_view(backend, value, *, reconcile=True):
    target = {'kind': value['target_kind']}
    if value['plugin_id'] is not None:
        target['plugin_id'] = value['plugin_id']
    result = {key: value[key] for key in ('id', 'action', 'arguments', 'effect', 'outcome',
              'status', 'output_ref', 'decision_id', 'created_at')}
    result.update(target=target, shadow=bool(value['shadow']), executed=bool(value['executed']))
    if (target == {'kind': 'plugin', 'plugin_id': 'graph'} and value['action'] == 'rerun_node'
            and value['status'] in ('unknown', 'failed')):
        confirmed = _rerun_receipt(backend, value['id'], 'confirmed')
        not_sent = _rerun_receipt(backend, value['id'], 'not-sent')
        linked = _rerun_receipt(backend, value['id'], 'run')
        if reconcile and linked and not confirmed and not not_sent:
            from .graph_rerun_confirmation import confirm_completed
            if confirm_completed(backend, value):
                confirmed = _rerun_receipt(backend, value['id'], 'confirmed')
        if confirmed and not_sent:
            result['status'] = 'unknown'
        elif confirmed and confirmed == linked and confirmed.get('action_id') == value['id']:
            result['status'] = 'succeeded'
        elif not_sent and not_sent == linked and not_sent.get('action_id') == value['id']:
            result['status'] = 'failed'
        elif value['status'] == 'failed' and _rerun_receipt(backend, value['id'], 'recoverable'):
            result['status'] = 'unknown'
    if (target == {'kind': 'core'} and value['action'] == 'guarded_tool'
            and value['status'] == 'awaiting_decision' and value['decision_id']):
        decision = backend.store.get_decision(value['decision_id'])
        if decision['state'] == 'answered' and decision['answer'] != decision['action_approve_option']:
            # A human refusal is final; no tool recheck or effect was performed.
            result.update(status='denied', outcome='deny')
    linked = rows(backend.store, 'SELECT event_id FROM event_links WHERE action_id=? ORDER BY rowid LIMIT 1',
                  value['id'])
    if linked:
        result['event_id'] = linked[0]['event_id']
    return result


def _raw(text):
    """规则 B2、B3：原文照原样；超过 2000 个字留头尾各 1000 个字，中间单独一行。"""
    if len(text) <= 2000:
        return text
    return text[:1000] + f'\n…中间省略 {len(text) - 2000} 个字…\n' + text[-1000:]


def _action_title(backend, request):
    """The plugin action's manifest title; None when the target is not a plugin action."""
    target = request['target']
    if target.get('kind') != 'plugin':
        return None
    info = _plugin(backend, target['plugin_id'])
    return next((item.get('title') for item in info['actions'] if item['id'] == request['action']), None)


def _declared(backend, request):
    """The action descriptor's parameter declarations, in declaration order."""
    target = request['target']
    if target.get('kind') != 'plugin':
        return {}
    info = _plugin(backend, target['plugin_id'])
    item = next((entry for entry in info['actions'] if entry['id'] == request['action']), {})
    return (item.get('parameters') or {}).get('properties') or {}


def _param_name(gate, key, declared):
    """参数名：优先用插件写的 description 的第一行，没有就照写参数原名。"""
    description = declared.get('description') if isinstance(declared, dict) else None
    if isinstance(description, str) and description.strip():
        first = (gate._filter(description).splitlines() or [''])[0]
        return first if len(first) <= 20 else first[:19] + '…'
    return gate._filter(key)


def _param_value(value):
    """参数值：文字照原样，空文字写「（空）」，开关写「是」「否」，数字照写。"""
    if isinstance(value, str):
        return _raw(value) if value else '（空）'
    if isinstance(value, bool):
        return '是' if value else '否'
    return str(value)


def _plugin_context(backend, gate, request):
    """决定正文：插件动作第一行说要用哪个插件做什么，之后每个参数一行（顾问 §21.1）。

    发起方只有本机窗口（caller 拒绝会话头），查不到员工名，所以不写「{谁}」。
    核心动作没有插件名和动作标题，不写第一行，只列参数。
    """
    target = request['target']
    lines = []
    if target.get('kind') == 'plugin':
        name, title = _plugin(backend, target['plugin_id']).get('name'), _action_title(backend, request)
        if name and title:
            lines.append(f'要用{name}{title}')
    declared = _declared(backend, request)
    arguments = request['arguments']
    order = [key for key in declared if key in arguments] + sorted(set(arguments) - set(declared))
    lines += [f'{_param_name(gate, key, declared.get(key))}：{_param_value(arguments[key])}' for key in order]
    return '\n'.join(lines)


def _descriptor(backend, request, path):
    target = request['target']
    if path is not None and (target != {'kind': 'plugin', 'plugin_id': path[0]}
                             or request['action'] != path[1]):
        raise APIError(400, 'INVALID_REQUEST')
    if target['kind'] == 'core':
        return None
    pid = target['plugin_id']
    info = _plugin(backend, pid)
    if not info['enabled']:
        raise APIError(403, 'FORBIDDEN')
    descriptor = next((item for item in info['actions'] if item['id'] == request['action']), None)
    if descriptor is None:
        raise APIError(404, 'NOT_FOUND')
    return descriptor['effect']


def action(backend, params, query, body, headers):
    validate('ActionInput', body)
    path = (params['id'], params['action']) if 'id' in params else None
    if path is not None and (body['target'] != {'kind': 'plugin', 'plugin_id': path[0]}
                             or body['action'] != path[1]):
        raise APIError(400, 'INVALID_REQUEST')
    if body['target'] == {'kind': 'core'} and body['action'] in ('guarded_tool', 'read_shared_memory'):
        # The policy handler needs the authenticated session to decide its scope.
        # Backend.handle still applies the session capability allowlist.
        identity(backend, headers)
        return action_handler(body, path)(backend, params, query, body, headers)
    principal = caller(headers)
    handler = action_handler(body, path)
    if handler is not None:
        return handler(backend, params, query, body, headers)
    gate = getattr(backend, 'action_gate', None) or gate_for(backend.store)

    if body['target'] == {'kind': 'plugin', 'plugin_id': 'graph'} and body['action'] == 'rerun_node':
        if path != ('graph', 'rerun_node'):
            raise APIError(400, 'INVALID_REQUEST')
        return graph_rerun(backend, body, headers, gate)

    def record():
        try:
            effect = _descriptor(backend, body, path)
            request = gate.filter_request(body)
            with gate._lock:
                verdict = gate.evaluate(request, path=path, declared_effect=effect)
                decision_id = None
                if verdict['outcome'] == 'decision':
                    decision = create_decision(backend, _plugin_context(backend, gate, request),
                        ['批准', '拒绝'], '拒绝', action=request, action_approve_option='批准',
                        caller={'principal': principal})
                    decision_id = decision['id']
                saved = gate.record_action(backend.store, principal, request, decision_id=decision_id,
                                           path=path, declared_effect=effect)
                from .gate import remember_rule
                remember_rule(backend.store, gate, saved, request, path=path, declared_effect=effect)
        except ValueError:
            raise APIError(400, 'INVALID_REQUEST') from None
        return 201, _action_view(backend, saved)

    op = 'post_plugins_id_actions_action' if path is not None else 'post_actions'
    status, result, _ = backend.once(op, params, headers, body, record)
    return status, safe_action_history(result, backend.redaction_values())


def _require_rerun_access(backend, request, gate):
    path = ('graph', 'rerun_node')
    runtime = _m3(backend)
    effect = _descriptor(backend, request, path)
    access = runtime.authorize('graph')
    connection = runtime.graph_builtin
    verdict = gate.evaluate(request, path=path, declared_effect=effect)
    if (backend.local_principal != 'local' or connection is None
            or runtime.host.connections.get('graph') is not connection or connection.state != 'running'
            or not access.enabled or 'actions.invoke' not in access.grants
            or verdict['effect'] != 'local' or verdict['outcome'] != 'allow'):
        raise APIError(403, 'FORBIDDEN')


def _rerun_binding(backend, ref, principal):
    store = backend.store
    matches = rows(store, "SELECT id FROM tasks WHERE json_extract(graph_ref,'$.project')=? "
                   "AND json_extract(graph_ref,'$.node')=?", ref['project'], ref['node'])
    if len(matches) != 1:
        raise APIError(409, 'CONFLICT')
    task = store.get_task(matches[0]['id'])
    store.require_task_supervisor(task, principal)
    if task['state'] in ('done', 'dropped'):
        raise APIError(409, 'CONFLICT')
    return task


def graph_rerun(backend, body, headers, gate):
    """Record one stdio call, then recheck everything in the dispatch transaction."""
    from . import dispatching, graph_dispatch
    who = identity(backend, headers, write=True)
    if (backend.local_principal != 'local'
            or who != {'principal': 'local', 'bot_id': None, 'session_id': None, 'role': 'window'}):
        raise APIError(403, 'FORBIDDEN')
    if not isinstance(header(headers, 'Idempotency-Key'), str) or not header(headers, 'Idempotency-Key'):
        raise APIError(400, 'INVALID_REQUEST')
    args = body['arguments']
    path = ('graph', 'rerun_node')
    request = gate.filter_request(body)
    if request != body or not valid(gate.catalog.get(('plugin', *path), {}).get('parameters', {}), args):
        raise APIError(400, 'INVALID_REQUEST')
    if (not isinstance(args.get('project'), str) or not graph_dispatch.PROJECT.fullmatch(args['project'])
            or not isinstance(args.get('node'), str) or not graph_dispatch.NODE.fullmatch(args['node'])
            or args.get('expected_status') != 'rework' or type(args.get('expected_attempt')) is not int
            or not 1 <= args['expected_attempt'] <= 2**63 - 1):
        raise APIError(400, 'INVALID_REQUEST')
    ref = {'project': args['project'], 'node': args['node']}
    runtime, store = _m3(backend), backend.store

    def authorization():
        _require_rerun_access(backend, request, gate)
        return graph_dispatch._project_root(backend, ref)

    def binding():
        return _rerun_binding(backend, ref, who['principal'])

    def state(root, *, allow_recovery=False):
        node = graph_dispatch._controller(root, 'read-node', ref['node'])['node']
        attempts = node['attempts']
        if (node['id'] == ref['node'] and node['status'] == args['expected_status'] and attempts
                and attempts[-1]['attempt'] == args['expected_attempt']):
            return None
        if allow_recovery:
            from .graph_rerun_lookup import find_bound
            bound = find_bound(backend, ref, args['expected_attempt'], node)
            if bound is not None:
                return bound[0]
        raise APIError(409, 'CONFLICT')

    with gate.local_action_lock:
        action_id = pending = None
        claimed = committed = recovering = False
        phase = 'prepare'
        try:
            authorization()  # Replays still require current authorization.
            reused = []
            def prepare():
                root = authorization()
                binding()
                saved = state(root, allow_recovery=True)
                if saved is not None:
                    reused.append(True)
                    return 201, _action_view(backend, saved, reconcile=False)
                saved = gate.record_action(store, who['principal'], request, path=path, declared_effect='local')
                return 201, _action_view(backend, saved, reconcile=False)
            status, recorded, fresh = backend.once('post_plugins_id_actions_action',
                                                    {'id': 'graph', 'action': 'rerun_node'}, headers, body, prepare)
            action_id = recorded['id']
            if fresh and reused:
                recovering = True
                saved = store.get_action_invocation(action_id)
            if not fresh:
                # A different service process may still own this recorded invocation.
                deadline = time.monotonic() + 35
                while True:
                    saved = store.get_action_invocation(action_id)
                    view = _action_view(backend, saved)
                    if view['status'] == 'succeeded':
                        return status, safe_action_history(view, backend.redaction_values())
                    if (saved['status'] == 'unknown' or
                            saved['status'] == 'failed' and _rerun_receipt(backend, action_id, 'recoverable')):
                        recovering = True
                        break
                    if saved['status'] == 'failed' and _rerun_receipt(backend, action_id, 'not-started'):
                        raise APIError(409, 'GRAPH_RERUN_NOT_STARTED', '未开工，可以重新运行。')
                    if saved['status'] not in ('queued', 'running'):
                        raise APIError(409, 'CONFLICT')
                    if time.monotonic() >= deadline:
                        return status, safe_action_history(view, backend.redaction_values())
                    time.sleep(.02)
            if recovering:
                # Never repeat the plugin call. Without its durable receipt there
                # is no proof that dispatch was authorized before the interruption.
                if not _rerun_receipt(backend, action_id, 'invoked'):
                    return status, safe_action_history(_action_view(backend, saved), backend.redaction_values())
            else:
                store.start_local_action(action_id)
                claimed = True
                packet = {'invocation_id': action_id, 'action': 'rerun_node', 'arguments': args}
                gate.arm_local(packet)
                try:
                    future = asyncio.run_coroutine_threadsafe(runtime.host.request('graph', 'action.invoke', packet),
                                                              runtime.loop)
                    response = future.result(timeout=35)
                    digest = hashlib.sha256(json.dumps(packet, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                    if response != {'output_ref': {'path': 'action-receipts/' + action_id + '.json', 'sha256': digest}}:
                        raise ValueError('invalid Graph invocation receipt')
                    _record_rerun_receipt(backend, action_id, 'invoked', {'action_id': action_id})
                finally:
                    gate.disarm_local(packet)

            existing = None
            with dispatching.trial(backend, lambda: binding()['id'], 'code') as advice, atomic(store):
                root = authorization()
                task = binding()
                # Another process may have committed a Run while this caller
                # waited. Its launch may be unknown; never send it again.
                if _rerun_receipt(backend, action_id, 'run'):
                    existing = store.get_action_invocation(action_id)
                else:
                    if not recovering:
                        state(root)
                    phase = 'selection'
                    selected, choice, revision, brief = dispatching._choose_role(backend, task, who, {'role': 'code'}, advice=advice)
                    phase = 'dispatch'
                    pending = dispatching._commit(backend, who,
                        {'task_id': task['id'], 'task_revision': task['revision'], 'role': 'code'},
                        selected=selected, fresh_session=True, choice=choice, launch_brief=brief,
                        role_context=('code', revision), advice=advice, start_reason='anpai-graph-rerun:' + action_id,
                        expected_graph={'expected_status': args['expected_status'],
                                        'expected_attempt': args['expected_attempt']})
                    phase = 'checks'
                    pending['turn']._rerun_authorize = authorization
                    pending['turn']._rerun_send_outcome = 'pending'
                    run = pending['run']
                    evidence = {'action_id': action_id, 'run_id': run['id']}
                    pending['turn']._rerun_not_sent = lambda: _record_rerun_receipt(backend, action_id, 'not-sent', evidence)
                    _record_rerun_receipt(backend, action_id, 'run', evidence)
                    expected_args, expected_task = copy.deepcopy(args), task['id']

                    def confirm_late_input():
                        try:
                            action = store.get_action_invocation(action_id)
                            current_run = store.get_run(run['id'])
                            current_turn = store.get_turn(run['id'])
                            current_task = store.get_task(current_run['task_id'])
                            graph = backend.dispatch_ledger.graph_run(run['id'])
                            if (action['principal'] == 'local' and action['target_kind'] == 'plugin'
                                    and action['plugin_id'] == 'graph' and action['action'] == 'rerun_node'
                                    and action['arguments'] == expected_args
                                    and action['effect'] == 'local' and action['outcome'] == 'allow'
                                    and not action['shadow'] and action['executed']
                                    and (action['status'] in ('running', 'unknown') or
                                         action['status'] == 'failed' and
                                         _rerun_receipt(backend, action_id, 'recoverable') == {'action_id': action_id})
                                    and _rerun_receipt(backend, action_id, 'run') == evidence
                                    and _rerun_receipt(backend, action_id, 'not-sent') is None
                                    and _rerun_receipt(backend, action_id, 'confirmed') in (None, evidence)
                                    and current_run['id'] == run['id'] and current_run['task_id'] == expected_task
                                    and current_run['executor'] == run['executor']
                                    and current_run['session_id'] == run['session_id']
                                    and current_task['graph_ref'] == ref and current_turn['id'] == run['id']
                                    and current_turn['session_id'] == current_run['session_id']
                                    and current_turn['state'] in ('running', 'cancel_pending', 'unknown',
                                                                  'succeeded', 'failed', 'interrupted')
                                    and (current_run['status'] in ('queued', 'running') or
                                         current_run['status'] == 'unknown' and current_turn['state'] == 'unknown' or
                                         current_run['status'] == 'done' and current_turn['state'] == 'succeeded' or
                                         current_run['status'] == 'failed' and
                                         current_turn['state'] in ('failed', 'interrupted'))
                                    and isinstance(graph, dict) and graph == receipt
                                    and graph.get('run_id') == run['id'] and graph.get('project') == ref['project']
                                    and graph.get('node') == ref['node']
                                    and graph.get('attempt') == expected_args['expected_attempt'] + 1):
                                _record_rerun_receipt(backend, action_id, 'confirmed', evidence)
                            else:
                                raise ValueError('rerun input binding changed')

                        except Exception:
                            pending['turn']._rerun_send_outcome = 'pending'
                            raise

                    pending['turn']._rerun_confirm_candidate = confirm_late_input
                    # Keep the original input fence alive for all three controller reads.
                    resource = store.lease_status(run['session_id'])['resource_id']
                    store.renew_lease(resource, *pending['lease'],
                                      now(LEASE_SECONDS + graph_dispatch.CONTROLLER_TOTAL_BUDGET_SECONDS))
                    receipt = backend.dispatch_ledger.graph_run(run['id'])

                    def record_handoff():
                        if (backend.dispatch_ledger.graph_run(run['id']) != receipt
                                or _rerun_receipt(backend, action_id, 'run') != evidence):
                            raise ValueError('rerun handoff binding changed')
                        _record_rerun_receipt(backend, action_id, 'sending',
                                              {**evidence, 'attempt': receipt['attempt']})

                    pending['turn']._rerun_handoff = record_handoff
                    node = graph_dispatch._controller(root, 'read-node', ref['node'])['node']
                    next_nodes = graph_dispatch._controller(root, 'next')
                    events = graph_dispatch._controller(root, 'read-events', '--limit', '500')['events']
                    starts = [event for event in events if event['event_type'] == 'node_started'
                              and event['node_id'] == ref['node'] and event['attempt'] == receipt['attempt']]
                    if (run['task_id'] != task['id'] or receipt['project'] != ref['project']
                            or receipt['node'] != ref['node'] or receipt['attempt'] != args['expected_attempt'] + 1
                            or node['status'] != 'running' or node['attempts'][-1]['attempt'] != receipt['attempt']
                            or any(item['id'] == ref['node'] for item in next_nodes) or len(starts) != 1
                            or starts[0]['event_id'] != receipt['event_id']
                            or starts[0]['actor']['id'] != run['executor']):
                        raise graph_dispatch.ControllerError('RERUN_RECEIPT_MISMATCH')
                    # Refuse an expired fence and give the CLI its ordinary lease at handoff.
                    store.renew_lease(resource, *pending['lease'], now(LEASE_SECONDS))
            if existing is not None:
                return status, safe_action_history(_action_view(backend, existing), backend.redaction_values())
            committed = True
            dispatching._activate(backend, pending)
            # A synchronous handoff refusal (including an expired lease) is not success.
            # Once the handoff is accepted, later execution is reported by the Run.
            with pending['turn'].lock, atomic(store):
                turn_state = store.get_turn(run['id'])['state']
                sent = pending['turn']._rerun_send_outcome
                action_state = ('failed' if turn_state in ('failed', 'interrupted') or sent == 'not_sent' else
                                'unknown' if turn_state == 'unknown' or sent != 'sent' else 'succeeded')
                if action_state == 'unknown' and turn_state == 'running' and sent != 'not_sent':
                    # The writer takes this same Turn lock before its final write.
                    # Whichever side wins records the accepted input exactly once.
                    pending['turn']._rerun_confirm_sent = confirm_late_input
                if sent == 'not_sent':
                    _record_rerun_receipt(backend, action_id, 'not-sent',
                                          {'action_id': action_id, 'run_id': run['id']})
                if recovering:
                    if action_state == 'succeeded':
                        _record_rerun_receipt(backend, action_id, 'confirmed',
                                              {'action_id': action_id, 'run_id': run['id']})
                    saved = store.get_action_invocation(action_id)
                else:
                    saved = store.record_gate_check(action_id, 'allow', shadow=False, status=action_state)
            if action_state != 'succeeded':
                if recovering:
                    return status, safe_action_history(_action_view(backend, saved), backend.redaction_values())
                code = 'GRAPH_RERUN_UNCONFIRMED' if action_state == 'unknown' else 'CONFLICT'
                raise APIError(409, code, 'Graph 重跑未获确认。')
            return status, safe_action_history(_action_view(backend, saved), backend.redaction_values())
        except Exception as exc:
            if committed and pending:
                # An activation error may arrive while the native writer is still
                # queued. Keep the same late-confirmation path for that writer;
                # already-sent input keeps the original unknown-on-error behavior.
                turn = pending['turn']
                with turn.lock, atomic(store):
                    if (store.get_turn(run['id'])['state'] == 'running'
                            and turn._rerun_send_outcome in ('pending', 'attempting')):
                        turn._rerun_confirm_sent = confirm_late_input
            if not committed and pending:
                dispatching.live(backend).pop(pending['turn'].id, None)
                dispatching._discard_prepared(backend, pending['run']['session_id'])
            uncertain = (phase in ('dispatch', 'checks') and
                         isinstance(exc, (graph_dispatch.ControllerTimeout, TimeoutError,
                                          OSError, subprocess.SubprocessError, graph_dispatch.ControllerError,
                                          KeyError, IndexError, TypeError)))
            if phase == 'dispatch' and not uncertain:
                # A lost/invalid start reply may already have appended the tagged
                # event. Unknown controller state is never evidence of no start.
                uncertain = dispatching._tagged_start(backend, task, 'anpai-graph-rerun:' + action_id) is not False
            recoverable = (claimed and not committed and phase == 'checks' and pending and not uncertain
                           and getattr(exc, 'code', None) != 'FORBIDDEN')
            not_started = (claimed and not committed and phase == 'selection'
                           and isinstance(exc, APIError) and exc.status == 409)
            if claimed and store.get_action_invocation(action_id)['status'] == 'running':
                with atomic(store):
                    store.record_gate_check(action_id, 'allow', shadow=False,
                                            status='unknown' if committed or uncertain else 'failed')
                    if recoverable:
                        # Preserve the original failure with evidence that the
                        # rolled-back Run was never handed to a CLI.
                        _record_rerun_receipt(backend, action_id, 'recoverable', {'action_id': action_id})
                    if not_started:
                        _record_rerun_receipt(backend, action_id, 'not-started', {'action_id': action_id})
            if not_started:
                raise APIError(409, 'GRAPH_RERUN_NOT_STARTED', '未开工，可以重新运行。') from None
            if getattr(exc, 'code', None) == 'FORBIDDEN':
                raise
            if recoverable:
                raise APIError(409, 'GRAPH_RERUN_UNCONFIRMED', 'Graph 重跑待核对。') from None
            if (uncertain and not committed) or (recovering and not committed):
                saved = store.get_action_invocation(action_id)
                return status, safe_action_history(_action_view(backend, saved), backend.redaction_values())
            if committed and store.get_action_invocation(action_id)['status'] == 'unknown':
                raise APIError(409, 'GRAPH_RERUN_UNCONFIRMED', 'Graph 重跑待核对。') from None
            if isinstance(exc, APIError):
                raise
            raise APIError(409, 'CONFLICT', 'Graph 重跑未获确认。') from None


def action_read(backend, params, query, body, headers):
    caller(headers)
    result = _action_view(backend, backend.store.get_action_invocation(params['id']))
    return 200, safe_action_history(result, backend.redaction_values())


def action_history(backend, params, query, body, headers):
    caller(headers)
    after, limit = page_args(query)
    page = backend.store.list_action_invocations(after=after, limit=limit, event_id=query.get('event_id'))
    secrets = backend.redaction_values()
    page['items'] = [safe_action_history(_action_view(
                         backend, backend.store.get_action_invocation(item['id'])), secrets)
                     for item in page['items']]
    return 200, page


def core_actions(backend, params, query, body, headers):
    caller(headers)
    gate = getattr(backend, 'action_gate', None) or gate_for(backend.store)
    items = [{'id': action, 'title': action, 'parameters': copy.deepcopy(item['parameters']),
              'effect': item['effect']} for (kind, _, action), item in gate.catalog.items() if kind == 'core']
    return 200, {'items': items}


def limits(backend, params, query, body, headers):
    caller(headers)
    if backend.m3.work.unrecorded():
        raise APIError(409, 'CONFLICT', 'USAGE_UNRECORDED：存在未结清用量，自动事件已暂停')
    after, limit = page_args(query)
    items = backend.store.list_limits()
    if 'bot' in query:
        items = [item for item in items if item['scope'] == 'bot' and item['key'] == query['bot']]
    selected = items[after:after + limit + 1]
    return 200, {'items': selected[:limit],
                 'next_after': after + limit if len(selected) > limit else None}


def reset_limit(backend, params, query, body, headers):
    from .tasks import identity
    from .events import atomic
    who = None
    try:
        who = identity(backend, headers, write=True)
        if not (who.get('role') == 'window' and who.get('principal') == backend.local_principal
                and backend.local_principal and who.get('session_id') is None and who.get('bot_id') is None):
            raise APIError(403, 'FORBIDDEN')
    except APIError:
        backend.m3.audit_limit_denial(who)
        raise
    validate('LimitResetInput', body)
    def reset():
        with atomic(backend.store):
            if backend.m3.work.unrecorded() or rows(backend.store,
                    "SELECT id FROM session_turns WHERE state IN ('running','cancel_pending') LIMIT 1"):
                raise APIError(409, 'CONFLICT', 'USAGE_UNRECORDED：等待用量结清后解除')
            maximums = {metric: value for (scope, metric), value in backend.quota.limits.items()
                        if scope == body['scope']}
            result = backend.quota.reset_limits(body['scope'], body['key'], maximums, who['principal'])
            return 200, {'items': result['limits'], 'next_after': None}
    return backend.once('post_limits_reset', params, headers, body, reset)[:2]


OPERATIONS = {
    'get_events': events, 'post_events': receive, 'post_events_id_retry': retry_event,
    'get_plugins': plugins, 'get_v1_plugins_id': plugin, 'patch_v1_plugins_id': update_plugin,
    'post_schedule_plans': create_schedule_plan, 'get_schedule_plans': schedule_plans,
    'get_schedule_plan': schedule_plan, 'patch_schedule_plan': update_schedule_plan,
    'get_schedule_attempts': schedule_attempts,
    'get_plugins_id_panels_panel': panel,
    'post_actions': action, 'post_plugins_id_actions_action': action,
    'get_action_invocation': action_read, 'get_action_invocations': action_history,
    'get_core_actions': core_actions, 'get_limits': limits, 'post_limits_reset': reset_limit,
}
