"""Assign a triaged event and dispatch trusted follow-ups through external sessions."""
from copy import copy
import json
import secrets

from core.api import APIError
from core.intake.intake import external_summary, match_route
from core.store import StoreError
from core.store.binding import BindingLedger

from .events import atomic
from .registry import caller, page_args
from .sessions import now


TASK_END_REASONS = {'done': 'TASK_COMPLETED', 'dropped': 'TASK_DROPPED'}


class _AssignmentLimited(Exception):
    """An admission refusal whose quota evidence must outlive the request."""


class _AssignmentQuota:
    """Link the worker only after both assignment quota checks succeed."""
    def __init__(self, quota, store):
        self.quota, self.store = quota, store

    def __getattr__(self, name):
        return getattr(self.quota, name)

    def assignment_admission(self, event_id, bot):
        db = self.store._conn
        db.execute('SAVEPOINT binding_assignment_quota')
        self.mark_after = db.execute('SELECT coalesce(max(rowid), 0) FROM idempotency').fetchone()[0]
        admission = self.quota.assignment_admission(event_id, bot)
        if admission is None:
            # The first check may have created a breaker or clock mark.
            db.execute('RELEASE binding_assignment_quota')
        return admission

    def queued_snapshot(self, event, bot, admission):
        snapshot = self.quota.queued_snapshot(event, bot, admission)
        db = self.store._conn
        if snapshot is None:
            # Undo the unconsumed reservation, while retaining any clock marks
            # observed during either check with their original timestamps.
            marks = db.execute(
                "SELECT key,response,created_at,expires_at FROM idempotency "
                "WHERE rowid>? AND principal='@anpai-clock' AND method='INTERNAL' "
                "AND path='/clock/invalid' ORDER BY rowid", (self.mark_after,)
            ).fetchall()
            db.execute('ROLLBACK TO binding_assignment_quota')
            db.execute('RELEASE binding_assignment_quota')
            for mark in marks:
                self.store.execute_idempotent('@anpai-clock', 'INTERNAL', '/clock/invalid',
                    mark['key'], {}, lambda mark=mark: (200, json.loads(mark['response'])),
                    created_at=mark['created_at'], expires_at=mark['expires_at'])
            return None
        db.execute('RELEASE binding_assignment_quota')
        self.store.link_event(event['id'], {'bot_id': bot}, link_key='thread-assignment')
        return snapshot


