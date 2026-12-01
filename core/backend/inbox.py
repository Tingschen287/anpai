"""Inbox delivery in the recipient's original conversation, fenced by the live ledger."""
import json
import logging
import threading
import uuid

from core.api import APIError
from core.store import StoreError
from core.store.inbox import InboxLedger

from . import briefs, sessions
from .events import atomic, rows
from .tasks import header, identity, pagination


_LOG = logging.getLogger(__name__)


class Inbox:
    def __init__(self, backend):
        self.backend = backend
        self.store = backend.store
        self.ledger = InboxLedger(self.store)
        self.thread = None
        self.launches = set()
        self.lock = threading.Lock()
        self.ready = threading.Event()

    def start(self):
        if self.thread is not None:
            return
        self.ledger.recover(uuid.uuid4().hex)
        self.thread = threading.Thread(target=self._drain, name='anpai-inbox', daemon=True)
        self.thread.start()

    def close(self):
        self.ready.set()
        if self.thread:
            self.thread.join(timeout=5)
        with self.lock:
            launches = list(self.launches)
        for worker in launches:
            worker.join(timeout=1)

    def _drain(self):
        while not self.backend.closing.is_set():
            self.ready.wait(.15)  # A lease may become available without a local turn completing.
            self.ready.clear()
            if self.backend.closing.is_set():
                return
            try:
                for item in self.ledger.heads():
                    intent = self._reserve(item)
                    if intent:
                        worker = threading.Thread(target=self._launch, args=(item, intent),
                                                  name='anpai-inbox-launch', daemon=True)
                        with self.lock:
                            self.launches.add(worker)
                        worker.start()
            except Exception:
                _LOG.exception('Inbox queue scan failed')

    def _authorized(self, session):
        return (session['origin'] != 'event' and
                self.store.get_bot(session['bot_id'])['definition'].get('trust') == 'owner')

    def _reserve(self, item):
        with atomic(self.store):
            target = self.ledger.session(item['conversation_id'])
            if not self._authorized(target):
                if item['blocked_reason'] != 'AUTHORIZATION_REQUIRED':
                    self.ledger.block(item['id'], 'AUTHORIZATION_REQUIRED')
                return None
            if target['state'] in ('unknown', 'ended'):
                if item['blocked_reason'] != 'SESSION_RESUME_REQUIRED':
                    self.ledger.block(item['id'], 'SESSION_RESUME_REQUIRED')
                return None
            if target['state'] != 'idle' or self.ledger.busy(item['recipient_bot_id']):
                return None
            try:
                self._lease(target['id'], acquire=False)
            except StoreError as exc:
                if exc.code != 'CONFLICT':
                    raise
                return None
            return self.ledger.reserve(item, target['id'])

    def _lease(self, session_id, *, acquire=True):
        resource = self.store.lease_status(session_id)['resource_id']
        found = rows(self.store, 'SELECT lease_id,generation,principal,holder FROM input_leases WHERE resource_id=?',
                     resource)
        principal = self.backend.local_principal
        if found and found[0]['principal'] == principal and found[0]['holder'] == 'window':
            handle = (found[0]['lease_id'], found[0]['generation'])
            if self.store.lease_status(session_id, lease_id=handle[0], generation=handle[1],
                                       principal=principal)['can_write']:
                return handle, None
        if not acquire:
            self.store.check_lease_available(resource, 'terminal')
            return None
        lease = self.store.acquire_lease(resource, principal, 'terminal', sessions.now(sessions.LEASE_SECONDS))
        return (lease['lease_id'], lease['generation']), resource

    def _prepare(self, item, intent):
        backend = self.backend
        item_id = item['id']
        with atomic(self.store):
            session = self.ledger.session(item['conversation_id'])
            if session['id'] != intent['target_session_id'] or session['state'] != 'idle':
                self.ledger.block(item_id, None, queued=True, not_started=True)
                return None
            if not self._authorized(session):
                self.ledger.block(item_id, 'AUTHORIZATION_REQUIRED', not_started=True)
                return None
            reason = sessions.connector_unavailable(sessions.connector(backend, session['cli']), session['cli'])
            if reason:
                self.ledger.block(item_id, 'CONNECTOR_UNAVAILABLE', not_started=True)
                return None
            try:
                handle, acquired_resource = self._lease(session['id'])
            except StoreError as exc:
                if exc.code != 'CONFLICT':
                    raise
                self.ledger.block(item_id, None, queued=True, not_started=True)
                return None
            text, message = self._input(item, session, intent['message_id'])
            text = briefs.supervisor_input(backend, session, text)
            turn_id, session_id = intent['turn_id'], session['id']
            self.store.append_message(session_id, message, turn_id=turn_id)
            self.store.create_turn(turn_id, session_id)
            self.ledger.armed(item_id)
            turn = sessions.Turn(backend, sessions.set_state(self.store, session_id, 'busy'),
                                 turn_id, handle, message, principal=backend.local_principal)
            turn.inbox_item_id, turn.inbox_lease_resource = item_id, acquired_resource
            sessions.live(backend)[turn_id] = turn
            return turn, text

    def renew_released_window_lease(self, turn):
        # Only a voluntary release leaves the borrowed window generation intact
        # with no holder. An expired lease, takeover or closed turn stays fenced.
        with self.store._lock:
            with atomic(self.store):
                if (turn.inbox_lease_resource is not None or self.backend.closing.is_set()
                        or self.store.get_turn(turn.id)['state'] != 'running'):
                    return None
                intent = self.ledger.start_intent(turn.inbox_item_id)
                if intent is None or intent['turn_id'] != turn.id or intent['state'] != 'unconfirmed':
                    return None
                status = self.store.lease_status(turn.session['id'])
                resource = status['resource_id']
                if (status['generation'] != turn.handle[1] or not self._authorized(turn.session)
                        or rows(self.store, 'SELECT 1 FROM input_leases WHERE resource_id=?', resource)):
                    return None
                lease = self.store.acquire_lease(resource, turn.principal, 'terminal',
                                                 sessions.now(sessions.LEASE_SECONDS))
            turn.handle = (lease['lease_id'], lease['generation'])
            turn.inbox_lease_resource = resource
            return turn.handle

    def log_launch_error(self, phase, exception_class):
        # Exception messages and tracebacks can include prompts, paths, and credentials.
        name = exception_class.__name__
        error_type = (sessions.scrub(name, secrets=self.backend.intake.files.secrets, historical=True)
                      if name.isidentifier() and len(name) <= 80 else '<unknown>')
        _LOG.error('Inbox launch could not be confirmed: phase=%s exception_type=%s', phase, error_type)

    def _launch(self, item, intent):
        phase = 'before_prepare'
        try:
            sessions.reached(self.backend, 'inbox_before_start')
            sessions.hold(self.backend)
            if self.backend.closing.is_set():
                return
            phase = 'prepare'
            prepared = self._prepare(item, intent)
            if prepared:
                turn, prompt = prepared
                phase = 'dispatch'
                sessions.dispatch(self.backend, turn, 'send', prompt)
            else:
                phase = 'notify_idle'
                self.backend.m3.turn_finished(item['recipient_bot_id'])
        except (APIError, StoreError) as exc:
            self.log_launch_error(phase, type(exc))
            self._launch_failed(item['id'], 'SOURCE_AUTHORIZATION_REQUIRED' if exc.code == 'FORBIDDEN'
                                else 'SOURCE_UNAVAILABLE')
        except Exception as exc:
            self.log_launch_error(phase, type(exc))
            self._launch_failed(item['id'], 'SOURCE_UNAVAILABLE')
        finally:
            with self.lock:
                self.launches.discard(threading.current_thread())

    def _launch_failed(self, item_id, reason):
        with atomic(self.store):
            intent = self.ledger.start_intent(item_id)
            if intent and intent['state'] == 'reserved':
                self.ledger.block(item_id, reason, not_started=True)
            else:
                self.ledger.block(item_id, 'START_UNCONFIRMED')

    def _input(self, item, target, mid):
        backend = self.backend
        kind, source_id = item['source_kind'], item['source_id']
        message = {'mid': mid, 'thread': item['conversation_id'], 'to': target['bot_id'],
                   'from': backend.local_principal, 'kind': 'notice', 'hop': 0, 'trust': 'owner'}
        if kind == 'handoff':
            source = self.ledger.message(source_id)
            envelope = self.ledger.message(item['envelope_mid'])
            ref = json.loads(envelope['body_ref'])
            sender = envelope['from']
            if self.store.get_bot(sender)['definition'].get('trust') != 'owner':
                raise StoreError('FORBIDDEN')
            self.store.require_forward({**source, 'body_ref': json.loads(source['body_ref'])}, ref,
                                       bot_id=sender, principal=self.ledger.forward_principal(envelope['mid'], sender),
                                       target=target)
            text = sessions.load_text(backend, ref)
            message.update({'from': sender, 'kind': 'handoff', 'trust': envelope['trust'], 'hop': envelope['hop']})
            if sessions.scrub(text, secrets=backend.intake.files.secrets) == text:
                return text, {**message, 'body_ref': ref}
        elif kind == 'decision_answer':
            decision = self.store.get_decision(source_id)
            state = '（已过期）' if decision['state'] == 'expired' else ''
            text = (f'待收答复{state}\nDecision-ID: {source_id}\n'
                    f'问题：{decision["context"]}\n签答：{decision["answer"]}')
        else:
            outcome = self.ledger.get_outcome(source_id)
            run = self.store.get_run(outcome['run_id'])
            text = f'待收后台结果\nRun-ID: {run["id"]}\n结局：{outcome["cause_ref"].removeprefix("run.status:")}'
            if outcome['decision_id']:
                decision = self.store.get_decision(outcome['decision_id'])
                text += f'\nDecision-ID: {decision["id"]}\n问题：{decision["context"]}\n决定状态：{decision["state"]}'
        owner = message['from']
        ref = sessions.save_text(backend, text, owner, max_bytes=sessions.MAX_HANDOFF_BYTES)
        return sessions.load_text(backend, ref), {**message, 'body_ref': ref}

    def receipt(self, turn):
        sessions.reached(self.backend, 'inbox_input_started')
        sessions.hold(self.backend)
        if not self.backend.closing.is_set():
            return self.ledger.received(turn.inbox_item_id, turn.id)
        return False

    def finish(self, turn):
        """Runs inside the turn settlement. Keep an ambiguous launch blocked."""
        intent = self.ledger.start_intent(turn.inbox_item_id)
        if intent['state'] == 'unconfirmed':
            self.ledger.block(turn.inbox_item_id, 'START_UNCONFIRMED')
        if turn.inbox_lease_resource:
            try:
                self.store.release_lease(turn.inbox_lease_resource, *turn.handle)
            except StoreError as exc:
                if exc.code != 'CONFLICT':
                    raise


