"""Compatibility hook for the existing signed-decision transaction."""
from core.gate import gate_for
from .events import rows


def record_decision_gate(store, decision, kind):
    return gate_for(store).record_decision(store, decision, kind)


def notify_decision_events(store, decision_id):
    """Republish complete linked events in the decision's transaction."""
    for link in rows(store, 'SELECT DISTINCT event_id FROM event_links WHERE decision_id=?', decision_id):
        store.append_stream_event('event.received', store.get_event(link['event_id']))