class ThreadBindings:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.backend.store
        self.ledger = BindingLedger(self.store)

    def require_source(self, plugin_id, source):
        connection = self.runtime.host.connections.get(plugin_id)
        access = self.runtime.authorize(plugin_id)
        if (connection is None or getattr(connection, 'load_error', False)
                or source not in connection.manifest['events'] or source not in access.sources
                or not access.enabled or 'events.emit' not in access.grants):
            raise StoreError('FORBIDDEN')

    def record_source(self, plugin_id, event, fresh):
        """Called by intake inside the receive transaction, or to validate a replay."""
        self.require_source(plugin_id, event['source'])
        if 'group_id' not in event or 'thread_id' not in event:
            return
        binding = self.ledger.active_for(event)
        if binding and binding['source_plugin_id'] != plugin_id:
            raise StoreError('FORBIDDEN')
        if fresh:
            self.ledger.record_source(event['id'], plugin_id)
        elif self.ledger.source_plugin(event['id']) not in (None, plugin_id):
            raise StoreError('FORBIDDEN')

    def assign(self, event_id, body, principal):
        """The owner authorizes work, and the service derives every binding field."""
        event = self.store.get_event(event_id)
        plugin_id = self.ledger.source_plugin(event_id)
        if event['trust'] != 'external' or not plugin_id:
            raise StoreError('FORBIDDEN')
        self.require_source(plugin_id, event['source'])
        if self.ledger.active_for(event) or self.ledger.initial(event_id):
            raise StoreError('CONFLICT')
        task = self.store.get_task(body['task_id'])
        self.store.require_task_supervisor(task, principal)
        if task['revision'] != body['task_revision'] or task['state'] in ('done', 'dropped'):
            raise StoreError('CONFLICT')
        if (event['route'] != 'list' or event['triage'] is None
                or not any(link.get('bot_id') == task['owner_bot'] for link in event.get('links', []))):
            raise StoreError('FORBIDDEN')
        worker_id = body['worker_bot_id']
        self.store.require_dispatch_executor(worker_id)
        # Isolate the assignment-specific link hook from concurrent deliveries.
        # Quota checks emit no successful event, so the link remains the first
        # published assignment event and is absent on a quota refusal.
        work = copy(self.runtime.work)
        work.runtime = copy(self.runtime)
        work.runtime.quota = _AssignmentQuota(self.runtime.quota, self.store)
        turn, prompt = work.prepare(worker_id, external_summary(event), assigned=True)
        if turn is None:
            raise _AssignmentLimited(prompt)
        binding = self.ledger.grant(event, plugin_id, worker_id, principal, task, turn.session['id'], now())
        turn.binding_id = binding['id']
        return binding, turn, prompt

    def may_send(self, binding_id, event_id, bot_id):
        """Recheck the active grant at the connector boundary, including delayed launches."""
        binding = self.ledger.binding(binding_id)
        if binding['state'] != 'active' or binding['worker_bot_id'] != bot_id:
            return False
        if self.ledger.source_plugin(event_id) != binding['source_plugin_id']:
            return False
        return self.end_reason(binding) is None

    def end_reason(self, binding):
        try:
            self.require_source(binding['source_plugin_id'], binding['source'])
        except StoreError:
            return 'SOURCE_REVOKED'
        try:
            self.store.require_dispatch_executor(binding['worker_bot_id'])
        except StoreError:
            return 'WORKER_REVOKED'
        return TASK_END_REASONS.get(self.store.get_task(binding['task_id'])['state'])

    def deny(self, event, reason):
        self.ledger.set_disposition(event['id'], reason, reroute=False)
        self.store.set_event_processing(event['id'], {
            'stage': event['processing']['stage'], 'status': 'limited', 'reason': reason})

    def unbind(self, binding, reason):
        """Inside the caller's transaction, settle only deliveries known not to have started."""
        rerouted = []
        if not self.ledger.unbind(binding['id'], now(), reason):
            return rerouted
        for event_id in self.ledger.unstarted(binding['id']):
            event = self.store.get_event(event_id)
            processing = event['processing']
            if processing['status'] == 'limited':
                self.deny(event, processing.get('reason', 'RATE_LIMITED'))
            elif reason in TASK_END_REASONS.values():
                self.ledger.set_disposition(event_id, reason, reroute=True)
                self.store.set_event_processing(event_id, {'stage': processing['stage'], 'status': 'pending'})
                rerouted.append(event_id)
            else:
                self.deny(event, reason)
        return rerouted

    def reconcile(self, **scope):
        rerouted = []
        for binding in self.ledger.active_bindings(**scope):
            reason = self.end_reason(binding)
            if reason:
                rerouted.extend(self.unbind(binding, reason))
        return rerouted

    def may_triage(self, event_id):
        """Recheck source authorization when a received event enters normal intake."""
        plugin_id = self.ledger.source_plugin(event_id)
        if plugin_id is None:
            return True
        with atomic(self.store):
            event = self.store.get_event(event_id)
            delivery = self.ledger.delivery(event_id)
            if (event['route'] is not None or (delivery and delivery['final_route'] == 'denied')
                    or event['processing'].get('reason') == 'SOURCE_REVOKED'):
                return False
            try:
                self.require_source(plugin_id, event['source'])
            except StoreError:
                self.deny(event, 'SOURCE_REVOKED')
                return False
            return True

    def resolve_active_binding(self, event):
        """Resolve the grant inside the delivery claim transaction."""
        plugin_id = self.ledger.source_plugin(event['id'])
        binding = self.ledger.active_for(event) if plugin_id else None
        if binding is None:
            return None
        reason = self.end_reason(binding)
        if reason is None:
            return binding
        if reason not in TASK_END_REASONS.values():
            self.ledger.reserve(binding['id'], event['id'])
            self.deny(event, reason)
        for event_id in self.unbind(binding, reason):
            self.runtime.schedule(event_id)
        return None

    def queue_delivery(self, event_id):
        """Record one durable place in line, including when the worker is busy."""
        with atomic(self.store):
            event = self.store.get_event(event_id)
            prior = self.ledger.delivery(event_id)
            if prior:
                if prior['state'] == 'queued':
                    return True, self.ledger.binding(prior['binding_id']), event
                return True, None, None
            if (event['route'] is not None or
                    event.get('processing') != {'stage': 'received', 'status': 'pending'}):
                return False, None, None
            binding = self.resolve_active_binding(event)
            if binding is None:
                return False, None, None
            self.ledger.reserve(binding['id'], event_id)
            return True, binding, event

    def check_followup_policy(self, binding, event, bot):
        if (event['trust'] != 'external'
                or any(event.get(field) != binding[field] for field in ('source', 'group_id', 'thread_id'))):
            raise StoreError('FORBIDDEN')
        files = self.runtime.intake.files
        raw = files.read(event['raw_ref'])
        text = files.filter(raw)
        listen = bot['definition']['listen']
        # An explicit grant covers workers without their own listener. A
        # configured listener still controls whether this input may wake them.
        if listen['rules'] and match_route(listen, event, text) != 'wake':
            raise StoreError('FORBIDDEN')
        return raw, text

    def check_delivery_start(self, turn):
        """Recheck mutable policy immediately before a prepared turn can send."""
        event = self.store.get_event(turn.event_id)
        bot_id = turn.session['bot_id']
        bot = self.store.get_bot(bot_id)
        intake = self.runtime.intake
        envelope = turn.admission_envelope
        if turn.direct_delivery:
            binding = self.ledger.binding(turn.binding_id)
            _, text = self.check_followup_policy(binding, event, bot)
            first = self.store.get_event(binding['initial_event_id'])
            if envelope['raw_text'] != text or envelope['summary'] != intake.files.filter(first['triage']['summary']):
                raise StoreError('FORBIDDEN')
        else:
            self.require_source(self.ledger.source_plugin(turn.event_id), event['source'])
            text = intake.event_text(event)
            if (event['trust'] != 'external' or match_route(bot['definition']['listen'], event, text) != 'wake'
                    or intake.files.read(envelope['raw_ref']) != text
                    or envelope['summary'] != intake.files.filter(event['triage']['summary'])):
                raise StoreError('FORBIDDEN')
        workspace = self.runtime.backend.data_dir / turn.session['workdir']
        if self.runtime.work.restriction(bot, workspace):
            raise StoreError('FORBIDDEN')
        if self.runtime.quota.queued_snapshot(event, bot_id, turn.delivery_admission) is None:
            raise StoreError('RATE_LIMITED')

    def deny_prepared_delivery(self, event_id, code):
        with atomic(self.store):
            self.ledger.block(event_id, code, denied=True)
            self.store.set_event_processing(event_id, {
                'stage': 'routed', 'status': 'limited', 'reason': code})

    def prepare_delivery(self, binding, event):
        """Apply the existing external admission and construct the follow-up envelope."""
        bot_id, event_id = binding['worker_bot_id'], event['id']
        if not self.may_send(binding['id'], event_id, bot_id):
            raise StoreError('FORBIDDEN')
        work = self.runtime.work
        bot = self.store.get_bot(bot_id)
        raw, text = self.check_followup_policy(binding, event, bot)
        if work.restriction(bot):
            raise StoreError('FORBIDDEN')
        if self.runtime.quota.global_tripped():
            raise StoreError('RATE_LIMITED')
        if work.busy(bot_id):
            raise StoreError('CONFLICT', 'WORKER_BUSY')

        intake = self.runtime.intake
        first = self.store.get_event(binding['initial_event_id'])
        summary = intake.files.filter(first['triage']['summary'])
        ref = intake.filtered_ref(event['raw_ref'], raw, text)
        admitted = self.runtime.intake.store.admit_event_route(
            event_id, 'wake', {'event_id': event_id, 'bot': bot_id}, 'wake',
            links=[{'bot_id': bot_id}],
            processing={'stage': 'routed', 'status': 'processing', 'reason': 'DELIVERY_UNCONFIRMED'})
        if not admitted['quota']['accepted']:
            raise StoreError('RATE_LIMITED')
        return {'external': True, 'trust': 'external', 'event_id': event_id,
                'summary': summary, 'raw_ref': ref, 'raw_text': text}

    def confirm(self, event_id, turn_id):
        with atomic(self.store):
            if not self.ledger.received(event_id, turn_id):
                return False
            self.store.set_event_processing(event_id, {
                'stage': 'routed', 'status': 'recovered', 'reason': 'DELIVERED'})
            return True

    def block_unconfirmed(self, event_id):
        with atomic(self.store):
            self.ledger.block(event_id, 'START_UNCONFIRMED')
            stage = self.store.get_event(event_id)['processing']['stage']
            self.store.set_event_processing(event_id, {
                'stage': stage, 'status': 'failed', 'reason': 'START_UNCONFIRMED'})

    def recover(self):
        for event_id in self.ledger.starting():
            self.block_unconfirmed(event_id)

    def route_followup(self, event_id):
        handled, binding, _ = self.queue_delivery(event_id)
        if binding is not None:
            self.drain(binding['worker_bot_id'])
        return handled

    def drain(self, bot_id):
        while True:
            # Keep the idle check, claim and turn reservation serialized with
            # other work for this bot. Quota admission commits its own transaction.
            with self.store._lock:
                if (self.runtime.work.busy(bot_id, include_quota=False)
                        or self.runtime.quota.global_runs_pending()):
                    return
                delivery = self.ledger.claim_next(bot_id)
                if delivery is None:
                    return
                event_id = delivery['event_id']
                try:
                    binding = self.ledger.binding(delivery['binding_id'])
                    envelope = self.prepare_delivery(binding, self.store.get_event(event_id))
                    with atomic(self.store):
                        turn, prompt = self.runtime.work.prepare(bot_id, envelope, direct=True)
                        if turn is not None:
                            self.ledger.link_turn(event_id, turn.session['id'], turn.message['mid'], turn.id)
                            turn.binding_id, turn.direct_delivery = binding['id'], True
                    if turn is None:
                        raise StoreError('RATE_LIMITED', prompt)
                except Exception as exc:
                    self.block_delivery(event_id, exc)
                    continue
            try:
                self.runtime.work.launch(turn, prompt)
            except Exception as exc:
                self.block_delivery(event_id, exc)
            return

    def block_delivery(self, event_id, exc):
        # Connector, filesystem and quota exceptions may contain sensitive detail.
        code = exc.code if isinstance(exc, StoreError) else None
        denied = code in ('FORBIDDEN', 'RATE_LIMITED')
        reason = {'FORBIDDEN': 'SOURCE_OR_ISOLATION_DENIED', 'RATE_LIMITED': 'RATE_LIMITED',
                  'CONFLICT': 'DELIVERY_BLOCKED'}.get(code, 'DELIVERY_UNCONFIRMED')
        if code == 'CONFLICT' and str(exc) == 'WORKER_BUSY':
            reason = 'WORKER_BUSY'
        with atomic(self.store):
            self.ledger.block(event_id, reason, denied=denied)
            stage = self.store.get_event(event_id)['processing']['stage']
            self.store.set_event_processing(event_id, {
                'stage': stage, 'status': 'limited' if denied else 'failed', 'reason': reason})


