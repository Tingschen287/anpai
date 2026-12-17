"""Single-use proof receipts backed by Store's transactional idempotency ledger."""
import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timezone

from core.store import StoreError
from core.store.inbox import owner_recovery
from core.store.owner_reviews import hand_back, valid_input as valid_owner_review
from core.store.run_resolution import is_signed_owner, valid_input


class ProofError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class _Missing(Exception):
    pass


def _stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace('+00:00', 'Z')


def _digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


class ProofAuthority:
    """The principal is configured by the trusted service, never by a client."""

    def __init__(self, store, principal, key, *, clock=time.time, ttl=60):
        if not principal or len(key) < 32 or not 0 < ttl <= 60:
            raise ValueError('invalid proof authority configuration')
        self.store, self.principal, self.key = store, principal, key
        self.clock, self.ttl = clock, ttl

    def _receipt(self, kind, key, request, operation):
        return self.store.execute_idempotent(
            self.principal, 'INTERNAL', '/human-proof/' + kind, key, request, operation)

    def _lookup(self, kind, key, request):
        def absent():
            raise _Missing()
        try:
            return self._receipt(kind, key, request, absent)[1]
        except (StoreError, _Missing):
            raise ProofError('FORBIDDEN') from None

    def issue(self, peer, request_id, decision_id, answer):
        if (not isinstance(decision_id, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}', decision_id) or
                not isinstance(answer, str) or not answer):
            raise ProofError('INVALID_REQUEST')

        def check():
            try:
                decision = self.store.get_decision(decision_id)
            except StoreError:
                raise ProofError('FORBIDDEN') from None
            if decision['state'] != 'open':
                raise ProofError('CONFLICT')
            if answer not in decision['options']:
                raise ProofError('INVALID_REQUEST')
        return self._issue(peer, request_id, [decision_id, _digest(answer)],
                           self._decision_binding(self.principal, decision_id, answer), check)

    def issue_resume(self, peer, request_id, session_id, lease_id, generation):
        """Resume proof: bound to the old session and the lease handle the owner holds now."""
        if (not isinstance(session_id, str) or not session_id or not isinstance(lease_id, str) or not lease_id or
                type(generation) is not int or generation < 1):
            raise ProofError('INVALID_REQUEST')

        def check():
            try:
                session = self.store.get_session(session_id)
                lease = self.store.lease_status(session_id, lease_id=lease_id, generation=generation)
            except StoreError:
                raise ProofError('FORBIDDEN') from None
            if session['state'] not in ('unknown', 'ended') or not session['cli_session_id'] or not lease['can_write']:
                raise ProofError('CONFLICT')
        return self._issue(peer, request_id, ['resume', session_id, lease_id, generation],
                           self._resume_binding(self.principal, session_id, lease_id, generation), check)

    def issue_run_interrupt(self, peer, request_id, run_id, turn_id):
        if any(not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', value)
               for value in (run_id, turn_id)):
            raise ProofError('INVALID_REQUEST')

        def check():
            try:
                run, turn = self.store.get_run(run_id), self.store.get_turn(turn_id)
            except StoreError:
                raise ProofError('FORBIDDEN') from None
            if (run_id != turn_id or run['session_id'] != turn['session_id']
                    or run['status'] != 'running' or turn['state'] != 'running'):
                raise ProofError('CONFLICT')

        return self._issue(peer, request_id, ['run-interrupt', run_id, turn_id],
                           self._run_interrupt_binding(run_id, turn_id), check)

    def _run_interrupt_binding(self, run_id, turn_id):
        return {'principal': self.principal, 'interrupt_run_id': run_id, 'interrupt_turn_id': turn_id}

    def consume_run_interrupt(self, proof, principal, run_id, turn_id):
        self._consume(proof, principal, self._run_interrupt_binding(run_id, turn_id), lambda: (200, {}))

    def issue_inbox_resume(self, peer, request_id, bot_id, recovery_id, service_generation):
        fields = (bot_id, recovery_id, service_generation)
        if any(not isinstance(field, str) or not field or len(field) > 128 for field in fields):
            raise ProofError('INVALID_REQUEST')
        binding = self._inbox_binding(*fields)

        def check():
            if owner_recovery(self.store, self.principal, bot_id) != (recovery_id, service_generation, 'pending'):
                raise ProofError('CONFLICT')

        return self._issue(peer, request_id, ['inbox-resume', *fields], binding, check)

    def issue_run_resolution(self, peer, request_id, run_id, view_id, choice, note):
        if not valid_input(run_id, view_id, choice, note):
            raise ProofError('INVALID_REQUEST')
        binding = self._resolution_binding(run_id, view_id, choice, note)

        def check():
            if not is_signed_owner(self.store, self.principal):
                raise ProofError('FORBIDDEN')
            try:
                run = self.store.get_run(run_id)
            except StoreError:
                raise ProofError('FORBIDDEN') from None
            if run['status'] != 'unknown':
                raise ProofError('CONFLICT')

        return self._issue(peer, request_id, ['run-resolution', run_id, view_id, choice, binding['note_hash']],
                           binding, check)

    def issue_owner_review(self, peer, request_id, task_id, revision, verdict, reason, run_watermark):
        """Owner acceptance proof: bound to the task, its revision, the hand-back the window confirmed,
        the verdict and the exact reason. A newer hand-back never inherits an older proof."""
        if not valid_owner_review(task_id, revision, verdict, reason, run_watermark):
            raise ProofError('INVALID_REQUEST')
        binding = self._owner_review_binding(task_id, revision, verdict, reason, run_watermark)

        def check():
            if not is_signed_owner(self.store, self.principal):
                raise ProofError('FORBIDDEN')
            try:
                current = hand_back(self.store, task_id)
            except StoreError:
                raise ProofError('FORBIDDEN') from None
            if current != (revision, run_watermark):
                raise ProofError('CONFLICT')

        return self._issue(peer, request_id,
                           ['owner-review', task_id, revision, verdict, run_watermark, binding['reason_hash']],
                           binding, check)

    def _owner_review_binding(self, task_id, revision, verdict, reason, run_watermark):
        return {'principal': self.principal, 'review_task_id': task_id, 'review_revision': revision,
                'verdict': verdict, 'reason_hash': _digest(reason), 'review_run_watermark': run_watermark}

    def consume_owner_review(self, proof, task_id, revision, verdict, reason, run_watermark, operation):
        binding = self._owner_review_binding(task_id, revision, verdict, reason, run_watermark)
        return self._consume(proof, self.principal, binding, operation)

    def _resolution_binding(self, run_id, view_id, choice, note):
        return {'principal': self.principal, 'resolution_run_id': run_id, 'view_id': view_id,
                'choice': choice, 'note_hash': _digest(note)}

    def consume_run_resolution(self, proof, run_id, view_id, choice, note, operation):
        binding = self._resolution_binding(run_id, view_id, choice, note)
        return self._consume(proof, self.principal, binding, operation)

    def _inbox_binding(self, bot_id, recovery_id, service_generation):
        return {'principal': self.principal, 'inbox_bot_id': bot_id, 'recovery_id': recovery_id,
                'service_generation': service_generation}

    def consume_inbox_resume(self, proof, recovery):
        binding = self._inbox_binding(recovery['recipient_bot_id'], recovery['id'], recovery['service_generation'])
        self._consume(proof, self.principal, binding, lambda: (200, {}))

    @staticmethod
    def _decision_binding(principal, decision_id, answer):
        return {'principal': principal, 'decision_id': decision_id, 'answer_hash': _digest(answer)}

    @staticmethod
    def _resume_binding(principal, session_id, lease_id, generation):
        return {'principal': principal, 'resume_session_id': session_id, 'lease_id': lease_id, 'generation': generation}

    def _issue(self, peer, request_id, subject, binding, check):
        """Same retry, expiry and consumption rules for every proof kind."""
        if (not isinstance(peer, bytes) or not peer or
                not isinstance(request_id, str) or not re.fullmatch('[a-f0-9]{32}', request_id)):
            raise ProofError('INVALID_REQUEST')
        peer_hash = hashlib.sha256(peer).hexdigest()
        material = json.dumps([self.principal, peer_hash, request_id, *subject],
                              separators=(',', ':'), ensure_ascii=True).encode()
        proof = hmac.new(self.key, material, hashlib.sha256).hexdigest()
        proof_hash = _digest(proof)

        def create():
            check()
            now = self.clock()
            receipt = {'issued_at': now, 'expires_at': now + self.ttl}
            self._receipt('issued', proof_hash, binding, lambda: (201, receipt))
            return 201, receipt

        try:
            _, receipt = self._receipt('requests/' + peer_hash, request_id, binding, create)
        except StoreError as exc:
            raise ProofError('CONFLICT' if exc.code == 'IDEMPOTENCY_CONFLICT' else 'UNAVAILABLE') from None
        if not receipt['issued_at'] <= self.clock() < receipt['expires_at']:
            raise ProofError('CONFLICT')
        check()
        try:
            self._lookup('consumed', proof_hash, {})
        except ProofError:
            pass
        else:
            raise ProofError('CONFLICT')
        return {'type': 'issued', 'request_id': request_id, 'proof': proof,
                'expires_at': _stamp(receipt['expires_at'])}

    def consume(self, proof, principal, decision_id, answer, operation):
        """Run inside the answer's Store transaction; operation and consumption commit together."""
        return self._consume(proof, principal, self._decision_binding(principal, decision_id, answer), operation)

    def consume_resume(self, proof, principal, session_id, lease_id, generation):
        """Called by the resume handler inside its ledger transaction; returns the owner id that
        resolves the unknown turns. The new session commits with the consumption or not at all."""
        self._consume(proof, principal, self._resume_binding(principal, session_id, lease_id, generation),
                      lambda: (201, {}))
        return self.principal

    def _consume(self, proof, principal, binding, operation):
        if not isinstance(proof, str) or not re.fullmatch('[a-f0-9]{64}', proof):
            raise ProofError('FORBIDDEN')
        proof_hash = _digest(proof)
        if principal != self.principal:
            raise ProofError('FORBIDDEN')
        receipt = self._lookup('issued', proof_hash, binding)
        if not receipt['issued_at'] <= self.clock() < receipt['expires_at']:
            raise ProofError('FORBIDDEN')
        executed = False

        def consume_once():
            nonlocal executed
            executed = True
            status, result = operation()
            return status, result

        result = self._receipt('consumed', proof_hash, {}, consume_once)
        if not executed:
            raise ProofError('FORBIDDEN')
        return result
