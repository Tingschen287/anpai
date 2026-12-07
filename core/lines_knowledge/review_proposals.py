"""Freeze one candidate and its exact proposed bytes for a human Decision."""
from difflib import unified_diff
from hashlib import sha256
from io import StringIO
import json
import logging

from core.backend.decisions import create_decision, expire_decision
from core.backend.events import atomic, rows
from core.backend.redact import redact
from core.backend.sessions import load_text, save_text
from core.memory.batch import BatchError
from core.memory.workspace import capture, require, root as workspace
from core.store.memory_batch import MemoryBatches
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


def displayed(decision, secrets, *, already_displayed=False):
    """The diff exactly as the formal Decision view shows it: the displayed context less its
    header. None when the view did not keep the header's shape."""
    context_ = decision['context'] if already_displayed else _formal(decision['context'], secrets)
    lines = context_.split('\n', _HEADER)
    return lines[_HEADER] if len(lines) == _HEADER + 1 and lines[2] == '' else None


def view_binding(decision, secrets, *, already_displayed=False):
    """Commit to the displayed diff and filter configuration, without storing its values."""
    shown = displayed(decision, secrets, already_displayed=already_displayed)
    configuration = json.dumps(sorted(set(secrets)), ensure_ascii=False, separators=(',', ':'))
    return {'display_sha256': sha256(shown.encode()).hexdigest() if shown is not None else None,
            'display_filter_sha256': sha256(configuration.encode()).hexdigest()}


def observe_view(store, decision, secrets):
    """Record a changed formal view before delivering it, even if filters later revert."""
    if decision.get('state') != 'open' or not isinstance(decision.get('id'), str):
        return
    with atomic(store):
        try:
            # The formal view can also mask the action name or candidate ID. Use the
            # stored Decision for identification, and the delivered view for its hash.
            action = store.get_decision(decision['id']).get('action') or {}
            if action.get('action') != ACTION:
                return
            candidate_id = (action.get('arguments') or {}).get('candidate_id')
            if not isinstance(candidate_id, str):
                return
            proposal = get(store, candidate_id)
        except StoreError as error:
            if error.code == 'NOT_FOUND':
                return
            raise
        if proposal['decision_id'] != decision['id']:
            return
        binding = view_binding(decision, secrets, already_displayed=True)
        if any(proposal.get(key) != value for key, value in binding.items()):
            CandidateApprovals(store).mark_display_changed(decision['id'])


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
    MemoryBatches(store).bind_origin('decision', decision['id'], capture(workspace(backend), missing_ok=True))
    snapshot = {'source': source, 'origin_trust': trust, **view_binding(decision, backend.redaction_values())}
    store.execute_idempotent(*_SNAPSHOT, candidate_id, {}, lambda: (201, snapshot))
    proposal = store.m5.bundle_candidate(candidate_id, decision['id'], path, diff)
    from .candidate_approval import prepare
    prepare(backend, decision)
    return proposal


def reissue(backend, candidate, proposal, *, previous, text=None, invocation=None):
    """One new open Decision for a bundled candidate; nothing here reaches the workspace.

    A legacy open Decision is expired and kept for audit; its replacement uses filtered
    source bytes when necessary. An answered Decision's action closes denied and the
    replacement uses the current formal view's bytes. Neither path writes the workspace.
    """
    store = backend.store
    candidate_id, trust = candidate['id'], proposal['origin_trust']
    legacy = text is None
    secrets = backend.redaction_values()
    if legacy:
        source, diff = proposal['source'], proposal['diff']
        # A P18 proposal may contain a value the current formal view masks. Preserve
        # its old Decision and source; a new proposal uses the view-safe bytes.
        if _formal(context(candidate_id, source, trust, diff), secrets) != context(candidate_id, source, trust, diff):
            text = load_text(backend, source)
    if text is not None:
        source = save_text(backend, redact(text, secrets=secrets, historical=True), backend.local_principal)
        diff = added_diff(proposal['path'], load_text(backend, source))
    context_ = context(candidate_id, source, trust, diff)
    if _formal(context_, secrets) != context_:
        raise StoreError('CONFLICT', 'the re-issued proposal would not display verbatim')
    decision = create_decision(backend, context_, [APPROVE, REJECT], REJECT,
        action={'target': {'kind': 'core'}, 'action': ACTION, 'arguments': {'candidate_id': candidate_id}},
        action_approve_option=APPROVE)
    origins = MemoryBatches(store)
    origin = origins.origin('decision', previous['id'])
    try:
        require(origin)
    except BatchError:
        # A fresh Decision may bind the current space when the old one is unavailable.
        origin = capture(workspace(backend), missing_ok=True)
    origins.bind_origin('decision', decision['id'], origin)
    snapshot = {'source': source, 'origin_trust': trust, **view_binding(decision, secrets)}
    # Keyed by the new Decision: the plain key already holds the first proposal.
    store.execute_idempotent(*_SNAPSHOT, f'{candidate_id}:{decision["id"]}', {}, lambda: (201, snapshot))
    approvals = CandidateApprovals(store)
    if legacy:
        approvals.rebind(candidate_id, decision, previous, diff=diff, source=source)
        expire_decision(backend, previous['id'])
    else:
        approvals.repropose(candidate_id, decision, previous=previous, diff=diff, source=source,
                            invocation=invocation)
    from .candidate_approval import prepare
    prepare(backend, decision)
    return get(store, candidate_id)


def reissue_legacy(backend):
    """Migrate independently: a bad old candidate stays untouched and can be retried."""
    store, reissued = backend.store, []
    for candidate in store.m5.list_candidates('bundled'):
        try:
            with atomic(store):
                proposal = get(store, candidate['id'])
                decision = store.get_decision(proposal['decision_id'])
                try:
                    store.get_action_invocation(decision_id=decision['id'])
                    continue
                except StoreError as error:
                    if error.code != 'NOT_FOUND':
                        raise
                if decision['state'] != 'open':
                    continue
                reissue(backend, candidate, proposal, previous=decision)
            reissued.append(candidate['id'])
        except Exception:  # One malformed legacy record must not prevent startup or later retries.
            logging.getLogger(__name__).warning('A legacy candidate migration was deferred')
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
