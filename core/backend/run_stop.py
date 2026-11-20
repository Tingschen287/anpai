"""Owner-only cancellation of an exact Run using a service-owned input fence."""
import hashlib
from contextlib import nullcontext

from core.api.events import APIError
from core.store import StoreError

from .registry import caller
from .sessions import LEASE_SECONDS, InterruptContext, dispatch, live, now

OPERATION = 'post_run_interrupt'


class RunInterrupt(InterruptContext):
    require_interrupt_delivery = True

    def __init__(self, turn, lease, attempt_id):
        super().__init__(turn, (lease['lease_id'], lease['generation']), lease['principal'])
        self.attempt_id = attempt_id

    def interrupt_refused(self, reason):
        self.backend.run_stops.refused(self.id, self.attempt_id, reason)


def interrupt(backend, params, query, body, headers):
    principal = caller(headers)
    if not isinstance(body, dict) or not body.keys() <= {'turn_id', 'proof'}:
        raise APIError(400, 'INVALID_REQUEST')
    turn_id, proof = body.get('turn_id'), body.get('proof')
    if not isinstance(turn_id, str) or not 0 < len(turn_id) <= 128:
        raise APIError(400, 'INVALID_REQUEST')
    authority = backend.proof_authority
    if not isinstance(proof, str) or len(proof) != 64 or authority is None:
        raise APIError(403, 'HUMAN_PROOF_REQUIRED')
    key = headers.get('Idempotency-Key')
    if not key:
        raise APIError(400, 'INVALID_REQUEST')

    run_id = params['id']
    attempt_id = hashlib.sha256(key.encode()).hexdigest()
    ledger = backend.run_stops
    turn = live(backend).get(run_id) if turn_id == run_id else None
    control = None

    def commit():
        nonlocal control
        store = backend.store
        run = store.get_run(run_id)
        if turn_id != run_id:
            raise APIError(409, 'CONFLICT')
        target = store.get_turn(turn_id)
        if target['session_id'] != run['session_id']:
            raise APIError(409, 'CONFLICT')
        authority.consume_run_interrupt(proof, principal, run_id, turn_id)
        requested_at = now()

        def deny(code, reason):
            ledger.denial(run_id, turn_id, attempt_id, principal, requested_at, reason)
            return 409, {'code': code, 'reason': reason}

        if run['status'] != 'running' or target['state'] != 'running':
            return deny('CONFLICT', 'RUN_OR_TURN_NOT_RUNNING')
        source = ledger.provenance(run_id)
        if source is None:
            return deny('TURN_STOP_UNCONFIRMED', 'LEASE_ORIGIN_UNKNOWN')
        if turn is None or live(backend).get(turn_id) is not turn:
            return deny('TURN_STOP_UNCONFIRMED', 'LIVE_TURN_UNAVAILABLE')
        if (turn.session['id'] != run['session_id'] or source['turn_id'] != turn_id
                or source['owner_principal'] != turn.principal or source['generation'] != turn.handle[1]
                or source['resource_id'] != store.lease_status(run['session_id'])['resource_id']):
            return deny('TURN_STOP_UNCONFIRMED', 'LEASE_LINEAGE_MISMATCH')
        try:
            lease = ledger.claim(source, attempt_id, principal, requested_at, now(LEASE_SECONDS))
        except StoreError as exc:
            if str(exc) not in ('STOP_ALREADY_CLAIMED', 'LEASE_LINEAGE_MISMATCH'):
                raise
            return deny(exc.code, str(exc))
        control = RunInterrupt(turn, lease, attempt_id)
        return 201, {'run_id': run_id, 'turn_id': turn_id, 'state': 'cancel_pending'}

    # Lock order matches the connector paths: Turn, then the ledger. The
    # durable claim and receipt commit before the connector can get a signal.
    with turn.lock if turn is not None else nullcontext():
        status, result, fresh = backend.once(OPERATION, params, headers, body, commit)
        if status != 201:
            raise APIError(status, result['code'], result['reason'])
        if fresh:
            dispatch(backend, control, 'interrupt')
        attempt = ledger.attempt(run_id, attempt_id)
        if attempt['outcome'] == 'refused':
            raise APIError(409, 'CONFLICT', attempt['reason'])
        return status, result


OPERATIONS = {OPERATION: interrupt}
