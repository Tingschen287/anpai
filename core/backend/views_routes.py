"""Window-only ledger views and the gated local rebuild action."""
import json
from pathlib import Path
import uuid

from core.api import APIError
from core.gate import GRAPH_RERUN

from core.views import VIEWS, read_view, rebuild, render_legacy, render_view
from .redact import action_history
from .registry import caller
from .sessions import save_text

_KEY = ('core', None, 'rebuild_views')
_PARAMETERS = {'type': 'object', 'properties': {'project': {'type': 'string', 'minLength': 1}},
               'required': ['project'], 'additionalProperties': False}


def _selection(query):
    if set(query) - {'project', 'bot'} or any(not isinstance(query.get(k), str) or not query[k]
                                             for k in query):
        raise APIError(400, 'INVALID_REQUEST')
    return {'project': query.get('project'), 'bot': query.get('bot')}


def get_views_board(backend, params, query, body, headers):
    caller(headers)
    return 200, {'markdown': render_view('board', read_view(backend.store, 'board', **_selection(query)))}


def get_views_stop(backend, params, query, body, headers):
    caller(headers)
    return 200, {'markdown': render_view('stop', read_view(backend.store, 'stop', **_selection(query)))}


def get_views_handoff(backend, params, query, body, headers):
    caller(headers)
    return 200, {'markdown': render_view('handoff', read_view(backend.store, 'handoff', **_selection(query)))}


def get_views_inbox(backend, params, query, body, headers):
    caller(headers)
    return 200, {'markdown': render_view('inbox', read_view(backend.store, 'inbox', **_selection(query)))}


def get_views_handoff_export(backend, params, query, body, headers):
    caller(headers)
    return 200, {'markdown': render_legacy(backend.store, **_selection(query))}


def configure(backend, exports):
    backend.views_exports = Path(exports)
    return {'enabled': True}


def startup(backend):
    gate = backend.action_gate
    if GRAPH_RERUN in gate.catalog and ('core', None, 'notify') in gate.catalog:
        gate.catalog.setdefault(_KEY, {'effect': 'local', 'outcome': 'allow', 'parameters': _PARAMETERS})


def rebuild_views(backend, params, query, body, headers):
    principal = caller(headers)
    args = body['arguments']
    if params or query or body['target'] != {'kind': 'core'} or body['action'] != 'rebuild_views':
        raise APIError(400, 'INVALID_REQUEST')
    root = getattr(backend, 'views_exports', None)
    if root is None:
        raise APIError(409, 'CONFLICT')
    gate, store = backend.action_gate, backend.store

    def prepare():
        verdict = gate.evaluate(body)
        if (verdict['effect'], verdict['outcome']) != ('local', 'allow'):
            raise APIError(403, 'FORBIDDEN')
        result = {'project': args['project'], 'views': list(VIEWS)}
        output = save_text(backend, json.dumps(result, ensure_ascii=False, sort_keys=True,
                                               separators=(',', ':')), principal)
        saved = store.create_action_invocation(uuid.uuid4().hex, principal, body['target'],
            body['action'], args, effect='local', outcome='allow', status='queued',
            shadow=False, output_ref=output)
        from .m3_routes import _action_view
        return 201, _action_view(backend, saved)

    with gate.local_action_lock:
        status, recorded, fresh = backend.once('post_actions', params, headers, body, prepare)
        saved = store.get_action_invocation(recorded['id'])
        if not fresh:
            if saved['status'] != 'succeeded':
                raise APIError(409, 'CONFLICT')
        else:
            store.start_local_action(saved['id'])
            try:
                rebuild(store, root, project=args['project'])
            except Exception:
                store.record_gate_check(saved['id'], 'allow', shadow=False, status='failed')
                raise APIError(409, 'CONFLICT') from None
            saved = store.record_gate_check(saved['id'], 'allow', shadow=False, status='succeeded')
    from .m3_routes import _action_view
    return status, action_history(_action_view(backend, saved), backend.redaction_values())
