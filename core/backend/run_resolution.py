"""Read the exact Run evidence and settle it only on a verified owner's confirmation."""
import hashlib
import json
import re
import uuid

from core.api import APIError
from core.store.run_resolution import CHOICES, is_signed_owner, valid_input

from .events import atomic, rows
from .redact import redact
from .scorecard import _artifacts
from .sessions import PROCESS_AUDIT, load_text, now
from .tasks import header


def _owner(backend, headers):
    proof = backend.proof_authority
    if (header(headers, 'X-Anpai-Session') is not None or header(headers, 'Origin') is not None
            or proof is None or proof.principal != backend.local_principal
            or not is_signed_owner(backend.store, proof.principal)):
        raise APIError(403, 'HUMAN_PROOF_REQUIRED')
    return proof


def _read_ref(backend, ref):
    try:
        return load_text(backend, ref)
    except (APIError, OSError, ValueError):
        return None


def _stop_payload(backend, ref):
    try:
        value = json.loads(_read_ref(backend, ref))
        return value if isinstance(value, dict) else None
    except (TypeError, ValueError):
        return None


def _private_root(pid, snapshot):
    for item in snapshot or ():
        if (type(pid) is int and pid > 1 and isinstance(item, dict)
                and item.get('pid') == item.get('pgid') == item.get('session') == pid
                and isinstance(item.get('started'), list) and item['started']):
            return item
    return None


def _process_projection(backend, run_id, turn, session, observation):
    store = backend.store
    audit = rows(store, 'SELECT response,created_at FROM idempotency '
                 'WHERE principal=? AND method=? AND path=? AND key=?', *PROCESS_AUDIT, run_id)
    processes = {'main': None, 'descendants': [], 'returncode': None, 'observed_at': None, 'source': None,
                 'gap': 'PROCESS_IDENTITY_UNAVAILABLE'}
    if audit:
        processes.update(main=json.loads(audit[0]['response']), observed_at=audit[0]['created_at'],
                         source='startup_process_identity', gap='DESCENDANT_AND_SESSION_STOP_UNCONFIRMED')
    receipts = rows(store, 'SELECT kind,evidence_ref FROM turn_stop_evidence WHERE turn_id=?', run_id)
    candidates = [(row['kind'], json.loads(row['evidence_ref']), False) for row in receipts]
    if observation:
        candidates.append(('process_observation', observation, True))

    refs, verified = [], False
    for kind, ref, inspected in candidates:
        payload = _stop_payload(backend, ref)
        refs.append({'kind': kind, 'ref': ref, 'readable': payload is not None})
        if payload is None:
            if not verified:
                processes['gap'] = 'STOP_EVIDENCE_UNREADABLE'
            continue
        if payload.get('started') is False and turn and not audit and not observation:
            verified = True
            processes.update(source=kind, gap=None, observed_at=turn['started_at'])
            continue
        snapshot = payload.get('process_snapshot')
        root = _private_root(payload.get('pid'), snapshot)
        if (inspected or root) and not verified:
            processes.update(main=root or processes['main'],
                             descendants=[item for item in snapshot or () if item != root],
                             returncode=payload.get('returncode'),
                             observed_at=payload.get('observed_at') or processes['observed_at'],
                             source='connector_stop_inspection' if inspected else kind,
                             gap=payload.get('gap') or 'DESCENDANT_AND_SESSION_STOP_UNCONFIRMED')
        trusted_stop = (root and session['cli_session_id'] and payload.get('process_group_stopped') is True
                        and not payload.get('cleanup_error') and not payload.get('gap')
                        and (inspected or payload.get('interrupt_dispatched') is True))
        if trusted_stop:
            verified = True
            processes['gap'] = None
            if inspected:
                refs[-1]['kind'] = 'execution_stopped'

    if turn is None or turn['state'] in ('running', 'cancel_pending'):
        verified = False
        processes['gap'] = 'TURN_IN_PROGRESS_OR_UNKNOWN_ID'
    status = 'verified' if verified else 'insufficient' if refs or audit else 'missing'
    return status, processes, refs


def _handoff(backend, run):
    found = rows(backend.store, """SELECT m.mid,m.body_ref FROM messages m
        JOIN session_messages sm ON sm.mid=m.mid JOIN idempotency i ON i.key=m.mid
        WHERE m.kind='handoff' AND sm.session_id=? AND i.principal='@anpai-turns' AND i.method='INTERNAL'
          AND i.path='/messages/turn' AND json_extract(i.response,'$.turn_id')=? ORDER BY sm.seq DESC LIMIT 1""",
        run['session_id'], run['id'])
    if not found:
        return None
    row = found[0]
    ref = json.loads(row['body_ref'])
    return {'mid': row['mid'], 'ref': ref, 'readable': _read_ref(backend, ref) is not None}


