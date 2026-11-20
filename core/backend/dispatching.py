"""Durable task dispatch: select, start one turn, deliver, and account for its result."""
import json
import logging
import os
import stat
import threading
import time
import uuid
from datetime import datetime, timezone

from core.api import APIError
from core.channel import Actor, Channel
from core.dispatch import PolicyError, UsageCounter, fallback, import_legacy, select
from core.store import StoreError
from core.store.sqlite import SUPERVISOR_TYPES

from .events import atomic, rows
from .registry import validate
from .redact import redact
from .sessions import (ConnectorError, Turn, connector, dispatch, executor_error, issue_identity,
                       live, require_executor, save_text, set_state)
from .tasks import active, header, identity, once

INTERNAL = '@anpai-dispatch'
TERMINAL = {'succeeded': 'done', 'failed': 'failed', 'interrupted': 'failed', 'unknown': 'unknown'}
_LOG = logging.getLogger(__name__)
QUOTA = {'QUOTA', 'QUOTA_EXHAUSTED', 'RATE_LIMIT', 'RATE_LIMITED', 'OVERLOADED', 'NETWORK', 'STUCK'}
EFFORTS = dict(zip(('low', 'medium', 'high', 'xhigh', 'max'), ('低', '中', '高', '更高', '最高')))
REASONS = ('override_reason', 'effort_reason')


def _authorize_reasons(backend, who, body):
    """Trust is not a job role: only the window or a registered supervisor may override.

    Use both the session's frozen bot version and its current definition. Promoting a
    worker cannot promote an old session; demoting a supervisor revokes its privilege.
    Task.owner_bot is routing/ownership metadata, not an override grant.
    """
    if not any(key in body for key in REASONS):
        return
    if (who.get('role') == 'window' and who.get('principal') == backend.local_principal
            and backend.local_principal and who.get('session_id') is None and who.get('bot_id') is None):
        return
    sid, bot_id = who.get('session_id'), who.get('bot_id')
    if who.get('role') == 'owner' and sid and bot_id and who.get('principal') == 'session:' + sid:
        session = backend.store.get_session(sid)
        if session['bot_id'] == bot_id and session['origin'] != 'event':
            current = backend.store.get_bot(bot_id)
            frozen = current['definition'] if session['bot_version'] == current['version'] else None
            if frozen is None:
                # get_bot(id, old_version) retains the hash, but returns the CURRENT
                # definition. Only the trusted write receipt contains the old content.
                receipts = rows(backend.store, "SELECT response FROM idempotency WHERE method IN ('POST','PUT') "
                                "AND json_extract(response,'$.id')=? AND json_extract(response,'$.version')=?",
                                bot_id, session['bot_version'])
                frozen = json.loads(receipts[0]['response']) if receipts else None
            definitions = [frozen, current['definition']]
            if all(d and d.get('type') == 'supervisor' and d.get('trust') == 'owner' for d in definitions):
                return
    raise APIError(403, 'FORBIDDEN')


def _audit_denial(backend, who, body, headers):
    # Save independently of the rejected dispatch transaction; never save bearer/session
    # tokens or raw reasons. This internal receipt is not a Run or a public stream event.
    if who is None:
        try:
            token = header(headers, 'X-Anpai-Session')
            who = backend.authenticate_session(token) if token else None
        except APIError:
            who = None
    audit = {'code': 'FORBIDDEN', 'task_id': body['task_id'],
             'executor': body['executor'],
             'caller': {key: who.get(key) for key in ('principal', 'bot_id', 'session_id', 'role')} if who else None,
             'reasons': {key: redact(body[key], secrets=backend.intake.files.secrets) for key in REASONS if key in body}}
    backend.store.execute_idempotent(INTERNAL, 'INTERNAL', '/dispatch/denied', uuid.uuid4().hex,
                                     audit, lambda: (403, audit))


def _policy_spec(spec, probe):
    spec = dict(spec)
    family = {'claude-code': 'claude', 'codex': 'codex', 'codex-app-server': 'codex'}.get(spec['cli'])
    if spec['cli'] == 'fake' and probe is not None:  # isolated E1 connector only
        family = 'codex' if spec['model'].startswith('gpt-') else 'claude'
    spec['kind'] = family or spec['cli']
    return spec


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
    names = [row['id'] for row in found if row['id'] != task['owner_bot']
             and backend.store.get_bot(row['id'])['definition'].get('type') not in SUPERVISOR_TYPES]
    if requested != task['owner_bot'] and requested not in names:
        backend.store.require_dispatch_executor(requested)
    executors = {}
    for name in {*names, requested, task['owner_bot']}:
        bot = backend.store.get_bot(name)
        specs = bot['definition'].get('executors') or []
        if specs:
            executors[name] = _policy_spec(specs[0], backend.probe)
    return names, executors


