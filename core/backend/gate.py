"""Action gate. M1 registers no actions, so every action is treated as external: shadow only,
never executed. An approved decision yields a shadowed draft, a denial a denied action."""
import uuid

from core.store import StoreError


def record_decision_gate(store, decision, kind):
    """Re-run the gate for a just-answered decision inside the answer's transaction. The first
    verdict ('decision') and the re-check bound to the signed answer are both kept."""
    action = decision['action']
    try:
        invocation = store.get_action_invocation(decision_id=decision['id'])
    except StoreError as exc:
        if exc.code != 'NOT_FOUND':
            raise
        invocation = store.create_action_invocation(
            uuid.uuid4().hex, decision['answered_by'], action['target'], action['action'], action['arguments'],
            effect='external', outcome='decision', status='awaiting_decision', shadow=True,
            decision_id=decision['id'])
    outcome, status = ('allow', 'shadowed') if kind == 'approval' else ('deny', 'denied')
    return store.record_gate_check(invocation['id'], outcome, shadow=True, decision_id=decision['id'],
                                   decision_proof=kind, status=status)
