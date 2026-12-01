"""Optional test-control adapter; it observes the product's durable index facts."""
from core.views.index_events import references


def install(control):
    control.observers['index_refs'] = lambda _root, *, event_id: references(control.backend.store, event_id)
