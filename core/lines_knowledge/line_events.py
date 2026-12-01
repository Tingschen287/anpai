"""Apply first-match line rules to an accepted event's filtered text."""
from core.store.line_tasks import LineTasks


def match(inputs, event, text):
    for rule in inputs['rules']:
        if all(value in text if key == 'text_contains' else event[key] == value
               for key, value in rule['match'].items()):
            return rule['route']
    return 'ignore'


def record(backend, event):
    lines = backend.store.m5.list_lines()
    if not lines:
        return
    text = backend.intake.event_text(event)
    tasks = LineTasks(backend.store)
    for line in lines:
        if match(line['inputs'], event, text) != 'ignore':
            tasks.create_for_event(line, event)
