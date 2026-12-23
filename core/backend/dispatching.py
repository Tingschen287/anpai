"""Durable task dispatch: select, start one turn, deliver, and account for its result."""
import hashlib
import json
import logging
import os
import stat
import subprocess
import time
import uuid
from datetime import datetime, timezone

from core.api import APIError
from core.channel import Actor, Channel, ChannelError
from core.dispatch import PolicyError, UsageCounter, fallback, import_legacy, select
from core.dispatch.engine import CandidateQuotaError, validate_executor
from core.store import StoreError
from core.store.sqlite import SUPERVISOR_TYPES

from . import briefs, dispatch_rules, graph_dispatch, graph_handoff
from ._dispatch_advisory import trial
from .events import atomic, rows
from .registry import validate
from .redact import redact
from .sessions import (ConnectorError, Turn, connector, dispatch, executor_error, issue_identity,
                       live, now, require_executor, save_text, set_state)
from .tasks import active, header, identity, once, pagination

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
    return briefs.workspace(backend)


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


def _candidates(backend, task, requested, *, role=False):
    found = rows(backend.store, 'SELECT id FROM bots ORDER BY rowid')
    bots, executors = {}, {}
    for row in found:
        name = row['id']
        if name == task.get('owner_bot'):
            continue
        try:
            bot = backend.store.get_bot(name)
            definition = bot['definition']
            if definition.get('type') in SUPERVISOR_TYPES:
                continue
            if role:
                validate('BotInput', definition)
                if definition['trust'] != 'owner':
                    continue
                spec = _policy_spec(definition['executors'][0], backend.probe)
                validate_executor(spec)
                executors[name] = spec
            bots[name] = bot
        except (APIError, StoreError, ValueError, TypeError, KeyError, OSError):
            if not role or name == requested:
                raise
            continue
    if role:
        return bots, executors

    if requested != task['owner_bot'] and requested not in bots:
        backend.store.require_dispatch_executor(requested)
    executors = {}
    for name in {*bots, requested, task['owner_bot']}:
        bot = bots.get(name) or backend.store.get_bot(name)
        specs = bot['definition'].get('executors') or []
        if specs:
            executors[name] = _policy_spec(specs[0], backend.probe)
    return list(bots), executors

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


def _new_session(backend, bot, executor=None, *, sid=None):
    executor = executor or bot['definition']['executors'][0]
    require_executor(backend, executor)
    sid, resource = sid or uuid.uuid4().hex, uuid.uuid4().hex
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


def _lease(backend, session, principal, extra_seconds=0):
    store, sid = backend.store, session['id']
    resource = store.lease_status(sid)['resource_id']
    from .sessions import LEASE_SECONDS, now
    return store.acquire_lease(resource, principal, 'terminal', now(LEASE_SECONDS + extra_seconds))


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


def _start_reason(who, path, headers, body):
    key = header(headers, 'Idempotency-Key')
    if not isinstance(key, str) or not key:
        raise APIError(400, 'INVALID_REQUEST')
    value = json.dumps([who['principal'], path, key, body], sort_keys=True,
                       ensure_ascii=False, separators=(',', ':')).encode('utf-8', 'surrogatepass')
    return 'anpai-dispatch:' + hashlib.sha256(value).hexdigest()


def _digest_matches(digest, value):
    return (isinstance(digest, dict) and digest.get('length') == len(value)
            and digest.get('sha256') == hashlib.sha256(value.encode('utf-8', 'surrogatepass')).hexdigest())


