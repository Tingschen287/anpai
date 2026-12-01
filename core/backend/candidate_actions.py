"""The gated wrap action records the same candidate as memory POST."""
import copy
import json
import uuid

from core.api import APIError
from core.lines_knowledge.candidates import create

from .registry import SCHEMAS, caller, validate
from .sessions import save_text
from .tasks import identity


WRAP = ('core', None, 'wrap')
PARAMETERS = copy.deepcopy(SCHEMAS['MemoryInput'])
# The gate's plugin schema validator has a different schema root. Inline A2 Ref.
PARAMETERS['properties']['content_ref'] = copy.deepcopy(SCHEMAS['Ref'])


def startup(backend):
    backend.action_gate.catalog.setdefault(WRAP, {
        'effect': 'local', 'outcome': 'allow', 'parameters': copy.deepcopy(PARAMETERS)})


def wrap(backend, params, query, body, headers):
    if params or query or body['target'] != {'kind': 'core'} or body['action'] != 'wrap':
        raise APIError(400, 'INVALID_REQUEST')
    principal = caller(headers)
    who = identity(backend, headers, write=True)
    validate('MemoryInput', body['arguments'])
    gate, store = backend.action_gate, backend.store
    startup(backend)

    def commit():
        try:
            checked = gate.filter_request(body)
        except ValueError:
            raise APIError(400, 'INVALID_REQUEST') from None
        if checked != body:
            raise APIError(400, 'INVALID_REQUEST')
        verdict = gate.evaluate(checked)
        if (verdict['effect'], verdict['outcome']) != ('local', 'allow'):
            raise APIError(403, 'FORBIDDEN')
        action = store.create_action_invocation(uuid.uuid4().hex, principal, checked['target'],
            checked['action'], checked['arguments'], effect='local', outcome='allow',
            status='queued', shadow=False)
        recheck = gate.evaluate(checked)
        if (recheck['effect'], recheck['outcome']) != ('local', 'allow'):
            raise APIError(403, 'FORBIDDEN')
        store.start_local_action(action['id'])
        candidate = create(backend, checked['arguments'], who)
        output = save_text(backend, json.dumps(candidate, ensure_ascii=False, sort_keys=True,
                            separators=(',', ':')), principal)
        action = store.finish_local_action(action['id'], 'succeeded', output_ref=output)
        from .m3_routes import _action_view
        from .redact import action_history
        return 201, action_history(_action_view(backend, action), backend.redaction_values())

    with gate.local_action_lock:
        status, result, _ = backend.once('post_actions', params, headers, body, commit)
    return status, result
