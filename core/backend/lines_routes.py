"""Window-only standing-line API."""
import uuid

from core.api import APIError
from core.store.line_tasks import LineTasks

from .registry import caller, validate


def get_lines(backend, params, query, body, headers):
    caller(headers)
    if set(query) - {'after', 'limit', 'bot'} or ('bot' in query and not query['bot']):
        raise APIError(400, 'INVALID_REQUEST')
    try:
        after, limit = int(query.get('after', 0)), int(query.get('limit', 50))
    except (TypeError, ValueError):
        raise APIError(400, 'INVALID_REQUEST') from None
    if after < 0 or not 1 <= limit <= 100:
        raise APIError(400, 'INVALID_REQUEST')
    return 200, LineTasks(backend.store).page(after=after, limit=limit, bot=query.get('bot'))


def post_lines(backend, params, query, body, headers):
    caller(headers)
    validate('LineInput', body)
    if not headers.get('Idempotency-Key'):
        raise APIError(400, 'INVALID_REQUEST')

    def create():
        backend.store.get_bot(body['lead_bot'])
        return 201, backend.store.m5.create_line({'id': uuid.uuid4().hex, **body})

    status, result, _ = backend.once('post_lines', params, headers, body, create)
    return status, result
