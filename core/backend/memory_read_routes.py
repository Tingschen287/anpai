"""A2 shared-memory list; the ledger index is the only source of visible entries."""
from core.api import APIError
from core.memory.read import read, visible

from .events import atomic
from .tasks import read_identity


def get_memory(backend, params, query, body, headers):
    if params or body is not None or set(query) - {'after', 'limit', 'bot'}:
        raise APIError(400, 'INVALID_REQUEST')
    try:
        after, limit = int(query.get('after', 0)), int(query.get('limit', 50))
    except (TypeError, ValueError):
        raise APIError(400, 'INVALID_REQUEST') from None
    if after < 0 or not 1 <= limit <= 100 or ('bot' in query and not query['bot']):
        raise APIError(400, 'INVALID_REQUEST')
    with atomic(backend.store):
        who = read_identity(backend, headers)
        if who['role'] == 'external':
            raise APIError(403, 'FORBIDDEN')
        if who['session_id'] is not None:
            session = backend.store.get_session(who['session_id'])
            if session['origin'] == 'event' or query.get('bot') not in (None, who['bot_id']):
                raise APIError(403, 'FORBIDDEN')
        rows = visible(backend)
        selected = rows[after:after + limit]
        items = [read(backend, row)[0] for row in selected]
        next_after = after + len(selected) if after + len(selected) < len(rows) else None
        return 200, {'items': items, 'next_after': next_after}
