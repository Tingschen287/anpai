"""The owner's own acceptance verdict on a task; only the signed window may record one.

A reviewer bot still goes through `POST /v1/reviews` unchanged. This path accepts the window's
code-signature proof only, applies to a task whose executor has handed back and that is not yet
concluded, records `reviewer = owner`, and refuses a second verdict for the same hand-back.
"""
import uuid

from core.api import APIError
from core.store.owner_reviews import valid_input
from core.store.run_resolution import is_signed_owner

from .events import rows
from .redact import redact
from .registry import page_args
from .sessions import now
from .tasks import header

SETTLED = ('done', 'dropped')
UNSETTLED = ('queued', 'running', 'unknown')


def _owner(backend, headers):
    proof = backend.proof_authority
    if (header(headers, 'X-Anpai-Session') is not None or header(headers, 'Origin') is not None
            or proof is None or proof.principal != backend.local_principal
            or not is_signed_owner(backend.store, proof.principal)):
        raise APIError(403, 'HUMAN_PROOF_REQUIRED')
    return proof


def _handed_back(backend, task_id):
    """The only state an owner verdict applies to: a hand-back exists and nothing is still running."""
    runs = rows(backend.store, 'SELECT status FROM runs WHERE task_id=?', task_id)
    if not runs:
        raise APIError(409, 'CONFLICT')
    if any(run['status'] in UNSETTLED for run in runs):
        raise APIError(422, 'REVIEW_REQUIRED')
    return backend.owner_reviews.watermark(task_id)


def _record(record):
    return {**record, 'reviewer': 'owner'}


def post(backend, params, query, body, headers):
    authority = _owner(backend, headers)
    task_id = params.get('id')
    if (not isinstance(body, dict) or body.keys() - {'revision', 'verdict', 'reason', 'proof'}
            or not valid_input(task_id, body.get('revision'), body.get('verdict'), body.get('reason', ''))):
        raise APIError(400, 'INVALID_REQUEST')
    proof = body.get('proof')
    if not isinstance(proof, str) or len(proof) != 64:
        raise APIError(403, 'HUMAN_PROOF_REQUIRED')
    revision, verdict, reason = body['revision'], body['verdict'], body.get('reason', '')

    def decide():
        task = backend.store.get_task(task_id)
        if task['state'] in SETTLED or task['revision'] != revision:
            raise APIError(409, 'CONFLICT')
        watermark = _handed_back(backend, task_id)
        if backend.owner_reviews.settled(task_id, revision, watermark):
            raise APIError(409, 'CONFLICT')

        def apply():
            record = {'id': uuid.uuid4().hex, 'task_id': task_id, 'revision': revision, 'verdict': verdict,
                      'reason': redact(reason, secrets=backend.intake.files.secrets),
                      'decided_by': authority.principal, 'decided_at': now(), 'run_watermark': watermark}
            backend.owner_reviews.append(record)
            # The frozen stream schema has no review event; this invalidates task views.
            backend.store.append_stream_event('task.updated', task)
            return 201, _record(record)

        return authority.consume_owner_review(proof, task_id, revision, verdict, reason, apply)

    status, receipt, _ = backend.once('post_task_owner_review', params, headers, body, decide)
    return status, receipt


def _awaiting(backend, task_id):
    """True while this exact hand-back still waits for the owner's verdict."""
    task = backend.store.get_task(task_id)
    if task['state'] in SETTLED:
        return False
    try:
        watermark = _handed_back(backend, task_id)
    except APIError:
        return False
    return not backend.owner_reviews.settled(task_id, task['revision'], watermark)


def get(backend, params, query, body, headers):
    if header(headers, 'X-Anpai-Session') is not None:
        raise APIError(403, 'FORBIDDEN')
    after, limit = page_args(query)
    task_id = params.get('id')
    backend.store.get_task(task_id)
    items, next_after = backend.owner_reviews.page(task_id, after, limit)
    return 200, {'items': [_record(item) for item in items], 'next_after': next_after,
                 'awaiting': _awaiting(backend, task_id)}


OPERATIONS = {'post_task_owner_review': post, 'get_task_owner_reviews': get}