def _tagged_start(backend, task, reason):
    """Return None when the controller cannot prove whether a start exists."""
    if not reason or not task.get('graph_ref'):
        return False
    try:
        root = graph_dispatch._project_root(backend, task['graph_ref'])
        node = graph_dispatch._controller(root, 'read-node', task['graph_ref']['node'])['node']
        return (node['status'] == 'running' and bool(node['status_history'])
                and node['status_history'][-1]['event_type'] == 'node_started'
                and _digest_matches(node['status_history'][-1].get('reason_digest'), reason))
    except (APIError, StoreError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return None


def _reconcile_graph(backend, task, executor, model, reason, node, receipts, *, allow_handoff_recovery=True):
    """Reuse a provably linked start or a failed formal handoff under the writer lock."""
    history = node['status_history']
    starts = [event for event in history if event['event_type'] == 'node_started']
    if starts and not backend.dispatch_ledger.has_unlinked_graph_runs(task['graph_ref']):
        start, latest = starts[-1], history[-1]
        actor = start.get('actor') or {}
        attempt = start.get('attempt')
        if (type(attempt) is int and attempt > 0 and actor.get('id') == executor
                and actor.get('model') == model and isinstance(start.get('event_id'), str)):
            receipt = {**task['graph_ref'], 'attempt': attempt, 'event_id': start['event_id']}
            linked = [item for item in receipts if item.get('event_id') == start['event_id']]
            if (latest['event_id'] == start['event_id'] and not linked
                    and reason and _digest_matches(start.get('reason_digest'), reason)):
                return receipt
            if (allow_handoff_recovery and latest['event_type'] == 'verification_failed'
                    and latest.get('attempt') == attempt
                    and (latest.get('actor') or {}).get('id') == executor and linked
                    and receipts[-1] == linked[-1]
                    and not any(item.get('failure_event_id') == latest['event_id'] for item in receipts)):
                previous = backend.store.get_run(linked[-1]['run_id'])
                mid = graph_handoff.handoff_id(backend, previous['id'])
                turn = backend.store.get_turn(previous['id'])
                if (previous['task_id'] == task['id'] and previous['executor'] == executor
                        and previous['status'] == 'done' and turn['state'] == 'succeeded' and mid
                        and backend.dispatch_ledger.graph_handoff_claimed(previous['id'], mid)
                        and _digest_matches(latest.get('reason_digest'), mid)):
                    return {**receipt, 'failure_event_id': latest['event_id']}
    raise DispatchBlocked('admission', 'GRAPH_START_UNCONFIRMED',
                          'Graph 已开工，但无法确认与本次派工的关联。',
                          '请核对控制器事件和原派工记录，确认旧执行已停稳后处理。')


class _StartedUnconfirmed(Exception):
    def __init__(self, timed_out=False):
        self.timed_out = timed_out


def _commit(backend, who, body, selected=None, fresh_session=False, previous_run=None, *,
            choice=None, launch_brief='', prepared_sid=None, role_context=None, expected_graph=None,
            start_reason=None, advice=None):
    prepared = []
    try:
        value = _commit_impl(backend, who, body, selected, fresh_session, previous_run,
                            choice=choice, launch_brief=launch_brief, prepared_sid=prepared_sid,
                            role_context=role_context, prepared=prepared, expected_graph=expected_graph,
                            start_reason=start_reason, advice=advice)
        if advice:
            advice.selected(value['run'])
        return value
    except Exception:
        if prepared:
            _discard_prepared(backend, prepared[0])
        raise


def _commit_impl(backend, who, body, selected, fresh_session, previous_run, *,
                 choice, launch_brief, prepared_sid, role_context, prepared, expected_graph, start_reason, advice):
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
    if selected is None:
        _settings, choice = _selection(backend, task, body['executor'], body=body)
        if not choice.candidates:
            raise APIError(409, 'CONFLICT')
        selected = choice.candidates[0]
    prepare_session = False
    replacement_of = None
    if not fresh_session and selected == body['executor']:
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
            # A restart marks even an unused prepared session unknown. A local
            # owner may replay the exact request only when the controller start
            # is linked to it and this session has never held a turn or Run.
            # Create a different session; never resume the unknown one.
            reusable_request = (session['state'] == 'unknown' and who['principal'] == backend.local_principal
                and who['session_id'] is None and body['bot_version'] == current['version']
                and task.get('graph_ref') is not None and start_reason
                and not backend.dispatch_ledger.graph_attempts(task['graph_ref'])
                and backend.dispatch_ledger.unused_input_resource(session['id'])
                and _tagged_start(backend, task, start_reason))
            if not reusable_request:
                raise APIError(409, 'CONFLICT')
            prepare_session = True
            replacement_of = session['id']
        if (body['bot_version'] == current['version'] and choice and choice.effort
                and spec['effort'] != specs[0]['effort']):
            resource = store.lease_status(session['id'])['resource_id']
            store.check_lease_available(resource, 'terminal')
            prepare_session = True
    else:
        bot = store.get_bot(selected)
        spec = dict(bot['definition']['executors'][0])
        if choice and choice.effort:
            spec['effort'] = next(k for k, v in EFFORTS.items() if v == choice.effort['effort'])
        require_executor(backend, spec)
        prepare_session = True
    if advice:
        advice.check(selected, spec['model'], final=True)
    if prepare_session:
        sid = prepared_sid or uuid.uuid4().hex
        prepared.append(sid)
        try:
            session = _new_session(backend, bot, spec, sid=sid)
            if replacement_of is not None:
                backend.dispatch_ledger.fence_unused_input_resource(replacement_of, session['id'])
        except APIError:
            if prepared_sid is None:
                raise
            raise DispatchBlocked('session', 'SESSION_UNAVAILABLE', '服务无法准备执行者会话。',
                                  '请检查执行者的连接器与工作目录设置。') from None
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
        graph_receipt, lease = None, None
        if task.get('graph_ref') is not None:
            if held:  # A test-held Run cannot satisfy Graph's start-before-Run rule.
                raise APIError(409, 'CONFLICT')
            # One writer transaction: local guards, lease, turn, Graph start.
            # create_run and create_turn repeat their authoritative guards.
            store.require_dispatch_executor(selected, session)
            backend.dispatch_ledger.check_workdir(task, session, _workspace(backend), workdirs, tracked_clis)
            backend.dispatch_ledger.check_turn_available(session['id'], run_id)
            deadline = time.monotonic() + graph_dispatch.CONTROLLER_TOTAL_BUDGET_SECONDS
            lease = _lease(backend, session, who['principal'], graph_dispatch.CONTROLLER_TOTAL_BUDGET_SECONDS)
            store.create_turn(run_id, session['id'])
            attempts = backend.dispatch_ledger.graph_attempts(task['graph_ref'])
            guards = expected_graph or {}
            graph_receipt = graph_dispatch.start(backend, task['graph_ref'], selected, spec['model'], attempts,
                deadline=deadline, start_reason=start_reason,
                reconcile=(lambda node, receipts: _reconcile_graph(
                    backend, task, selected, spec['model'], start_reason, node, receipts,
                    allow_handoff_recovery=expected_graph is None))
                    if start_reason else None, **guards)
            # Restore the normal handoff lease without replacing its id or fence.
            from .sessions import LEASE_SECONDS
            lease.update(store.renew_lease(lease['resource_id'], lease['lease_id'], lease['generation'],
                                           now(LEASE_SECONDS)))
        run = store.create_run(run_id, data, status='queued' if held == 'queued' else 'running',
                               principal=who['principal'], workspace=_workspace(backend),
                               workdirs=workdirs, tracked_clis=tracked_clis)
    except StoreError as exc:
        if str(exc).startswith(('TASK_RUN_ACTIVE：', 'WORKDIR_BUSY：', 'WORKDIR_UNCONFIRMED：')):
            raise APIError(409, exc.code, str(exc)) from None
        raise
    if graph_receipt is not None:
        backend.dispatch_ledger.link_graph_run(run_id, graph_receipt)
    if role_context is not None:
        role, revision = role_context
        backend.dispatch_ledger.link_role(run_id, role, revision, choice.owner_rules)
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
    if lease is None:
        lease = _lease(backend, session, who['principal'])
    handle = (lease['lease_id'], lease['generation'])
    text = (f"Task: {task['title']}\nTask-ID: {task['id']}\nRun-ID: {run_id}\n"
            f"Task-Revision: {task['revision']}\n请完成这件活并交回。\n")
    ref = save_text(backend, text, who['principal'])
    message = {'mid': 'dispatch-' + run_id, 'thread': task['id'], 'to': selected,
               'kind': 'dispatch', 'body_ref': ref}
    actor = (Actor.from_bot(store, who['bot_id'], who['session_id']) if who['bot_id']
             else Actor(who['principal'], 'owner'))
    if graph_receipt is None:
        store.create_turn(run_id, session['id'])
    backend.run_stops.record_input(run_id, run_id, lease)
    receipt = Channel(store).deliver(message, actor=actor, session_id=session['id'], turn_id=run_id)
    snapshot = _artifact_snapshot(backend, session)
    turn = Turn(backend, set_state(store, session['id'], 'busy'), run_id, handle, receipt['message'],
                include_tool_results=True, artifact_callback=lambda: _artifact_text(snapshot),
                handoff_to=task['owner_bot'])
    live(backend)[run_id] = turn
    return {'run': run, 'turn': turn, 'text': launch_brief + text, 'lease': handle, 'acquired': True}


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
                    backend.run_stops.settled(run_id, 'unknown')
                    _release(backend, run_id, pending['lease'], pending['acquired'])
            except Exception:
                _LOG.error('Run %s could not be marked unknown', run_id)

    backend.spawn(watch, name='anpai-run-' + run_id[:8])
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
    if not acquired or backend.run_stops.release(run_id):
        return
    run = backend.store.get_run(run_id)
    resource = backend.store.lease_status(run['session_id'])['resource_id']
    try:
        backend.store.release_lease(resource, *handle)
    except StoreError:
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
            backend.run_stops.settled(run_id, turn['state'])
            _release(backend, run_id, handle, acquired)
        if backend.probe is not None:
            backend.probe.reached('run_finished')
        run = backend.store.get_run(run_id)
        if run['status'] == 'done' and turn['state'] == 'succeeded':
            graph_handoff.submit_finished(backend, run_id)
        if run['status'] == 'failed' and turn['state'] == 'failed':
            reason = _quota_failure(backend.store, run_id)
            if reason:
                _fallback(backend, run)
        return


def _fallback(backend, old):
    pending = []
    try:
        with trial(backend, old['task_id'], 'fallback', previous=old['id']) as advice, atomic(backend.store):
            _retry(backend, old, pending, advice)
    except DispatchBlocked:
        return
    if pending:
        _activate(backend, pending[0])


def _retry(backend, old, pending, advice):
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
    if task.get('graph_ref') is not None:
        # A new executor needs an explicit Graph attempt; never start it implicitly.
        return
    attempted = [row['executor'] for row in rows(backend.store, 'SELECT executor FROM runs WHERE task_id=?', task['id'])]
    context = old.get('dispatch_context')
    if not context:
        return
    principal = context['principal']
    who = {'principal': principal, 'bot_id': context['bot_id'],
           'session_id': principal.removeprefix('session:') if context['bot_id'] else None}
    role = backend.dispatch_ledger.role(old['id'])
    brief, role_context = '', None
    if role:
        try:
            active(backend, who)
            backend.store.require_task_supervisor(task, principal)
            name, choice, revision, brief = _choose_role(backend, task, who, {'role': role}, exhausted=attempted, advice=advice)
        except (APIError, StoreError):
            return
        role_context = (role, revision)
    else:
        while True:
            settings, choice = _selection(backend, task, old['executor'], exhausted=attempted, explicit=False)
            if not choice.candidates:
                return
            name = choice.candidates[0]
            if not advice:
                break
            try:
                advice.check(name, settings.executors[name]['model'], final=True)
                break
            except DispatchBlocked as exc:
                if exc.reason != 'HARD_BAN':
                    raise
                attempted.append(name)
    history = [{'stopped': True, 'state': 'failed', 'final_received': True,
                'reason': reason, 'handoff': False}]
    bot = backend.store.get_bot(name)
    spec = bot['definition']['executors'][0]
    if fallback(history, _policy_spec(spec, backend.probe) if role else settings.executors[name]) != 'next':
        return
    if executor_error(backend, spec):
        return
    body = {'task_id': task['id'], 'executor': name, 'model': spec['model'], 'effort': spec['effort'],
            'session_id': old['session_id'], 'bot_version': bot['version'], 'task_revision': task['revision']}
    def commit():
        value = _commit(backend, who, body, selected=name, fresh_session=True, previous_run=old['id'],
                        choice=choice if role else None, launch_brief=brief, role_context=role_context, advice=advice)
        pending.append(value)
        return 201, value['run']

    backend.store.execute_idempotent(INTERNAL, 'INTERNAL', '/dispatch/fallback/' + old['id'], 'once', body, commit)


def create(backend, params, query, body, headers):
    validate('RunInput', body)
    who = None
    pending = []
    try:
        who = identity(backend, headers, write=True)
        with atomic(backend.store):
            _authorize_reasons(backend, who, body)
        reason = _start_reason(who, '/v1/runs', headers, body)
        def commit():
            value = _commit(backend, who, body, start_reason=reason, advice=advice)
            pending.append(value)
            return 201, value['run']
        request = {**body, **{key: redact(body[key], secrets=backend.intake.files.secrets)
                              for key in REASONS if key in body}}
        with trial(backend, body['task_id'], 'explicit', pinned=body['executor']) as advice:
            result = once(backend, who, 'POST', '/v1/runs', headers, request, commit)
    except PolicyError as exc:
        raise APIError(409, 'CONFLICT', redact(str(exc), secrets=backend.intake.files.secrets)) from None
    except APIError as exc:
        if exc.code == 'FORBIDDEN' and any(key in body for key in REASONS):
            _audit_denial(backend, who, body, headers)
        raise
    if pending:
        _activate(backend, pending[0])
    elif result[0] == 201:
        run = backend.store.get_run(result[1]['id'])
        if run['status'] == 'done':
            graph_handoff.recover_finished(backend, run['id'])
    return result


class DispatchBlocked(APIError):
    def __init__(self, stage, reason, summary, next_action):
        super().__init__(409, 'CONFLICT', summary)
        self.stage, self.reason, self.next_action = stage, reason, next_action


def _role_policy(backend, task, role):
    config = backend.dispatch_ledger.rules()
    bots, executors = _candidates(backend, task, None, role=True)
    if config['revision'] == 0:
        defaults = [name for name, bot in bots.items() if bot['definition']['type'] == role
                    or (bot['definition']['type'] == 'worker' and role in ('code', 'lookup'))
                    or (bot['definition']['type'] == 'reviewer' and role == 'review')]
        config = {**config, 'roles': {role: {'primary': defaults}}}
    return config['revision'], dispatch_rules.settings(config, executors, allow_unavailable=True), bots


def _choose_role(backend, task, who, request, *, exhausted=(), advice=None):
    role = request['role']
    revision, settings, bots = _role_policy(backend, task, role)
    routing = settings.bots.get(role)
    at = getattr(backend.probe, 'policy_at', None) or datetime.now(timezone.utc)
    quota = getattr(backend.probe, 'dispatch_quota', None)
    excluded = set(exhausted)
    candidate_block = None
    best = None
    roster_checked = False
    if advice:
        advice.verify(revision, bots)
    order = list(advice.ranked) if advice and advice.active else []

    # Read ordering first. An unavailable connector, unusable studio/brief, or
    # quota failure disqualifies just this candidate and preserves that order.
    if routing:
        while True:
            try:
                choice = select(settings, routing, at=at, exhausted=excluded, quota=quota,
                                override_reason=request.get('override_reason'), effort_reason=request.get('effort_reason'))
            except CandidateQuotaError as exc:
                candidate_block = DispatchBlocked('admission', 'QUOTA_UNAVAILABLE', '无法确认所需额度。',
                                                  '请核实模型额度或调整分工表后重新派工。')
                excluded.add(exc.executor)
                continue
            if order and not roster_checked and choice.candidates and not set(order).issubset(choice.candidates):
                advice.discard('ineligible_candidate')
                order = []
            if not choice.candidates:
                break
            roster_checked = True
            bot_id = choice.candidates[0]
            bot, spec = bots[bot_id], settings.executors[bot_id]
            excluded.add(bot_id)
            try:
                if executor_error(backend, spec):
                    raise DispatchBlocked('session', 'CONNECTOR_NOT_CONFIGURED', '执行者的连接器不可用。',
                                          '请检查执行者的连接器设置，或选择可用岗位。')
                _check_studio(backend, who, bot, spec)
                brief = briefs.registered(backend, bot, bot['definition'], bot['version'], spec['cli'])
            except DispatchBlocked as exc:
                candidate_block = exc
                continue
            except APIError as exc:
                candidate_block = DispatchBlocked('session', 'BRIEF_UNAVAILABLE', exc.message,
                                                 '请检查执行者的岗位说明并保存 Bot 设置。')
                continue
            if advice:
                try:
                    advice.check(bot_id, spec['model'])
                except DispatchBlocked as exc:
                    candidate_block = exc
                    continue
            candidate = (bot_id, choice, revision, brief)
            if best is None:
                best = candidate
                if advice and advice.safe(bot_id):
                    advice.audit['legacy_choice'] = bot_id
            if not order:
                return candidate
            # Each iteration evaluates quota and effort for its own head.
            # Keep scanning only while a higher-ranked employee could qualify.
            if bot_id in order:
                best = candidate
                order = order[:order.index(bot_id)]
                if not order:
                    return candidate
    if best:
        return best
    if advice and advice.gap:
        raise DispatchBlocked('selection', 'UNREGISTERED_MODEL', advice.gap, '请登记该岗位的执行者。')
    if candidate_block:
        raise candidate_block
    raise DispatchBlocked('selection', 'NO_ELIGIBLE_EXECUTOR', '没有可派出的合格执行者。',
                          '请登记该岗位的执行者，或检查分工表及禁用规则。')


def _check_studio(backend, who, bot, executor):
    studio = bot['definition']['studio']
    try:
        if not briefs.valid_path(studio):
            raise ValueError
        root = briefs.workspace(backend, executor['cli'])
        target = (root / studio).resolve(strict=True)
        if not target.is_relative_to(root) or not target.is_dir():
            raise ValueError
        if who['session_id']:
            supervisor = backend.store.get_session(who['session_id'])
            supervisor_dir = (briefs.workspace(backend, supervisor['cli']) / supervisor['workdir']).resolve()
            if supervisor_dir.is_relative_to(target):
                raise ValueError
    except (OSError, ValueError, RuntimeError):
        raise DispatchBlocked('session', 'WORKDIR_UNCONFIRMED', '执行者缺少可用的独立工作目录。',
                              '请在执行者的 Bot 设置中登记独立工作目录。') from None


def _record_block(backend, task, request, exc, advice=None):
    stage = 'admission'
    request_id = advice.audit['request_id'] if advice else uuid.uuid4().hex
    if isinstance(exc, DispatchBlocked):
        stage, reason, summary, next_action = exc.stage, exc.reason, exc.message, exc.next_action
    elif isinstance(exc, graph_dispatch.ControllerTimeout):
        reason, summary = exc.code, exc.message
        next_action = '请先检查 Graph 节点是否已开工，再决定如何处理。'
    else:
        # Only known server-owned reason codes enter the report. Connector and
        # database error strings may contain runtime paths or credentials.
        reason = next((code for code in ('TASK_RUN_ACTIVE', 'WORKDIR_BUSY', 'WORKDIR_UNCONFIRMED')
                       if str(exc).startswith(code + '：')), exc.code)
        summary, next_action = {
            'TASK_RUN_ACTIVE': ('任务已有未结 Run。', '请先检查已有 Run 的状态及停稳证据。'),
            'WORKDIR_BUSY': ('执行者目录被未结束的任务占用。', '请等已有 Run 停稳后重试。'),
            'WORKDIR_UNCONFIRMED': ('无法确认执行者目录。', '请检查 Bot 的工作目录设置。'),
        }.get(reason, ('服务未能受理派工。', '请核对任务修订、会话状态及执行者设置后重试。'))
    report = {'id': uuid.uuid4().hex, 'task_id': task['id'], 'task_revision': request['task_revision'],
              'role': request['role'], 'stage': stage, 'reason_code': reason, 'summary': summary,
              'next_action': next_action, 'evidence_refs': [], 'created_at': now(), 'request_id': request_id}
    backend.dispatch_ledger.record_block(report)
    return 409, {'error': {'code': 'CONFLICT', 'message': summary, 'request_id': request_id}}


def _discard_prepared(backend, sid):
    # start prepares a connector session but never sends input. The savepoint
    # rolls back its ledger state. Discard the corresponding process-local setup.
    for driver in backend.connectors.values():
        sessions = getattr(driver, 'sessions', None)
        if isinstance(sessions, dict):
            sessions.pop(sid, None)


def _role_request_problem(body):
    """Name the first invalid field of a role dispatch; never echo a submitted value or key."""
    if not isinstance(body, dict):
        return '请求体必须是 JSON 对象。'
    if body.keys() - {'task_revision', 'role', *REASONS}:
        return '含未定义的字段，只允许：task_revision、role、override_reason、effort_reason。'
    if 'task_revision' not in body:
        return '缺少必填字段：task_revision。'
    if type(body['task_revision']) is not int or not 0 < body['task_revision'] <= 2**63 - 1:
        return 'task_revision 应为不小于 1 的整数（任务当前的 revision）。'
    if 'role' not in body:
        return '缺少必填字段：role。'
    if not isinstance(body['role'], str) or not dispatch_rules.ROLE.fullmatch(body['role']):
        return 'role 应为有效岗位名（字母、数字、_ . -，以字母或数字开头，最长 64 位）；可用岗位见 status 的 dispatch_roles。'
    for key in REASONS:
        if key in body and (not isinstance(body[key], str) or not 0 < len(body[key].strip()) <= 2048):
            return f'{key} 应为 1–2048 个字符的非空白字符串。'
    return None


def create_for_role(backend, params, query, body, headers):
    problem = _role_request_problem(body)
    if problem:
        raise APIError(400, 'INVALID_REQUEST', problem)
    who = identity(backend, headers, write=True)
    if who['session_id'] is None:
        raise APIError(403, 'FORBIDDEN')
    store, task_id = backend.store, params['id']
    pending, admitted = [], []
    reason = _start_reason(who, '/v1/tasks/' + task_id + '/dispatch', headers, body)

    def commit():
        task = store.get_task(task_id)
        store.require_task_supervisor(task, who['principal'])
        _authorize_reasons(backend, who, body)
        admitted.append(True)
        sid = uuid.uuid4().hex
        try:
            with backend.dispatch_ledger.admission():
                if body['task_revision'] != task['revision'] or task['state'] in ('done', 'dropped'):
                    raise DispatchBlocked('admission', 'TASK_REVISION_CONFLICT', '任务修订或状态已变更。',
                                          '请读取最新任务修订和状态，再用新请求派工。')
                store._check_task_run_available(task_id)
                selected, choice, revision, brief = _choose_role(backend, task, who, body, advice=advice)
                value = _commit(backend, who, {'task_id': task_id, **body},
                                selected=selected, fresh_session=True, choice=choice,
                                launch_brief=brief, prepared_sid=sid, role_context=(body['role'], revision),
                                start_reason=reason, advice=advice)
        except (APIError, StoreError, ChannelError) as exc:
            _discard_prepared(backend, sid)
            if exc.code == 'FORBIDDEN':
                raise
            tagged = _tagged_start(backend, task, reason)
            if isinstance(exc, graph_dispatch.ControllerTimeout) or tagged is not False:
                raise _StartedUnconfirmed(isinstance(exc, graph_dispatch.ControllerTimeout)) from None
            return _record_block(backend, task, body, exc, advice)
        pending.append(value)
        return 201, {'run': value['run']}

    try:
        with trial(backend, task_id, body['role']) as advice:
            result = once(backend, who, 'POST', '/v1/tasks/' + task_id + '/dispatch', headers, body, commit)
    except Exception as exc:
        if pending:
            turn = pending[0]['turn'] if not pending[0].get('held') else None
            if turn:
                live(backend).pop(turn.id, None)
            _discard_prepared(backend, pending[0]['run']['session_id'])
        task = store.get_task(task_id)
        if isinstance(exc, _StartedUnconfirmed) or (admitted and _tagged_start(backend, task, reason)):
            summary = ('Graph 控制器调用超时，开工结果未确认。'
                       if isinstance(exc, _StartedUnconfirmed) and exc.timed_out
                       else 'Graph 开工结果未确认，本地派工尚未完成。')
            blocked = DispatchBlocked('admission', 'GRAPH_START_UNCONFIRMED',
                                      summary,
                                      '请用原请求重试；若仍受阻，请核对控制器事件。')
            report = _record_block(backend, task, body, blocked)
            if isinstance(exc, _StartedUnconfirmed):
                return report
        raise
    if pending:
        _activate(backend, pending[0])
    elif result[0] == 201:
        run = store.get_run(result[1]['run']['id'])
        if run['status'] == 'done':
            graph_handoff.submit_finished(backend, run['id'])
    return result


def blocks(backend, params, query, body, headers):
    who = identity(backend, headers)
    after, limit, _ = pagination(query, who)
    task_id = params['id']
    with atomic(backend.store):
        task = backend.store.get_task(task_id)
        backend.store.require_task_supervisor(task, who['principal'])
        return 200, backend.dispatch_ledger.blocks(task_id, query.get('request_id'), after, limit)


OPERATIONS = {'post_task_dispatch': create_for_role, 'get_task_dispatch_blocks': blocks}
