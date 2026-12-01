"""Synthetic view facts written through the product ledger."""
import hashlib
import json
import re
import uuid

from core.backend.events import atomic
from core.backend.registry import LOCAL, validate
from core.backend.sessions import get_content
from core.views import VIEWS, read_view


_STATES = {'task': 'running', 'stop': 'paused', 'handoff': 'done', 'decision': 'open'}
_BOT = 'm5-view-fixture'
_EXECUTOR = {'cli': 'fake', 'model': 'fixture', 'effort': 'low'}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _read(store, project):
    return [{key: row[key] for key in ('kind', 'id', 'state', 'ref')}
            for view in VIEWS for row in read_view(store, view, project=project)]


def observe(backend, *, project):
    with atomic(backend.store):
        items = _read(backend.store, project)
        # A version of this project's durable facts. Rebuilding writes action
        # receipts and exports, neither of which changes the fact snapshot.
        return {'items': items, 'version': _digest([backend.store.epoch, project, items])}


def _ref(backend, path):
    match = re.fullmatch(r'content/[a-f0-9]{2}/([a-f0-9]{64})\.txt', path)
    if not match:
        raise ValueError('fact ref must be a stored content path')
    _, content = get_content(backend, {'sha256': match[1]}, {}, None, {})
    ref = content['body_ref']
    validate('Ref', ref)
    if ref['path'] != path:
        raise ValueError('fact ref differs from stored path')
    return ref


def _task(store, fact, project, ref):
    identifier = fact['id']
    source = {'project': project, 'node': identifier}
    body = {'title': identifier, 'owner_bot': _BOT, 'change': False, 'graph_ref': source}
    validate('TaskInput', body)
    task = store.create_task(identifier, body, LOCAL)
    store.update_task(identifier, {'evidence': [ref]}, task['revision'])
    # The built-in Graph is disabled on a fresh test ledger. Use its same
    # Store grant and projection checks within this transaction, then restore
    # the original grant before any worker can observe it.
    access = store.get_plugin_access('graph')
    active = access
    if not access['enabled'] or 'tasks.project' not in access['grants']:
        active = store.update_plugin_access('graph', expected_revision=access['revision'], enabled=True,
                                            grants=sorted(set(access['grants']) | {'tasks.project'}))
    projection = store.graph_projection
    projection.bindings('graph')
    projection.observe('graph', {'task_id': identifier, 'source_ref': source, 'source_revision': 1,
                                 'source_state': fact['state'], 'state': fact['state']})
    projection.apply(identifier, 1)
    if active is not access:
        store.update_plugin_access('graph', expected_revision=active['revision'],
                                   enabled=access['enabled'], grants=access['grants'])


def _run(store, identifier, kind, task, session, ref):
    body = {'task_id': task['id'], 'executor': _BOT, 'model': _EXECUTOR['model'],
            'effort': _EXECUTOR['effort'], 'session_id': session, 'bot_version': 1,
            'task_revision': task['revision']}
    validate('RunInput', body)
    store.create_run(identifier, body, status='running')
    store.create_turn(identifier, session)
    if kind == 'stop':
        store.transition_turn(identifier, 'cancel_pending')
        store.add_turn_stop_evidence(identifier, 'execution_stopped', ref)
        store.transition_turn(identifier, 'interrupted')
        store.transition_run(identifier, 'failed')
    else:
        store.transition_turn(identifier, 'succeeded')
        message = {'mid': identifier, 'thread': task['id'], 'kind': 'handoff', 'body_ref': ref,
                   'from': _BOT, 'to': _BOT, 'trust': 'owner', 'hop': 0}
        validate('Message', message)
        store.append_message(session, message, turn_id=identifier)
        store.transition_run(identifier, 'done')


def seed(backend, *, project, facts):
    if not isinstance(facts, list) or not facts:
        raise ValueError('facts must be a nonempty list')
    ids = set()
    for fact in facts:
        if (not isinstance(fact, dict) or fact.keys() != {'kind', 'id', 'state', 'ref'}
                or not all(isinstance(value, str) for value in fact.values())
                or _STATES.get(fact['kind']) != fact['state']
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', fact['id'])
                or fact['id'] in ids):
            raise ValueError('invalid or duplicate view fact')
        ids.add(fact['id'])
    store = backend.store

    def write():
        refs = {fact['id']: _ref(backend, fact['ref']) for fact in facts}
        if any(fact['kind'] != 'decision' for fact in facts):
            bot = {'name': _BOT, 'avatar': 'fixture', 'type': 'worker', 'mode': 'resident',
                   'executors': [_EXECUTOR], 'trust': 'owner', 'studio': 'fixture',
                   'brief': 'fixture/brief.md', 'listen': {'version': 1, 'rules': []}}
            validate('BotInput', bot)
            store.execute_idempotent('@m5-fixture', 'INTERNAL', '/m5/view-bot', _BOT, bot,
                                     lambda: (201, store.create_bot(_BOT, _BOT, bot)))
        for fact in facts:
            if fact['kind'] == 'task':
                _task(store, fact, project, refs[fact['id']])
        if any(fact['kind'] in ('stop', 'handoff') for fact in facts):
            tasks = read_view(store, 'board', project=project, bot=_BOT)
            if len(tasks) != 1:
                raise ValueError('stop and handoff facts need exactly one fixture task in the project')
            task = store.get_task(tasks[0]['id'])
            session = 'm5-view-' + uuid.uuid4().hex
            store.create_session(session, _BOT, 'fake', 'human', '.')
            store.register_input_resource(session, 'fake')
            store.link_session_resource(session, session)
        for fact in facts:
            identifier, kind = fact['id'], fact['kind']
            if kind in ('stop', 'handoff'):
                _run(store, identifier, kind, task, session, refs[identifier])
            elif kind == 'decision':
                action = {'target': {'kind': 'core'}, 'action': 'fixture',
                          'arguments': {'project': project, 'ref': refs[identifier]}}
                store.create_decision(identifier, identifier, ['yes', 'no'], 'no',
                                      action=action, action_approve_option='yes')
        return 201, {'seeded': len(facts)}

    request = {'project': project, 'facts': facts}
    return store.execute_idempotent('@m5-fixture', 'INTERNAL', '/m5/seed-views',
                                    _digest(request), request, write)[1]