def _selection(backend, task, requested, *, exhausted=(), explicit=True, body=None):
    candidates, executors = _candidates(backend, task, requested)
    body = body or {}
    if body and requested != task['owner_bot']:
        current = backend.store.get_bot(requested)
        if body['bot_version'] != current['version']:
            session = backend.store.get_session(body['session_id'])
            if (session['bot_id'], session['bot_version']) != (requested, body['bot_version']):
                raise APIError(409, 'CONFLICT')
            executors[requested] = _policy_spec(_old_spec(backend.store, current, session), backend.probe)
    settings = _rules(backend, task['owner_bot'], candidates, executors)
    bot = settings.bots[task['owner_bot']]
    names = [requested] if explicit and requested != task['owner_bot'] else None
    at = getattr(backend.probe, 'policy_at', None) or datetime.now(timezone.utc)
    spec = executors.get(requested, {})
    effort = EFFORTS.get(body.get('effort'), body.get('effort')) if spec.get('reasoning') else None
    # Only the isolated E1 probe can supply a fixture quota. Production unknown stays closed.
    quota = getattr(backend.probe, 'dispatch_quota', None)
    return settings, select(settings, bot, at=at, exhausted=exhausted,
                            explicit=names, override_reason=body.get('override_reason'),
                            effort=effort, effort_reason=body.get('effort_reason'), quota=quota)


def _new_session(backend, bot, executor=None):
    executor = executor or bot['definition']['executors'][0]
    require_executor(backend, executor)
    sid, resource = uuid.uuid4().hex, uuid.uuid4().hex
    spec = {'id': sid, 'bot_id': bot['id'], 'bot_version': bot['version'], 'cli': executor['cli'],
            'workdir': bot['definition']['studio']}
    try:
        native = connector(backend, executor['cli']).start(spec, executor)
    except ConnectorError as exc:
        raise APIError(409, 'CONFLICT', str(exc)) from None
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
    # The store checks expiry and stop gates atomically when acquiring or reclaiming.
    from .sessions import now
    lease = store.acquire_lease(resource, principal, 'terminal', now(30))
    return (lease['lease_id'], lease['generation']), True


def _old_spec(store, bot, session):
    """The bot write receipt preserves the original definition before later PUTs.

    Direct Store clients may only have the existing Run snapshot available.
    Never trust a caller's model/effort merely because its session is old.
    """
    snapshots = rows(store, "SELECT response FROM idempotency WHERE method IN ('POST','PUT') "
                     "AND json_extract(response,'$.id')=? AND json_extract(response,'$.version')=?",
                     bot['id'], session['bot_version'])
    for snapshot in snapshots:
        definition = json.loads(snapshot['response'])
        specs = [spec for spec in definition.get('executors', []) if spec['cli'] == session['cli']]
        if specs:
            return specs[0]
    prior = rows(store, 'SELECT model,effort FROM runs WHERE session_id=? ORDER BY rowid LIMIT 1', session['id'])
    if not prior:
        raise APIError(409, 'CONFLICT')
    return {'cli': session['cli'], **prior[0]}


