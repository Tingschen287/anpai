"""A2 shared-memory list; the ledger index is the only source of visible entries."""
from core.api import APIError
from core.memory.read import pending_in_workspace, pending_view, read, visible

from .events import atomic
from .registry import SCHEMAS
from .tasks import read_identity

MAX_CONTENT_CHARS = SCHEMAS['Content']['properties']['text']['maxLength']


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
        rows = [(row, False) for row in visible(backend)]
        if who['role'] == 'window':
            rows.extend((row, True) for row in pending_in_workspace(backend))
            rows.sort(key=lambda pair: pair[0]['path'])
        selected = rows[after:after + limit]
        items = [pending_view(row) if pending else read(backend, row)[0] for row, pending in selected]
        next_after = after + len(selected) if after + len(selected) < len(rows) else None
        return 200, {'items': items, 'next_after': next_after}


def session_content(backend, sha256, headers):
    """Serve only a currently visible shared entry or this session's gated read result."""
    import json
    from .events import rows
    from .sessions import content_ref, load_text

    with atomic(backend.store):
        who = read_identity(backend, headers)
        if who['role'] != 'owner' or who['session_id'] is None:
            raise APIError(403, 'FORBIDDEN')
        session = backend.store.get_session(who['session_id'])
        if session['origin'] == 'event':
            raise APIError(403, 'FORBIDDEN')
        entries = visible(backend)
        shared = _shared_content(backend, entries, sha256)
        if shared is not None:
            return shared
        actions = rows(backend.store, """SELECT arguments FROM action_invocations
            WHERE principal=? AND target_kind='core' AND action='read_shared_memory'
              AND effect='local' AND status='succeeded' AND json_extract(output_ref,'$.sha256')=?""",
            who['principal'], sha256)
        if not actions:
            raise APIError(403, 'FORBIDDEN')
        ref = content_ref(backend, sha256, who['principal'])
        text = load_text(backend, ref)
        if len(text) > MAX_CONTENT_CHARS:
            raise APIError(409, 'CONFLICT')
        try:
            result = json.loads(text)
            current = {(entry['id'], entry['sha256']) for entry in entries}
            bound = any((json.loads(action['arguments'])['memory_id'], result['content_ref']['sha256']) in current
                        for action in actions)
        except (ValueError, TypeError, KeyError):
            bound = False
        if not bound:
            raise APIError(403, 'FORBIDDEN')
        return 200, {'body_ref': ref, 'text': text, 'media_type': 'text/plain'}


def _shared_content(backend, entries, sha256):
    row = next((entry for entry in entries if entry['sha256'] == sha256), None)
    if row is None:
        return None
    item, text = read(backend, row)
    if len(text) > MAX_CONTENT_CHARS:
        raise APIError(409, 'CONFLICT')
    return 200, {'body_ref': item['content_ref'], 'text': text, 'media_type': 'text/plain'}


def window_shared_content(backend, sha256):
    """After window authentication, allow only a currently visible shared entry."""
    with atomic(backend.store):
        result = _shared_content(backend, visible(backend), sha256)
        if result is None:
            raise APIError(403, 'FORBIDDEN')
        return result
