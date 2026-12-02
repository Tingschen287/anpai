"""Freeze one candidate and its exact proposed bytes for a human Decision."""
from difflib import unified_diff
from hashlib import sha256
from io import StringIO
import json

from core.backend.decisions import create_decision
from core.backend.events import rows

APPROVE, REJECT = '批准', '拒绝'
ACTION = 'accept_candidate'
_SNAPSHOT = '@anpai-review-proposal', 'INTERNAL', '/knowledge/proposal-source'
_DIRECTORIES = {
    'memory': '03.knowledge/memory',
    'lesson': '03.knowledge/lessons',
    'runbook': '03.knowledge/runbooks',
    'rule': '03.knowledge/lessons',  # A correction is a lesson; rule activation is separate.
}


def added_diff(path, text):
    if not text:
        return f'diff --git a/{path} b/{path}\nnew file mode 100644\n'
    return ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
                   for line in unified_diff([], StringIO(text).readlines(), '/dev/null', f'b/{path}'))


def bundle(backend, candidate, text):
    # The target selects a directory from the allowlist. The ID cannot supply path parts.
    candidate_id = candidate['id']
    name = sha256(candidate_id.encode()).hexdigest()[:32]
    path = f"{_DIRECTORIES[candidate['target']]}/{name}.md"
    diff = added_diff(path, text)
    source, trust = candidate['content_ref'], candidate['origin_trust']
    # The Decision binds to the one immutable proposal recorded under its ID.
    # Full hashes in action arguments are subject to historical credential masking.
    digest = source['sha256']
    context = (f"周复盘候选 {candidate_id}\n"
               f"来源 SHA-256 {digest[:32]} {digest[32:]} · {trust}\n\n{diff}")
    decision = create_decision(backend, context, [APPROVE, REJECT], REJECT,
        action={'target': {'kind': 'core'}, 'action': ACTION, 'arguments': {'candidate_id': candidate_id}},
        action_approve_option=APPROVE)
    store = backend.store
    store.execute_idempotent(*_SNAPSHOT, candidate_id, {},
                             lambda: (201, {'source': source, 'origin_trust': trust}))
    proposal = store.m5.bundle_candidate(candidate_id, decision['id'], path, diff)
    from .candidate_approval import prepare
    prepare(backend, decision)
    return proposal


def get(store, candidate_id):
    proposal = store.m5.proposal(candidate_id)
    snapshot = rows(store, """SELECT response FROM idempotency
        WHERE principal=? AND method=? AND path=? AND key=?""", *_SNAPSHOT, candidate_id)
    if snapshot:
        proposal.update(json.loads(snapshot[0]['response']))
    return proposal
