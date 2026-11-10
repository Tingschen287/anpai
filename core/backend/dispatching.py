"""Durable task dispatch: select, start one turn, deliver, and account for its result."""
import json
import os
import stat
import threading
import time
import uuid
from datetime import datetime, timezone

from core.api import APIError
from core.channel import Actor, Channel
from core.dispatch import PolicyError, UsageCounter, fallback, import_legacy, select

from .events import atomic, rows
from .registry import validate
from .redact import redact
from .sessions import Turn, connector, dispatch, issue_identity, live, save_text, set_state
from .tasks import active, identity, once

INTERNAL = '@anpai-dispatch'
TERMINAL = {'succeeded': 'done', 'failed': 'failed', 'interrupted': 'failed', 'unknown': 'unknown'}
QUOTA = {'QUOTA', 'QUOTA_EXHAUSTED', 'RATE_LIMIT', 'RATE_LIMITED', 'OVERLOADED', 'NETWORK', 'STUCK'}


def _workspace(backend):
    for item in backend.connectors.values():
        if getattr(item, 'workspace', None) is not None:
            return item.workspace
    return backend.data_dir.parent / 'workspace'


def _artifact_snapshot(backend, session):
    root = (_workspace(backend) / session['workdir']).resolve()
    found = {}
    try:
        entries = list(root.iterdir())
    except OSError:
        return root, found
    for path in entries:
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                found[path.name] = (info.st_mtime_ns, info.st_size)
        except OSError:
            pass
    return root, found


def _artifact_text(snapshot):
    root, previous = snapshot
    chunks = []
    try:
        entries = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError:
        return ''
    for path in entries:
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or previous.get(path.name) == (info.st_mtime_ns, info.st_size)
                    or info.st_size > 1024 * 1024):
                continue
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'r', encoding='utf-8', errors='replace') as source:
                text = source.read(1024 * 1024 + 1)
            if len(text.encode('utf-8')) <= 1024 * 1024:
                chunks.append(f'\nArtifact: {path.name}\n{text}')
        except (OSError, UnicodeError):
            continue
        if len(chunks) >= 8:
            break
    return ''.join(chunks)


def _rules(backend, owner, candidates, executors):
    workspace = _workspace(backend)
    path = workspace / 'owner-rules.json'
    if not path.is_file():
        path = workspace / 'm2' / 'owner-rules.json'
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))['rules'] if path.is_file() else []
        converted = []
        for item in raw:
            if (not isinstance(item, dict) or not {'id', 'op', 'target', 'quote'} <= set(item)
                    or set(item) - {'id', 'op', 'target', 'quote', 'since', 'until'}
                    or item['op'] not in ('disable', 'prefer', 'demote')):
                raise PolicyError('owner 派工规则格式无效')
            converted.append({'id': item['id'], 'since': item.get('since', '1970-01-01'),
                              'until': item.get('until'),
                              'owner_quote': item['quote'], 'roles': [owner],
                              'prefer': [item['target']] if item['op'] == 'prefer' else [],
                              'demote': [item['target']] if item['op'] == 'demote' else [],
                              'disable': [item['target']] if item['op'] == 'disable' else []})
        config = {'roles': {owner: {'primary': candidates}}, 'executors': executors}
        return import_legacy(config, {'rules': converted})
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise PolicyError(str(exc)) from exc


def _candidates(backend, task, requested):
    found = rows(backend.store, 'SELECT id FROM bots ORDER BY rowid')
    names = [row['id'] for row in found if row['id'] != task['owner_bot']]
    if requested != task['owner_bot'] and requested not in names:
        backend.store.get_bot(requested)
        names.insert(0, requested)
    executors = {}
    for name in {*names, requested, task['owner_bot']}:
        bot = backend.store.get_bot(name)
        specs = bot['definition'].get('executors') or []
        if specs:
            executors[name] = dict(specs[0])
    return names, executors


def _selection(backend, task, requested, *, exhausted=(), explicit=True):
    candidates, executors = _candidates(backend, task, requested)
    settings = _rules(backend, task['owner_bot'], candidates, executors)
    bot = settings.bots[task['owner_bot']]
    names = [requested] if explicit and requested != task['owner_bot'] else None
    at = getattr(backend.probe, 'policy_at', None) or datetime.now(timezone.utc)
    return settings, select(settings, bot, at=at, exhausted=exhausted,
                            explicit=names)