def index(backend, params, query, body, headers):
    who = identity(backend, headers)
    bot = params['bot_id']
    if who['bot_id'] is not None and who['bot_id'] != bot:
        raise APIError(403, 'FORBIDDEN')
    backend.store.get_bot(bot)
    after, limit, _ = pagination(query, who)
    ledger = backend.inbox.ledger
    origin = None
    if who['session_id']:
        session = backend.store.get_session(who['session_id'])
        if not backend.inbox._authorized(session):
            raise APIError(403, 'FORBIDDEN')
        origin = ledger.locate(who['session_id'], capture_turn=False)
    return 200, ledger.page(bot, after, limit, origin['conversation_id'] if origin else None)


def resume(backend, params, query, body, headers):
    authority = backend.proof_authority
    if (header(headers, 'X-Anpai-Session') is not None or header(headers, 'Origin') is not None
            or authority is None or backend.local_principal != authority.principal):
        raise APIError(403, 'HUMAN_PROOF_REQUIRED')
    if (not isinstance(body, dict) or set(body) != {'recovery_id', 'confirm', 'proof'} or body['confirm'] is not True
            or any(not isinstance(body[k], str) or not body[k] for k in ('recovery_id', 'proof'))):
        raise APIError(400, 'INVALID_REQUEST')
    ledger = backend.inbox.ledger

    def confirm():
        record = ledger.recovery(params['bot_id'])
        if not record or record['id'] != body['recovery_id'] or record['state'] != 'pending':
            raise APIError(409, 'CONFLICT')
        authority.consume_inbox_resume(body['proof'], record)
        return 200, ledger.confirm(record['id'], authority.principal)

    status, record, _ = backend.once('post_inbox_resume', params, headers, body, confirm)
    backend.inbox.ready.set()
    return status, record


OPERATIONS = {'get_inbox_items': index, 'post_inbox_resume': resume}
