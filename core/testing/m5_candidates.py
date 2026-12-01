"""Synthetic candidate sources and observations for the private M5 control socket."""
import hashlib
from functools import partial

from core.backend.events import rows
from core.backend.m5_routes import record_event


def install(control):
    control.commands['task_source'] = lambda root, *, key, trust: task_source(control.backend, key, trust)
    control.observers['candidates'] = lambda root, **filters: candidates(control.backend, **filters)


def task_source(backend, key, trust):
    if not isinstance(key, str) or not key or len(key) > 128 or trust not in ('owner', 'external'):
        raise ValueError('invalid synthetic task source')
    digest = hashlib.sha256(key.encode()).hexdigest()
    bot_id, line_id, source = 'm5-bot-' + digest, 'm5-line-' + digest, 'm5-source-' + digest
    store = backend.store
    definition = {'name': 'fixture', 'avatar': 'fixture', 'type': 'worker', 'mode': 'resident',
                  'executors': [{'cli': 'codex', 'model': 'fixture', 'effort': 'low'}],
                  'studio': 'fixture', 'brief': 'fixture/brief.md', 'trust': 'owner',
                  'listen': {'version': 1, 'rules': []}}
    line = {'id': line_id, 'name': 'fixture', 'lead_bot': bot_id, 'handbook_dir': 'fixture',
            'schedule': '0 1 * * *', 'inputs': {'version': 1, 'rules': [
                {'match': {'source': source}, 'route': 'list'}]}, 'trust': 'owner'}

    def prepare():
        store.create_bot(bot_id, 'fixture', definition)
        store.m5.create_line(line)
        return 201, {'line_id': line_id}

    store.execute_idempotent('@m5-fixture', 'INTERNAL', '/m5/candidate-source', key,
                             {'trust': trust}, prepare)
    event = backend.intake.receive(source=source, sender_id='fixture', dedupe_key=key,
        raw_text='Synthetic source', principal='local', trust=trust,
        source_receipt=partial(record_event, backend))
    found = rows(store, 'SELECT task_id FROM line_event_tasks WHERE line_id=? AND event_id=?',
                 line_id, event['id'])
    if len(found) != 1:
        raise ValueError('synthetic source did not produce one task')
    return {'task_id': found[0]['task_id'], 'line_id': line_id}


def candidates(backend, *, candidate_id=None):
    items = backend.store.m5.list_candidates()
    return [item for item in items if candidate_id is None or item['id'] == candidate_id]
