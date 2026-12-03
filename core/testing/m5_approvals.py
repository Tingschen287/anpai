"""Private observations and source replacement for candidate approval tests."""
from core.backend.sessions import save_text
from core.store.candidate_approval import CandidateApprovals


def install(control):
    control.commands['replace_input'] = lambda _root, *, candidate_id, text: replace_input(
        control.backend, candidate_id, text)
    control.observers['approvals'] = lambda _root, **filters: CandidateApprovals(
        control.backend.store).list(**filters)


def replace_input(backend, candidate_id, text):
    if not isinstance(text, str):
        raise ValueError('replacement input must be text')
    ref = save_text(backend, text, backend.local_principal)
    CandidateApprovals(backend.store).replace_input(candidate_id, ref)
    return {'candidate_id': candidate_id, 'content_ref': ref}