def _new_session(backend, bot):
    executor = bot['definition']['executors'][0]
    sid, resource = uuid.uuid4().hex, uuid.uuid4().hex
    spec = {'id': sid, 'bot_id': bot['id'], 'bot_version': bot['version'], 'cli': executor['cli'],
            'workdir': bot['definition']['studio']}
    try:
        native = connector(backend, executor['cli']).start(spec, executor)
    except Exception as exc:
        raise APIError(409, 'CONFLICT') from exc
    backend.store.create_session(sid, bot['id'], executor['cli'], 'dispatch', spec['workdir'],
                                 bot_version=bot['version'], cli_session_id=native)
    issue_identity(backend, sid, bot)
    backend.store.register_input_resource(resource, executor['cli'], native)
    backend.store.link_session_resource(sid, resource)
    return set_state(backend.store, sid, 'idle')


def _lease(backend, session, principal):
    store, sid = backend.store, session['id']
    resource = store.lease_status(sid)['resource_id']
    held = rows(store, 'SELECT lease_id FROM input_leases WHERE resource_id=?', resource)
    if held:
        raise APIError(409, 'CONFLICT')
    from .sessions import now
    lease = store.acquire_lease(resource, principal, 'terminal', now(30))
    return (lease['lease_id'], lease['generation']), True


def _commit(backend, who, body, selected=None, fresh_session=False):
    active(backend, who)
    store = backend.store
    task = store.get_task(body['task_id'])
    if body['task_revision'] != task['revision']:
        raise APIError(409, 'CONFLICT')
    if selected is None:
        _settings, choice = _selection(backend, task, body['executor'])
        if not choice.candidates:
            raise APIError(409, 'CONFLICT')
        selected = choice.candidates[0]
    if selected == body['executor'] and not fresh_session:
        session = store.get_session(body['session_id'])
        current = store.get_bot(selected)
        bot = store.get_bot(selected, body['bot_version'])
        if session['bot_id'] != selected or session['bot_version'] != body['bot_version']:
            raise APIError(409, 'CONFLICT')
        if body['bot_version'] == current['version']:
            specs = [e for e in current['definition']['executors'] if e['cli'] == session['cli']]
            if not specs or body['model'] != specs[0]['model'] or body['effort'] != specs[0]['effort']:
                raise APIError(409, 'CONFLICT')
            spec = specs[0]
        else:
            spec = {'model': body['model'], 'effort': body['effort']}
    else:
        bot = store.get_bot(selected)
        session = _new_session(backend, bot)
        spec = next(e for e in bot['definition']['executors'] if e['cli'] == session['cli'])
    run_id = f'{time.time_ns():016x}{uuid.uuid4().hex[:16]}'
    data = {'task_id': task['id'], 'executor': selected, 'model': spec['model'], 'effort': spec['effort'],
            'session_id': session['id'], 'bot_version': bot['version'], 'task_revision': task['revision']}
    held = _held_run(backend)
    run = store.create_run(run_id, data, status='queued' if held == 'queued' else 'running')
    if held == 'unknown':
        run = store.transition_run(run_id, 'unknown')
    if held:  # stuck on purpose: no turn, no connector, no successor
        return {'run': run, 'held': True}
    handle, acquired = _lease(backend, session, who['principal'])
    text = (f"Task: {task['title']}\nTask-ID: {task['id']}\nRun-ID: {run_id}\n"
            f"Task-Revision: {task['revision']}\n请完成这件活并交回。\n")
    ref = save_text(backend, text, who['principal'])
    message = {'mid': 'dispatch-' + run_id, 'thread': task['id'], 'to': selected,
               'kind': 'dispatch', 'body_ref': ref}
    actor = Actor.from_bot(store, task['owner_bot'], who['session_id'] if who['bot_id'] == task['owner_bot'] else None)
    receipt = Channel(store).deliver(message, actor=actor, session_id=session['id'])
    store.create_turn(run_id, session['id'])
    snapshot = _artifact_snapshot(backend, session)
    turn = Turn(backend, set_state(store, session['id'], 'busy'), run_id, handle, receipt['message'],
                include_tool_results=True, artifact_callback=lambda: _artifact_text(snapshot))
    live(backend)[run_id] = turn
    return {'run': run, 'turn': turn, 'text': text, 'lease': handle, 'acquired': acquired}


def _activate(backend, pending):
    if pending.get('held'):  # hold_run: the row stays, the connector is never started
        return
    run_id = pending['run']['id']

    def watch():
        try:
            _watch(backend, run_id, pending['lease'], pending['acquired'])
        except Exception:
            return

    threading.Thread(target=watch, name='anpai-run-' + run_id[:8], daemon=True).start()
    dispatch(backend, pending['turn'], 'send', pending['text'])


