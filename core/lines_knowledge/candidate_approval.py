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


def _advertise(backend):
    backend.action_gate.catalog.setdefault(KEY, copy.deepcopy(REGISTRATION))


def startup(backend):
    """Before the listener accepts: the rule, the batch writer's completion hook, the
    restart check, and a new Decision for every proposal that predates action records."""
    _advertise(backend)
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
    if review_proposals.displayed(updated, ctx.redaction_values()) != diff:
        return review_proposals.reissue(ctx, candidate, proposal, previous=updated, text=text, invocation=checked)
    try:
        current = inspect(area(workspace(ctx), path=proposal['path']), proposal['path'])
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
