"""Gated shared-memory context for the authenticated session."""
import copy
import json
import uuid

from core.api import APIError
from core.backend.briefs import supervisor_input
from core.backend.events import atomic
from core.backend.m3_routes import _action_view
from core.backend.memory_read_routes import MAX_CONTENT_CHARS
from core.backend.redact import action_history
from core.backend.sessions import save_text
from core.backend.tasks import identity, once, read_identity
from core.memory.read import MAX_ENTRY, visible
from core.plugin_host.schema import valid

KEY = ('core', None, 'read_shared_memory')
PARAMETERS = {'type': 'object', 'properties': {'memory_id': {'type': 'string', 'minLength': 1}},
              'required': ['memory_id'], 'additionalProperties': False}


def startup(backend):
    backend.action_gate.catalog.setdefault(KEY, {
        'effect': 'local', 'outcome': 'allow', 'parameters': copy.deepcopy(PARAMETERS)})


def read_shared_memory(backend, params, query, body, headers):
    if params or query or body['target'] != {'kind': 'core'} or body['action'] != KEY[2]:
        raise APIError(400, 'INVALID_REQUEST')
    gate, store = backend.action_gate, backend.store
    try:
        request = gate.filter_request(body)
        if request != body or not valid(PARAMETERS, request['arguments']):
            raise ValueError('invalid memory read')
    except (KeyError, TypeError, ValueError):
        raise APIError(400, 'INVALID_REQUEST') from None

    with gate.local_action_lock, atomic(store), gate._lock:
        original = identity(backend, headers)
        who = read_identity(backend, headers)
        if who['session_id'] is None or original['role'] == 'owner' and who['role'] != 'owner':
            raise APIError(403, 'FORBIDDEN')
        session = store.get_session(who['session_id'])
        trusted = who['role'] == 'owner' and session['origin'] != 'event'
        verdict = gate.evaluate(request)
        permitted = trusted and (verdict['effect'], verdict['outcome']) == ('local', 'allow')

        def commit():
            if not permitted:
                saved = store.create_action_invocation(uuid.uuid4().hex, who['principal'], request['target'],
                    request['action'], request['arguments'], effect='local', outcome='deny',
                    status='denied', shadow=True)
            else:
                row = next((item for item in visible(backend) if item['id'] == request['arguments']['memory_id']), None)
                if row is None:
                    raise APIError(404, 'NOT_FOUND')
                saved = store.create_action_invocation(uuid.uuid4().hex, who['principal'], request['target'],
                    request['action'], request['arguments'], effect='local', outcome='allow',
                    status='queued', shadow=False)
                checked = gate.evaluate(request)
                if (checked['effect'], checked['outcome']) != ('local', 'allow'):
                    raise APIError(403, 'FORBIDDEN')
                store.start_local_action(saved['id'])
                context = supervisor_input(backend, session, '', memory_id=row['id'])
                output = json.dumps({'context': context, 'content_ref': {'sha256': row['sha256']}},
                                    ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                if len(output) > MAX_CONTENT_CHARS or len(output.encode('utf-8')) > MAX_ENTRY:
                    raise APIError(409, 'CONFLICT')
                ref = save_text(backend, output, who['principal'])
                store.grant_content(ref['sha256'], backend.local_principal)
                saved = store.finish_local_action(saved['id'], 'succeeded', output_ref=ref)
            return 201, action_history(_action_view(backend, saved), backend.redaction_values())

        status, result = once(backend, who, 'POST', '/v1/actions', headers, request, commit)
        if not permitted and result['outcome'] == 'allow':
            raise APIError(403, 'FORBIDDEN')
        return status, result