def _usage(store, run_id):
    counter = UsageCounter()
    missing = set()
    events = rows(store, "SELECT seq,payload FROM turn_events WHERE turn_id=? AND kind='usage' ORDER BY seq", run_id)
    for event in events:
        payload = json.loads(event['payload'])
        counter.update(str(event['seq']), payload)
        for name in ('input_tokens', 'output_tokens'):
            if payload.get(name) is None:
                missing.add(name)
    return (None if 'input_tokens' in missing else counter.value.input_tokens,
            None if 'output_tokens' in missing else counter.value.output_tokens)


def _quota_failure(store, run_id):
    events = rows(store, "SELECT payload FROM turn_events WHERE turn_id=? AND kind='error' ORDER BY seq", run_id)
    for event in events:
        payload = json.loads(event['payload'])
        reason = str(payload.get('code') or payload.get('reason') or '').upper()
        if reason in QUOTA:
            return {'QUOTA_EXHAUSTED': 'quota', 'RATE_LIMIT': 'rate_limit', 'RATE_LIMITED': 'rate_limit'}.get(
                reason, reason.lower())
    return None


def _held_run(backend):
    """Test mode only. A production start leaves probe unset, so this stays None."""
    probe = getattr(backend, 'probe', None)
    status = probe.held_run() if probe is not None and hasattr(probe, 'held_run') else None
    return status if status in ('queued', 'running', 'unknown') else None


def _release(backend, run_id, handle, acquired):
    if not acquired:
        return
    run = backend.store.get_run(run_id)
    resource = backend.store.lease_status(run['session_id'])['resource_id']
    try:
        backend.store.release_lease(resource, *handle)
    except Exception:
        pass


def _watch(backend, run_id, handle, acquired):
    while not backend.closing.wait(.02):
        turn = backend.store.get_turn(run_id)
        if turn['state'] in ('running', 'cancel_pending'):
            continue
        with atomic(backend.store):
            run = backend.store.get_run(run_id)
            if run['status'] in ('queued', 'running'):
                tokens_in, tokens_out = _usage(backend.store, run_id)
                backend.store.transition_run(run_id, TERMINAL[turn['state']],
                                             tokens_in=tokens_in, tokens_out=tokens_out)
            _release(backend, run_id, handle, acquired)
        if backend.probe is not None:
            backend.probe.reached('run_finished')
        run = backend.store.get_run(run_id)
        if run['status'] == 'failed':
            reason = _quota_failure(backend.store, run_id)
            if reason:
                _fallback(backend, run)
        return


def _fallback(backend, old):
    task = backend.store.get_task(old['task_id'])
    attempted = [row['executor'] for row in rows(backend.store, 'SELECT executor FROM runs WHERE task_id=?', task['id'])]
    settings, choice = _selection(backend, task, old['executor'], exhausted=attempted, explicit=False)
    if not choice.candidates:
        return
    name = choice.candidates[0]
    history = [{'stopped': True, 'state': 'failed', 'final_received': True,
                'reason': _quota_failure(backend.store, old['id']), 'handoff': False}]
    if fallback(history, settings.executors[name]) != 'next':
        return
    bot = backend.store.get_bot(name)
    spec = bot['definition']['executors'][0]
    body = {'task_id': task['id'], 'executor': name, 'model': spec['model'], 'effort': spec['effort'],
            'session_id': old['session_id'], 'bot_version': bot['version'], 'task_revision': task['revision']}
    who = {'principal': INTERNAL, 'bot_id': None, 'session_id': None}
    pending = []

    def commit():
        value = _commit(backend, who, body, selected=name, fresh_session=True)
        pending.append(value)
        return 201, value['run']

    backend.store.execute_idempotent(INTERNAL, 'INTERNAL', '/dispatch/fallback/' + old['id'], 'once', body, commit)
    if pending:
        _activate(backend, pending[0])


def create(backend, params, query, body, headers):
    validate('RunInput', body)
    who = identity(backend, headers, write=True)
    pending = []
    try:
        def commit():
            value = _commit(backend, who, body)
            pending.append(value)
            return 201, value['run']
        result = once(backend, who, 'POST', '/v1/runs', headers, body, commit)
    except PolicyError as exc:
        raise APIError(409, 'CONFLICT', redact(str(exc))) from None
    if pending:
        _activate(backend, pending[0])
    return result