def public_binding(binding):
    fields = ('id', 'source', 'group_id', 'thread_id', 'source_plugin_id', 'worker_bot_id', 'grant_id',
              'initial_session_id', 'state', 'bound_at', 'unbound_at', 'unbind_reason')
    return {**{key: binding[key] for key in fields if binding[key] is not None},
            'work_ref': {'kind': 'task', 'id': binding['task_id']}}


def assign(backend, params, query, body, headers):
    principal = caller(headers)
    fields = ('task_id', 'worker_bot_id')
    if not isinstance(body, dict):
        raise APIError(400, 'INVALID_REQUEST')
    if body.keys() - {*fields, 'task_revision'}:
        raise APIError(403, 'FORBIDDEN')
    if (any(not isinstance(body.get(k), str) or not body[k] for k in fields)
            or type(body.get('task_revision')) is not int or body['task_revision'] < 1):
        raise APIError(400, 'INVALID_REQUEST')
    bindings = backend.m3.bindings
    launch = []

    def commit():
        try:
            binding, turn, prompt = bindings.assign(params['id'], body, principal)
        except _AssignmentLimited:
            # Commit the rejection and its evidence under the same HTTP key.
            return 429, {'error': {'code': 'RATE_LIMITED', 'message': 'RATE_LIMITED',
                                   'request_id': secrets.token_hex(16)}}
        launch.append((turn, prompt))
        return 201, public_binding(binding)

    status, result, fresh = backend.once('post_event_assign', params, headers, body, commit)
    if fresh and status == 201:
        backend.m3.work.launch(*launch[0])
    return status, result


def revoke(backend, params, query, body, headers):
    caller(headers)
    if body != {}:
        raise APIError(400, 'INVALID_REQUEST')
    bindings = backend.m3.bindings

    def commit():
        binding = bindings.ledger.binding(params['id'])
        bindings.unbind(binding, 'GRANT_REVOKED')
        return 200, public_binding(bindings.ledger.binding(binding['id']))

    return backend.once('post_thread_binding_revoke', params, headers, body, commit)[:2]


def get(backend, params, query, body, headers):
    caller(headers)
    return 200, public_binding(backend.m3.bindings.ledger.binding(params['id']))


def deliveries(backend, params, query, body, headers):
    caller(headers)
    after, limit = page_args(query)
    ledger = backend.m3.bindings.ledger
    ledger.binding(params['id'])
    return 200, ledger.deliveries(params['id'], after, limit)


def reject_write(backend, params, query, body, headers):
    raise APIError(403, 'FORBIDDEN')


OPERATIONS = {'post_event_assign': assign, 'get_thread_binding': get,
              'get_thread_deliveries': deliveries, 'reject_thread_binding_write': reject_write,
              'post_thread_binding_revoke': revoke}
