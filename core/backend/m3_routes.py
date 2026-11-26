"""M3 HTTP operations; persistence and policy live in their respective components."""
import copy

from core.api import APIError
from core.gate import gate_for
from core.plugin_host.schema import valid
from core.store import schedule_rules

from .decisions import create_decision
from .events import rows
from .redact import action_history as safe_action_history
from .registry import API, caller, if_match, page_args, validate
from .sessions import content_ref
from .tasks import header


_PLAN_INPUT = API['paths']['/v1/plugins/schedule/plans']['post']['requestBody']['content']['application/json']['schema']


def _m3(backend):
    m3 = getattr(backend, 'm3', None)
    if m3 is None:
        raise APIError(501, 'NOT_IMPLEMENTED')
    return m3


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
        trust='external', transaction=transaction)
    if fresh:
        m3.schedule(event['id'])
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


def _action_view(backend, value):
    target = {'kind': value['target_kind']}
    if value['plugin_id'] is not None:
        target['plugin_id'] = value['plugin_id']
    result = {key: value[key] for key in ('id', 'action', 'arguments', 'effect', 'outcome',
              'status', 'output_ref', 'decision_id', 'created_at')}
    result.update(target=target, shadow=bool(value['shadow']), executed=bool(value['executed']))
    linked = rows(backend.store, 'SELECT event_id FROM event_links WHERE action_id=? ORDER BY rowid LIMIT 1',
                  value['id'])
    if linked:
        result['event_id'] = linked[0]['event_id']
    return result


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
    principal = caller(headers)
    validate('ActionInput', body)
    path = (params['id'], params['action']) if 'id' in params else None
    gate = getattr(backend, 'action_gate', None) or gate_for(backend.store)

    def record():
        try:
            effect = _descriptor(backend, body, path)
            request = gate.filter_request(body)
            verdict = gate.evaluate(request, path=path, declared_effect=effect)
            decision_id = None
            if verdict['outcome'] == 'decision':
                decision = create_decision(backend, '确认动作 ' + request['action'],
                    ['批准', '拒绝'], '拒绝', action=request, action_approve_option='批准',
                    caller={'principal': principal})
                decision_id = decision['id']
            saved = gate.record_action(backend.store, principal, request, decision_id=decision_id,
                                       path=path, declared_effect=effect)
        except ValueError:
            raise APIError(400, 'INVALID_REQUEST') from None
        return 201, _action_view(backend, saved)

    op = 'post_plugins_id_actions_action' if path is not None else 'post_actions'
    status, result, _ = backend.once(op, params, headers, body, record)
    return status, safe_action_history(result, backend.redaction_values())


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
    'get_schedule_plan': schedule_plan, 'get_schedule_attempts': schedule_attempts,
    'get_plugins_id_panels_panel': panel,
    'post_actions': action, 'post_plugins_id_actions_action': action,
    'get_action_invocation': action_read, 'get_action_invocations': action_history,
    'get_core_actions': core_actions, 'get_limits': limits, 'post_limits_reset': reset_limit,
}
