"""Connect standing-line tasks to the M5 event receipt."""
from core.lines_knowledge.line_events import record


def record_event(backend, event):
    record(backend, event)
