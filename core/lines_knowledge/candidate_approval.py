"""Bind candidate approval to its exact reviewed bytes and a P21 shared-memory batch."""
import copy
import hashlib
import uuid

from core.api import APIError
from core.backend.events import atomic
from core.backend.sessions import load_text
from core.memory.batch import TEMP_PREFIX, BatchError, area, inspect
from core.memory.batch_actions import start_batches
from core.memory.workspace import batch_root, require
from core.store import StoreError
from core.store.candidate_approval import CandidateApprovals

ACTION = 'accept_candidate'
KEY = ('core', None, ACTION)
REGISTRATION = {'effect': 'local', 'outcome': 'decision', 'parameters': {
    'type': 'object', 'properties': {'candidate_id': {'type': 'string', 'minLength': 1}},
    'required': ['candidate_id'], 'additionalProperties': False}}


def _advertise(backend):
    backend.action_gate.catalog.setdefault(KEY, copy.deepcopy(REGISTRATION))


_BOUND_DIFF = '_anpai_bound_candidate_diff'


def _mark_bound_diff(backend, decision):
    """Attach render-only metadata only to a Decision actually bound to this exact diff.

    The action arguments object is already permitted by the A2 schema.  The marker is
    never stored or used to authorize an action; remove any caller-supplied copy first.
    """
    action = decision.get('action')
    arguments = action.get('arguments') if isinstance(action, dict) else None
    if not isinstance(arguments, dict):
        return
    arguments.pop(_BOUND_DIFF, None)
    try:
        from . import review_proposals
        stored = backend.store.get_decision(decision['id'])
        bound = stored.get('action') or {}
        candidate_id = (bound.get('arguments') or {}).get('candidate_id')
        if bound.get('target') != {'kind': 'core'} or bound.get('action') != ACTION or not isinstance(candidate_id, str):
            return
        proposal = review_proposals.get(backend.store, candidate_id)
        shown = review_proposals.displayed(decision, (), already_displayed=True)
        if (proposal['decision_id'] == decision['id'] and shown == proposal['diff']
                and hashlib.sha256(shown.encode()).hexdigest() == proposal['diff_sha256']):
            arguments[_BOUND_DIFF] = True
    except (StoreError, KeyError, TypeError, AttributeError):
        return  # Missing, stale or malformed binding is always rendered as ordinary text.


def _watch_formal_views(backend):
    """Bind every delivered Decision list, snapshot and event to its actual displayed diff."""
    from .review_proposals import observe_view
    if getattr(backend, '_p19_view_watch', False):
        return
    backend._p19_view_watch = True
    list_decisions = backend.operations['get_decisions']
    snapshot, page = backend.events.snapshot, backend.events.page

    def observe(items, before, after):
        for item in items:
            observe_view(backend.store, item, before)
            if after != before:
                observe_view(backend.store, item, after)
            _mark_bound_diff(backend, item)

    def guarded_list(*args, **kwargs):
        before = backend.redaction_values()
        result = list_decisions(*args, **kwargs)
        observe(result[1]['items'], before, backend.redaction_values())
        return result

    def guarded_snapshot(*args, **kwargs):
        before = backend.events.redaction_values()
        result = snapshot(*args, **kwargs)
        observe(result['objects']['decisions'], before, backend.events.redaction_values())
        return result

    def guarded_page(*args, **kwargs):
        before = backend.events.redaction_values()
        result = page(*args, **kwargs)
        items = [event['data'] for event in result['items']
                 if event['type'] in ('decision.created', 'decision.answered', 'decision.expired')]
        observe(items, before, backend.events.redaction_values())
        return result

    def guarded_response(operation):
        def call(*args, **kwargs):
            status, decision = operation(*args, **kwargs)
            if isinstance(decision, dict):
                _mark_bound_diff(backend, decision)
            return status, decision
        return call

    backend.operations['get_decisions'] = guarded_list
    for operation in ('post_decisions', 'post_decisions_id_answer'):
        backend.operations[operation] = guarded_response(backend.operations[operation])
    backend.events.snapshot, backend.events.page = guarded_snapshot, guarded_page


def recover_interrupted(backend):
    """Reconcile only P19 batches whose file state and immutable approval both prove the outcome."""
    approvals = CandidateApprovals(backend.store)
    for batch_id in approvals.writing_batches():
        try:
            with atomic(backend.store):
                batch = approvals.writing_candidate(batch_id)
                if batch is None:
                    continue
                item = batch['items'][0]
                folder = area(batch_root(backend, batch), path=item['path'])
                if any(folder.glob(f"{TEMP_PREFIX}{batch['id']}-*")):
                    continue  # Never remove or adopt a leftover temporary during recovery.
                current = inspect(folder, item['path'])
                if item['state'] == 'pending' and not current['existed']:
                    approvals.recover_writing(batch['id'], item_state='pending')
                elif (item['state'] == 'written' and current['existed']
                      and current['sha256'] == item['sha256']
                      and (current['dev'], current['ino']) == (item['intent_dev'], item['intent_ino'])):
                    approvals.recover_writing(batch['id'], item_state='written')
        except (APIError, BatchError, StoreError, OSError, ValueError, KeyError, TypeError):
            # Ambiguous or inaccessible evidence follows the existing unknown path.
            continue