def _errors(backend, run_id):
    codes = []
    for event in rows(backend.store, "SELECT seq,payload FROM turn_events "
                      "WHERE turn_id=? AND kind='error' ORDER BY seq DESC LIMIT 32", run_id):
        payload = json.loads(event['payload'])
        code = payload.get('code') if isinstance(payload, dict) else None
        if (not isinstance(code, str) or not re.fullmatch('[A-Za-z0-9_-]{1,96}', code)
                or code != redact(code, secrets=backend.intake.files.secrets)):
            code = 'ERROR_DETAIL_FILTERED'
        codes.append({'seq': event['seq'], 'code': code})
    return codes


def _view(backend, run_id):
    store = backend.store
    run = store.get_run(run_id)
    session = store.get_session(run['session_id'])
    existing = rows(store, 'SELECT id,session_id,state,started_at FROM session_turns WHERE id=? AND session_id=?',
                    run_id, session['id'])
    turn = existing[0] if existing else None
    ledger = backend.run_resolution
    evidence = ledger.evidence(run_id)
    stop, processes, refs = _process_projection(backend, run_id, turn, session, evidence.get('processes'))
    handoff = _handoff(backend, run)
    _, artifacts = _artifacts(backend, evidence.get('artifacts'))
    previous = ledger.latest(run_id)
    choices = list(CHOICES) if run['status'] == 'unknown' else []
    view = {'run': run, 'task_revision': run['task_revision'], 'workdir': session['workdir'],
            'session': {key: session[key] for key in ('id', 'cli', 'cli_session_id', 'state')},
            'turn': turn, 'processes': processes, 'stop_status': stop, 'evidence_refs': refs,
            'errors': _errors(backend, run_id), 'handoff_mid': handoff['mid'] if handoff else None,
            'handoff': handoff, 'artifacts': artifacts, 'choices': choices}
    material = json.dumps([view, previous['id'] if previous else None], sort_keys=True,
                          separators=(',', ':')).encode()
    return {**view, 'view_id': hashlib.sha256(material).hexdigest(), 'resolution': previous}


def get(backend, params, query, body, headers):
    _owner(backend, headers)
    with atomic(backend.store):
        return 200, _view(backend, params['id'])


def post(backend, params, query, body, headers):
    authority = _owner(backend, headers)
    run_id = params['id']
    if (not isinstance(body, dict) or body.keys() != {'view_id', 'choice', 'note', 'confirm', 'proof'}
            or body['confirm'] is not True
            or not valid_input(run_id, body['view_id'], body['choice'], body['note'])):
        raise APIError(400, 'INVALID_REQUEST')
    view_id, choice, note = (body[key] for key in ('view_id', 'choice', 'note'))

    def decide():
        view = _view(backend, run_id)
        if view['run']['status'] != 'unknown' or view['view_id'] != view_id:
            raise APIError(409, 'CONFLICT')

        def apply():
            # An ordinary handoff on an unknown Turn can contain partial output.
            handoff = view['handoff']
            verified_handoff = handoff and handoff['readable'] and view['turn']['state'] == 'succeeded'
            applied = 'unknown'
            if (view['stop_status'] == 'verified' and choice != 'keep_unknown'
                    and (choice == 'failed' or view['artifacts'] or verified_handoff)):
                applied = choice
            record = {'id': uuid.uuid4().hex, 'run_id': run_id, 'view_id': view_id, 'choice': choice,
                      'note': redact(note, secrets=backend.intake.files.secrets), 'decided_by': authority.principal,
                      'decided_at': now(), 'applied_status': applied, 'stop_status': view['stop_status']}
            evidence = {key: value for key, value in view.items() if key not in ('resolution', 'view_id')}
            # The receipt fields are columns; the remainder is exactly what the owner saw.
            evidence.pop('stop_status')
            backend.run_resolution.append(record, evidence)
            if applied != 'unknown':
                settled = backend.store.transition_run(run_id, applied)
                backend.inbox.ledger.outcome(settled)
            return 200, {'resolution_id': record['id'], **{k: record[k] for k in
                         ('run_id', 'choice', 'applied_status', 'stop_status', 'decided_at')}}

        return authority.consume_run_resolution(body['proof'], run_id, view_id, choice, note, apply)

    status, receipt, fresh = backend.once('post_run_resolution', params, headers, body, decide)
    if fresh and receipt['applied_status'] != 'unknown':
        backend.inbox.ready.set()
    return status, receipt


OPERATIONS = {'get_run_resolution': get, 'post_run_resolution': post}
