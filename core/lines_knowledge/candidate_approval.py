"""Bind candidate approval to its exact reviewed bytes and a P21 shared-memory batch."""
import copy
import hashlib
import uuid

from core.backend.briefs import workspace
from core.backend.sessions import load_text
from core.memory.batch import BatchError, area, inspect
from core.memory.batch_actions import start_batches
from core.store import StoreError
from core.store.candidate_approval import CandidateApprovals

ACTION = 'accept_candidate'
KEY = ('core', None, ACTION)
REGISTRATION = {'effect': 'local', 'outcome': 'decision', 'parameters': {
    'type': 'object', 'properties': {'candidate_id': {'type': 'string', 'minLength': 1}},
    'required': ['candidate_id'], 'additionalProperties': False}}
_LOCAL_ANSWERS = {ACTION, 'memory_propose'}


def _advertise(backend):
    backend.action_gate.catalog.setdefault(KEY, copy.deepcopy(REGISTRATION))


def startup(backend):
    _advertise(backend)
    if not getattr(backend, '_p19_answer_recheck', False):
        original_recheck = backend.record_decision_gate

        def recheck(store, decision, kind):
            try:
                invocation = store.get_action_invocation(decision_id=decision['id'])
            except StoreError as error:
                if error.code == 'NOT_FOUND':
                    return original_recheck(store, decision, kind)
                raise
            action = decision.get('action') or {}
            if invocation['effect'] != 'local' or action.get('action') not in _LOCAL_ANSWERS:
                return original_recheck(store, decision, kind)
            return _local_recheck(backend.action_gate, store, decision, kind, invocation)

        backend.record_decision_gate = recheck
        backend._p19_answer_recheck = True
    start_batches(backend)
    approvals = CandidateApprovals(backend.store)
    writer = backend.memory_writer
    if not getattr(writer, '_p19_candidate_completion', False):
        original = writer.write

        def write(batch_id):
            result = original(batch_id)
            approvals.complete(batch_id)
            return result

        writer.write = write
        writer._p19_candidate_completion = True
    approvals.complete_done()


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


def _local_recheck(gate, store, decision, kind, invocation):
    current = store.get_decision(decision['id'])
    action = current.get('action') or {}
    if (current != decision or current['state'] != 'answered' or kind not in ('approval', 'denial')
            or (current['answer'] == current['action_approve_option']) != (kind == 'approval')
            or invocation['status'] != 'awaiting_decision'
            or invocation['action'] != action.get('action') or invocation['arguments'] != action.get('arguments')):
        raise StoreError('HUMAN_PROOF_REQUIRED')
    try:
        checked = gate.evaluate(gate.filter_request(action))
    except (ValueError, TypeError):
        raise StoreError('FORBIDDEN') from None
    allowed = kind == 'approval' and checked['effect'] == 'local' and checked['outcome'] != 'deny'
    outcome = 'allow' if allowed else 'deny'
    return store.record_gate_check(invocation['id'], outcome, shadow=not allowed,
        decision_id=current['id'], decision_proof=kind, status='queued' if allowed else 'denied')


def record_answer(ctx, updated, kind, checked):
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
    try:
        current = inspect(area(workspace(ctx)), proposal['path'])
    except BatchError as error:
        raise StoreError(error.code, error.detail) from None
    if current['existed']:
        raise StoreError('CONFLICT', 'candidate target appeared after review')
    item = {'seq': 1, 'item_id': candidate['content_ref']['sha256'], 'path': proposal['path'],
            'sha256': candidate['content_ref']['sha256'], 'kind': candidate['target'],
            'source': candidate_id, 'existed': False, 'prior_sha256': None, 'prior_mode': None,
            'principal': updated['answered_by'], 'diff_sha256': proposal['diff_sha256']}
    CandidateApprovals(ctx.store).stage(uuid.uuid4().hex, candidate=candidate, proposal=proposal,
                                       decision=updated, invocation=checked, item=item)
    ctx.memory_writer.wake()
