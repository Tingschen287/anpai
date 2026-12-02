"""Consume a verified weekly schedule receipt without applying any proposal."""
import hashlib
import json

from core.api import APIError
from core.backend.events import rows
from core.backend.sessions import load_text

from . import review_proposals

_PRINCIPAL = '@anpai-weekly-review'
_REVIEW = '/knowledge/weekly-review'
_SUGGESTION = '/knowledge/rule-suggestion'


def consume_schedule(runtime, event, payload):
    """Call after the built-in scheduler has verified and saved this event."""
    if payload['kind'] != 'weekly':
        return None
    backend = runtime.backend
    return backend.store.execute_idempotent(
        _PRINCIPAL, 'INTERNAL', _REVIEW, event['id'], payload,
        lambda: (200, _review(backend)))[1]


def _review(backend):
    store = backend.store
    bundled, deferred = [], []
    for candidate in store.m5.list_candidates('proposed'):
        try:
            text = load_text(backend, candidate['content_ref'])
        except APIError:
            deferred.append(candidate['id'])
            continue
        review_proposals.bundle(backend, candidate, text)
        bundled.append(candidate['id'])
    _record_suggestions(store)
    return {'candidate_ids': bundled, 'deferred': deferred}


def _record_suggestions(store):
    occurrences = {}
    for candidate in store.m5.list_candidates():
        if candidate['target'] != 'rule' or candidate['state'] not in ('bundled', 'accepted'):
            continue
        proposal = review_proposals.get(store, candidate['id'])
        if proposal['origin_trust'] != 'owner':
            continue
        source = proposal['source']
        task = store.get_task(candidate['task_id'])
        creator = task['created_by']
        occurrence = creator if creator.startswith('event:') else 'task:' + task['id']
        ids = occurrences.setdefault(source['sha256'], {})
        if occurrence in ids or len(ids) == 2:
            continue
        ids[occurrence] = candidate['id']
        if len(ids) == 2:
            suggestion = {'id': source['sha256'], 'source': source, 'candidate_ids': list(ids.values())}
            store.execute_idempotent(_PRINCIPAL, 'INTERNAL', _SUGGESTION, source['sha256'], {},
                                     lambda: (201, suggestion))


def receipt(store, event_id):
    records = rows(store, """SELECT response FROM idempotency
        WHERE principal=? AND method='INTERNAL' AND path=? AND key=?""",
        _PRINCIPAL, _REVIEW, event_id)
    return json.loads(records[0]['response']) if records else None


def rule_suggestions(store, *, text=None):
    digest = None if text is None else hashlib.sha256(text.encode()).hexdigest()
    records = rows(store, """SELECT response FROM idempotency
        WHERE principal=? AND method='INTERNAL' AND path=? AND (? IS NULL OR key=?) ORDER BY rowid""",
        _PRINCIPAL, _SUGGESTION, digest, digest)
    return [json.loads(record['response']) for record in records]
