"""Compatibility hook for the existing signed-decision transaction."""
from core.gate import gate_for


def record_decision_gate(store, decision, kind):
    return gate_for(store).record_decision(store, decision, kind)