def startup(backend):
    """Before the listener accepts: the rule, the batch writer's completion hook, the
    restart check, and a new Decision for every proposal that predates action records."""
    _advertise(backend)
    _watch_formal_views(backend)
    start_batches(backend)
    approvals = CandidateApprovals(backend.store)
    approvals.complete_done()
    from . import review_proposals
    review_proposals.reissue_legacy(backend)


def prepare(backend, decision):
    """Record the pending local action whose two checks are decision then approval recheck."""
    store = backend.store
    try:
        saved = store.get_action_invocation(decision_id=decision['id'])
    except StoreError as error:
        if error.code != 'NOT_FOUND':
            raise
        action = decision['action']
        return store.create_action_invocation(uuid.uuid4().hex, backend.local_principal,
            action['target'], action['action'], action['arguments'], effect='local', outcome='decision',
            status='awaiting_decision', shadow=True, decision_id=decision['id'])
    if saved['effect'] != 'local' or saved['arguments'] != decision['action']['arguments']:
        raise StoreError('CONFLICT')
    return saved


def record_answer(ctx, updated, kind, checked):
    """Inside the answer's transaction, after the P15 gate recorded its recheck as `checked`.

    The write is bound to what the human saw: the diff generated from the candidate's bytes
    must equal both the bundled diff and the diff the formal Decision view displays. A view
    that masks part of the diff means the human approved text they never saw, so nothing is
    written; the approval closes denied and the candidate comes back as a verifiable proposal.
    """
    from . import review_proposals

    arguments = updated['action']['arguments']
    if set(arguments) != {'candidate_id'} or not isinstance(arguments['candidate_id'], str):
        raise StoreError('CONFLICT')
    candidate_id = arguments['candidate_id']
    candidate = ctx.store.m5.get_candidate(candidate_id)
    proposal = review_proposals.get(ctx.store, candidate_id)
    if (candidate['state'] != 'bundled' or proposal['decision_id'] != updated['id']
            or candidate['content_ref'] != proposal['source']
            or candidate['origin_trust'] != proposal['origin_trust']):
        raise StoreError('CONFLICT', 'candidate or source changed after review')
    if kind == 'denial':
        ctx.store.m5.transition_candidate(candidate_id, 'rejected')
        return
    if checked is None or checked['outcome'] != 'allow':
        raise StoreError('FORBIDDEN')
    text = load_text(ctx, candidate['content_ref'])
    diff = review_proposals.added_diff(proposal['path'], text)
    if diff != proposal['diff'] or hashlib.sha256(diff.encode()).hexdigest() != proposal['diff_sha256']:
        raise StoreError('CONFLICT', 'reviewed diff no longer matches candidate bytes')
    binding = review_proposals.view_binding(updated, ctx.redaction_values())
    if (binding['display_sha256'] != proposal['diff_sha256']
            or any(proposal.get(key) != value for key, value in binding.items())
            or CandidateApprovals(ctx.store).display_changed(updated['id'])):
        return review_proposals.reissue(ctx, candidate, proposal, previous=updated, text=text, invocation=checked)
    from core.store.memory_batch import MemoryBatches
    origin = MemoryBatches(ctx.store).origin('decision', updated['id'])
    try:
        target_root = require(origin)
    except BatchError:
        # An unknown or unavailable destination needs a fresh human review, not a guess.
        return review_proposals.reissue(ctx, candidate, proposal, previous=updated, text=text, invocation=checked)
    try:
        current = inspect(area(target_root, path=proposal['path']), proposal['path'])
    except BatchError as error:
        raise StoreError(error.code, error.detail) from None
    if current['existed']:
        raise StoreError('CONFLICT', 'candidate target appeared after review')
    item = {'seq': 1, 'item_id': candidate['content_ref']['sha256'], 'path': proposal['path'],
            'sha256': candidate['content_ref']['sha256'], 'kind': candidate['target'],
            'source': candidate_id, 'existed': False, 'prior_sha256': None, 'prior_mode': None,
            'principal': updated['answered_by'], 'diff_sha256': proposal['diff_sha256']}
    CandidateApprovals(ctx.store).stage(uuid.uuid4().hex, candidate=candidate, proposal=proposal,
                                       decision=updated, invocation=checked, item=item, origin=origin)
    ctx.memory_writer.wake()
