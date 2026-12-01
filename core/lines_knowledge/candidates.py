"""Create review candidates from authenticated, persisted task provenance."""
import uuid

from core.api import APIError
from core.backend.events import rows
from core.backend.registry import validate
from core.backend.sessions import content_ref, load_text
from core.backend.tasks import active, authorized, require_owner_trust


_ORDER = {'external': 0, 'colleague': 1, 'owner': 2}


def _task_trust(store, task):
    """Use the least trusted recorded source; unknown creators fail closed."""
    creator = task['created_by']
    if creator == 'local':
        trust = 'owner'
    elif creator.startswith('event:'):
        trust = store.get_event(creator[len('event:'):])['trust']
    elif creator.startswith('session:'):
        session = store.get_session(creator[len('session:'):])
        bot = store.get_bot(session['bot_id'])
        definition = store._session_bot_definition(session, bot) or {}
        trust = 'external' if session['origin'] == 'event' else definition.get('trust', 'external')
        current = bot['definition'].get('trust', 'external')
        if trust not in _ORDER or current not in _ORDER:
            raise APIError(409, 'CONFLICT')
        trust = min((trust, current), key=_ORDER.get)
    else:
        # A creator that cannot be tied to a service identity is not owner evidence.
        trust = 'external'
    if trust not in _ORDER:
        raise APIError(409, 'CONFLICT')
    if task['line_id'] is not None:
        line_trust = store.m5.get_line(task['line_id'])['trust']
        trust = min((trust, line_trust), key=_ORDER.get)
    return trust


def create(backend, body, who):
    """Call within the surrounding ledger transaction from either production entry."""
    validate('MemoryInput', body)
    store = backend.store
    active(backend, who)
    require_owner_trust(store, who)
    task = store.get_task(body['task_id'])
    authorized(store, task, who)
    if 'line_id' in body and body['line_id'] != task['line_id']:
        raise APIError(409, 'CONFLICT', '任务与常驻线不匹配。')
    ref = content_ref(backend, body['content_ref']['sha256'], who['principal'])
    if ref != body['content_ref']:
        raise APIError(400, 'INVALID_REQUEST')
    load_text(backend, ref)  # A ledger reference alone is not proof that the bytes still match.
    # A handoff or event may be less trusted than the task that references it.
    # The same bytes can have more than one source; never silently promote them.
    recorded = rows(store, "SELECT trust FROM messages WHERE json_extract(body_ref,'$.sha256')=?",
                    ref['sha256'])
    recorded += rows(store, "SELECT trust FROM events WHERE json_extract(raw_ref,'$.sha256')=?",
                     ref['sha256'])
    trust = _task_trust(store, task)
    for source in recorded:
        if source['trust'] not in _ORDER:
            raise APIError(409, 'CONFLICT')
        trust = min((trust, source['trust']), key=_ORDER.get)
    return store.m5.create_candidate({
        'id': uuid.uuid4().hex, **body, 'line_id': task['line_id'],
        'origin_trust': trust,
    })