def _commit(backend, who, body, selected=None, fresh_session=False, previous_run=None):
    _authorize_reasons(backend, who, body)
    active(backend, who)
    store = backend.store
    task = store.get_task(body['task_id'])
    store.require_task_supervisor(task, who['principal'])
    if body['task_revision'] != task['revision'] or task['state'] in ('done', 'dropped'):
        raise APIError(409, 'CONFLICT')
    try:
        store._check_task_run_available(task['id'])
    except StoreError as exc:
        raise APIError(409, exc.code, str(exc)) from None
    choice = None
    if selected is None:
        _settings, choice = _selection(backend, task, body['executor'], body=body)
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
            if not specs or body['model'] != specs[0]['model']:
                raise APIError(409, 'CONFLICT')
            spec = dict(specs[0])
            if choice and choice.effort:
                spec['effort'] = next(k for k, v in EFFORTS.items() if v == choice.effort['effort'])
            if body['effort'] != spec['effort']:
                raise APIError(409, 'CONFLICT')
        else:
            spec = _old_spec(store, bot, session)
            if (body['model'], body['effort']) != (spec['model'], spec['effort']):
                raise APIError(409, 'CONFLICT')
        require_executor(backend, spec)
        if session['state'] in ('ended', 'unknown'):
            raise APIError(409, 'CONFLICT')
        if (body['bot_version'] == current['version'] and choice and choice.effort
                and spec['effort'] != specs[0]['effort']):
            resource = store.lease_status(session['id'])['resource_id']
            store.check_lease_available(resource, 'terminal')
            session = _new_session(backend, bot, spec)
    else:
        bot = store.get_bot(selected)
        session = _new_session(backend, bot)
        spec = next(e for e in bot['definition']['executors'] if e['cli'] == session['cli'])
    run_id = f'{time.time_ns():016x}{uuid.uuid4().hex[:16]}'
    data = {'task_id': task['id'], 'executor': selected, 'model': spec['model'], 'effort': spec['effort'],
            'session_id': session['id'], 'bot_version': bot['version'], 'task_revision': task['revision']}
    data['dispatch_context'] = {
        'principal': who['principal'], 'bot_id': who['bot_id'],
        **redact({
            'override_reason': choice.owner_rule_override if choice else None,
            'effort_reason': choice.effort['reason'] if choice and choice.effort else None,
            'owner_rules': list(choice.override_hits) if choice else [],
        }, secrets=backend.intake.files.secrets)}
    held = _held_run(backend)
    workdirs, tracked_clis = {}, []
    for cli, driver in backend.connectors.items():
        sessions = getattr(driver, 'sessions', None)
        if isinstance(sessions, dict):
            tracked_clis.append(cli)
            for sid, native in list(sessions.items()):
                if getattr(native, 'workdir', None):
                    workdirs[sid] = native.workdir
    try:
        run = store.create_run(run_id, data, status='queued' if held == 'queued' else 'running',
                               principal=who['principal'], workspace=_workspace(backend),
                               workdirs=workdirs, tracked_clis=tracked_clis)
    except StoreError as exc:
        if str(exc).startswith(('TASK_RUN_ACTIVE：', 'WORKDIR_BUSY：', 'WORKDIR_UNCONFIRMED：')):
            raise APIError(409, exc.code, str(exc)) from None
        raise
    inbox = backend.inbox.ledger
    if previous_run is not None:
        inbox.inherit_origin(run_id, previous_run)
    else:
        inbox.link_origin('run_outcome', run_id, who['session_id'])
    if held == 'unknown':
        run = store.transition_run(run_id, 'unknown')
        inbox.outcome(run)
    if held:  # stuck on purpose: no turn, no connector, no successor
        return {'run': run, 'held': True}
    handle, acquired = _lease(backend, session, who['principal'])
    text = (f"Task: {task['title']}\nTask-ID: {task['id']}\nRun-ID: {run_id}\n"
            f"Task-Revision: {task['revision']}\n请完成这件活并交回。\n")
    ref = save_text(backend, text, who['principal'])
    message = {'mid': 'dispatch-' + run_id, 'thread': task['id'], 'to': selected,
               'kind': 'dispatch', 'body_ref': ref}
    actor = (Actor.from_bot(store, who['bot_id'], who['session_id']) if who['bot_id']
             else Actor(who['principal'], 'owner'))
    receipt = Channel(store).deliver(message, actor=actor, session_id=session['id'])
    store.create_turn(run_id, session['id'])
    snapshot = _artifact_snapshot(backend, session)
    turn = Turn(backend, set_state(store, session['id'], 'busy'), run_id, handle, receipt['message'],
                include_tool_results=True, artifact_callback=lambda: _artifact_text(snapshot),
                handoff_to=task['owner_bot'])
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
            _LOG.error('Run %s settlement failed; marking it unknown', run_id)
            try:
                with atomic(backend.store):
                    if backend.store.get_run(run_id)['status'] in ('queued', 'running'):
                        settled = backend.store.transition_run(run_id, 'unknown', tokens_in=None, tokens_out=None)
                        backend.inbox.ledger.outcome(settled)
                    _release(backend, run_id, pending['lease'], pending['acquired'])
            except Exception:
                _LOG.error('Run %s could not be marked unknown', run_id)

    threading.Thread(target=watch, name='anpai-run-' + run_id[:8], daemon=True).start()
    dispatch(backend, pending['turn'], 'send', pending['text'])


