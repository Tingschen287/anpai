"""The A2 memory POST creates a candidate; it does not write shared memory."""
from core.api import APIError
from core.lines_knowledge.candidates import create

from .registry import validate
from .tasks import identity, once


def post_memory(backend, params, query, body, headers):
    if params or query:
        raise APIError(400, 'INVALID_REQUEST')
    validate('MemoryInput', body)
    who = identity(backend, headers, write=True)
    return once(backend, who, 'POST', '/v1/memory', headers, body,
                lambda: (201, create(backend, body, who)))
