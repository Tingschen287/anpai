"""Freeze one candidate and its exact proposed bytes for a human Decision."""
from difflib import unified_diff
from hashlib import sha256
from io import StringIO
import json

from core.backend.decisions import create_decision, expire_decision
from core.backend.events import rows
from core.backend.redact import redact
from core.backend.sessions import load_text, save_text
from core.store import StoreError
from core.store.candidate_approval import CandidateApprovals

APPROVE, REJECT = '批准', '拒绝'
ACTION = 'accept_candidate'
_SNAPSHOT = '@anpai-review-proposal', 'INTERNAL', '/knowledge/proposal-source'
_DIRECTORIES = {
    'memory': '03.knowledge/memory',
    'lesson': '03.knowledge/lessons',
    'runbook': '03.knowledge/runbooks',
    'rule': '03.knowledge/lessons',  # A correction is a lesson; rule activation is separate.
}
_HEADER = 3  # title, source, blank line: everything in the context before the diff


def added_diff(path, text):
    if not text:
        return f'diff --git a/{path} b/{path}\nnew file mode 100644\n'
    return ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
                   for line in unified_diff([], StringIO(text).readlines(), '/dev/null', f'b/{path}'))


def context(candidate_id, source, trust, diff):
    # Full hashes in the context are subject to historical credential masking, so the
    # source digest is split into two halves no pattern recognises. The diff follows the
    # header verbatim; `displayed` reads it back from exactly there.
    digest = source['sha256']
    return (f"周复盘候选 {candidate_id}\n"
            f"来源 SHA-256 {digest[:32]} {digest[32:]} · {trust}\n\n{diff}")


def _formal(text, secrets):
    """The context as `decision_history` publishes it: the one redaction every Decision view applies."""
    return redact(text, secrets=secrets, historical=True)


def displayed(decision, secrets):
    """The diff exactly as the formal Decision view shows it: the displayed context less its
    header. None when the view did not keep the header's shape."""
    lines = _formal(decision['context'], secrets).split('\n', _HEADER)
    return lines[_HEADER] if len(lines) == _HEADER + 1 and lines[2] == '' else None


def bundle(backend, candidate, text):
    # The target selects a directory from the allowlist. The ID cannot supply path parts.
    candidate_id = candidate['id']
    name = sha256(candidate_id.encode()).hexdigest()[:32]
    path = f"{_DIRECTORIES[candidate['target']]}/{name}.md"
    diff = added_diff(path, text)
    source, trust = candidate['content_ref'], candidate['origin_trust']
    # The Decision binds to the one immutable proposal recorded under its ID.
    decision = create_decision(backend, context(candidate_id, source, trust, diff), [APPROVE, REJECT], REJECT,
        action={'target': {'kind': 'core'}, 'action': ACTION, 'arguments': {'candidate_id': candidate_id}},
        action_approve_option=APPROVE)
    store = backend.store
    store.execute_idempotent(*_SNAPSHOT, candidate_id, {},
                             lambda: (201, {'source': source, 'origin_trust': trust}))
    proposal = store.m5.bundle_candidate(candidate_id, decision['id'], path, diff)
    from .candidate_approval import prepare
    prepare(backend, decision)
    return proposal


def reissue(backend, candidate, proposal, *, previous, text=None, invocation=None):
    """One new open Decision for a bundled candidate; nothing here reaches the workspace.

    Without `text` the original diff and bytes stay (a proposal from before action records,
    whose Decision `previous` could never be answered into a run; it expires here). With
    `text` the formal view masked part of the diff a human approved, so `invocation`, that
    approval, closes denied and the candidate now carries `text` masked the way the view
    masks it; the new diff is built from exactly those stored bytes.
    """
    store = backend.store
    candidate_id, trust = candidate['id'], proposal['origin_trust']
    if text is None:
        source, diff = proposal['source'], proposal['diff']
    else:
        source = save_text(backend, redact(text, secrets=backend.redaction_values(), historical=True),
                           backend.local_principal)
        diff = added_diff(proposal['path'], load_text(backend, source))
    context_ = context(candidate_id, source, trust, diff)
    if _formal(context_, backend.redaction_values()) != context_:
        raise StoreError('CONFLICT', 'the re-issued proposal would not display verbatim')
    decision = create_decision(backend, context_, [APPROVE, REJECT], REJECT,
        action={'target': {'kind': 'core'}, 'action': ACTION, 'arguments': {'candidate_id': candidate_id}},
        action_approve_option=APPROVE)
    snapshot = {'source': source, 'origin_trust': trust}
    # Keyed by the new Decision: the plain key already holds the first proposal.
    store.execute_idempotent(*_SNAPSHOT, f'{candidate_id}:{decision["id"]}', {}, lambda: (201, snapshot))
    approvals = CandidateApprovals(store)
    if text is None:
        approvals.rebind(candidate_id, decision, previous)
        expire_decision(backend, previous['id'])
    else:
        approvals.repropose(candidate_id, decision, previous=previous, diff=diff, source=source,
                            invocation=invocation)
    from .candidate_approval import prepare
    prepare(backend, decision)
    return get(store, candidate_id)


def reissue_legacy(backend):
    """Startup: every bundled candidate whose open Decision has no action record gets a new
    Decision carrying the original proposal, so an answer can be verified and executed."""
    store, reissued = backend.store, []
    for candidate in store.m5.list_candidates('bundled'):
        proposal = get(store, candidate['id'])
        decision = store.get_decision(proposal['decision_id'])
        try:
            store.get_action_invocation(decision_id=decision['id'])
            continue
        except StoreError as error:
            if error.code != 'NOT_FOUND':
                raise
        if decision['state'] != 'open':
            continue  # answered before the upgrade: nothing can run it; the TTL sweep expires it
        reissue(backend, candidate, proposal, previous=decision)
        reissued.append(candidate['id'])
    return reissued


def get(store, candidate_id):
    proposal = store.m5.proposal(candidate_id)
    # A re-issued proposal's snapshot is keyed by its Decision; the first one's by the candidate.
    for key in (f'{candidate_id}:{proposal["decision_id"]}', candidate_id):
        snapshot = rows(store, """SELECT response FROM idempotency
            WHERE principal=? AND method=? AND path=? AND key=?""", *_SNAPSHOT, key)
        if snapshot:
            proposal.update(json.loads(snapshot[0]['response']))
            break
    return proposal