def _usage(store, run_id):
    counter = UsageCounter()
    missing = set()
    events = rows(store, "SELECT seq,payload FROM turn_events WHERE turn_id=? AND kind='usage' AND late=0 ORDER BY seq", run_id)
    try:
        for event in events:
            payload = json.loads(event['payload'])
            counter.update(str(event['seq']), payload)
            for name in ('input_tokens', 'output_tokens'):
                if payload.get(name) is None:
                    missing.add(name)
    except (ValueError, TypeError, AttributeError):
        _LOG.warning('Run %s has invalid usage; recording unknown', run_id)
        return None, None
    def bounded(name, value):
        return value if name not in missing and value is not None and value <= 2**63 - 1 else None
    return (bounded('input_tokens', counter.value.input_tokens),
            bounded('output_tokens', counter.value.output_tokens))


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
                settled = backend.store.transition_run(run_id, TERMINAL[turn['state']],
                                                       tokens_in=tokens_in, tokens_out=tokens_out,
                                                       model=backend.store.reported_run_model(run_id))
                backend.inbox.ledger.outcome(settled)
            _release(backend, run_id, handle, acquired)
        if backend.probe is not None:
            backend.probe.reached('run_finished')
        run = backend.store.get_run(run_id)
        if run['status'] == 'failed' and turn['state'] == 'failed':
            reason = _quota_failure(backend.store, run_id)
            if reason:
                _fallback(backend, run)
        return


def _fallback(backend, old):
    pending = []
    with atomic(backend.store):
        failure = backend.store.confirmed_dispatch_failure(old['id'])
        if failure not in QUOTA:
            return
        reason = {'QUOTA_EXHAUSTED': 'quota', 'RATE_LIMIT': 'rate_limit',
                  'RATE_LIMITED': 'rate_limit'}.get(failure, failure.lower())
        # Reasoning runs never silently change executor or effort after a quota failure.
        bot = backend.store.get_bot(old['executor'])
        original = _old_spec(backend.store, bot, backend.store.get_session(old['session_id']))
        if original.get('reasoning'):
            return
        task = backend.store.get_task(old['task_id'])
        attempted = [row['executor'] for row in rows(backend.store, 'SELECT executor FROM runs WHERE task_id=?', task['id'])]
        settings, choice = _selection(backend, task, old['executor'], exhausted=attempted, explicit=False)
        if not choice.candidates:
            return
        name = choice.candidates[0]
        history = [{'stopped': True, 'state': 'failed', 'final_received': True,
                    'reason': reason, 'handoff': False}]
        if fallback(history, settings.executors[name]) != 'next':
            return
        bot = backend.store.get_bot(name)
        spec = bot['definition']['executors'][0]
        if executor_error(backend, spec):
            return
        body = {'task_id': task['id'], 'executor': name, 'model': spec['model'], 'effort': spec['effort'],
                'session_id': old['session_id'], 'bot_version': bot['version'], 'task_revision': task['revision']}
        context = old.get('dispatch_context')
        if not context:
            return
        principal = context['principal']
        who = {'principal': principal, 'bot_id': context['bot_id'],
               'session_id': principal.removeprefix('session:') if context['bot_id'] else None}

        def commit():
            value = _commit(backend, who, body, selected=name, fresh_session=True, previous_run=old['id'])
            pending.append(value)
            return 201, value['run']

        backend.store.execute_idempotent(INTERNAL, 'INTERNAL', '/dispatch/fallback/' + old['id'], 'once', body, commit)
    if pending:
        _activate(backend, pending[0])


def create(backend, params, query, body, headers):
    validate('RunInput', body)
    who = None
    pending = []
    try:
        who = identity(backend, headers, write=True)
        with atomic(backend.store):
            _authorize_reasons(backend, who, body)
        def commit():
            value = _commit(backend, who, body)
            pending.append(value)
            return 201, value['run']
        request = {**body, **{key: redact(body[key], secrets=backend.intake.files.secrets)
                              for key in REASONS if key in body}}
        result = once(backend, who, 'POST', '/v1/runs', headers, request, commit)
    except PolicyError as exc:
        raise APIError(409, 'CONFLICT', redact(str(exc), secrets=backend.intake.files.secrets)) from None
    except APIError as exc:
        if exc.code == 'FORBIDDEN' and any(key in body for key in REASONS):
            _audit_denial(backend, who, body, headers)
        raise
    if pending:
        _activate(backend, pending[0])
    return result
