"""One durable receive path, injectable triage, fail-closed routing and turn queue."""
import asyncio
import copy
import hashlib
import json
import secrets

from core.store import StoreError

from .content import ContentFiles

FOREVER = '9999-12-31T23:59:59Z'


class DeliveryNotStarted(Exception):
    """The delivery adapter proved that it never dispatched this event."""


def match_route(listen, event, text):
    # owner 2026-11-11：监听不加群/类型/优先级，只用现有字段与数组顺序。
    for rule in listen['rules']:
        match = rule['match']
        if all(text.find(value) >= 0 if key == 'text_contains' else event[key] == value
               for key, value in match.items()):
            return rule['route']
    return 'list'  # Explicit no-match default: visible, never wakes.


def external_summary(event):
    """Data envelope, never a prompt or a permission. Contains no raw text."""
    return {'external': True, 'trust': 'external', 'event_id': event['id'],
            'summary': event['triage']['summary'], 'raw_ref': dict(event['raw_ref'])}


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate field')
        result[key] = value
    return result


def _clip(text, width=60):
    """One line for a decision body: fold whitespace, then cut with 「…」."""
    text = ' '.join(str(text).split())
    return text if len(text) <= width else text[:width] + '…'


def escalation_context(event):
    """决定正文两行：第一行给摘要，第二行说明来源没核实过。

    保留「外部」二字标明来源不可信；来源事件编号留在句尾，验收要求决定能追回来源。
    """
    return (f"外部消息：{_clip(event['triage']['summary'])}\n"
            f"来自外部，内容没有核实过（来源 {event['id']}）")


class Intake:
    """Use one instance on the service event loop; receive() is also thread-safe.

    triage(external_data) and deliver(bot_id, external_summary) are async injected
    callbacks. M3 supplies only fakes. deliver must create an isolated external
    session and atomically associate its message via Channel.deliver_event.
    quota(event, bot_id) is a trusted sync adapter returning (charge_id, charges),
    or None to refuse. busy(bot_id) defaults True. No callback starts by default.
    """
    def __init__(self, store, directory, *, triage=None, quota=None, busy=None,
                 deliver=None, timeout=1, configured_secrets=(), issued_secrets=tuple, probe=None):
        self.store = store
        self.files = ContentFiles(directory, secrets=configured_secrets, issued_secrets=issued_secrets)
        self.triage, self.quota, self.deliver = triage, quota, deliver
        self.busy = busy or (lambda bot_id: True)
        self.timeout, self.probe = timeout, probe
        self._processing = asyncio.Lock()
        self._delivery = asyncio.Lock()
        self._active = set()

    def _reached(self, name):
        if self.probe is not None:
            self.probe.reached(name)
            if hasattr(self.probe, 'hold'):
                self.probe.hold()

    async def _checkpoint(self, name):
        if self.probe is not None:
            self.probe.reached(name)
            if hasattr(self.probe, 'hold'):
                await asyncio.to_thread(self.probe.hold)

    def _outermost(self):
        # Public Store methods join outer transactions. Never acknowledge one early.
        # Store lacks a public transaction-state accessor; this read-only check is
        # guarded by its lock. F must call receive outside HTTP's outer once().
        if self.store._conn.in_transaction:
            raise StoreError('CONFLICT')

    def receive(self, *, source, sender_id, dedupe_key, raw_text, principal,
                trust='external', transaction=None, group_id=None, thread_id=None, source_receipt=None):
        """Auth/source permissions belong to the caller. Return only after commit.

        HTTP resolves and authorizes raw_ref first, then supplies its text here;
        plugin event.emit supplies raw_text. Neither can bypass filtering.
        The service's optional source receipt checks provenance before commit or replay.
        """
        if trust not in ('external', 'colleague', 'owner') or not principal:
            raise StoreError('INVALID_REQUEST')
        context = {k: v for k, v in (("group_id", group_id), ("thread_id", thread_id)) if v is not None}
        if any(not isinstance(v, str) or not 1 <= len(v) <= 256 for v in context.values()):
            raise StoreError('INVALID_REQUEST')
        values = [source, sender_id, dedupe_key, *context.values()]
        if any(not isinstance(v, str) or not v for v in values):
            raise StoreError('INVALID_REQUEST')
        # Identity must remain exact for source+key dedupe. Reject credential-bearing
        # identifiers instead of collapsing distinct identities through redaction.
        if any(self.files.filter(v) != v for v in values):
            raise StoreError('INVALID_REQUEST')
        self._reached('intake_raw_before')
        ref = self.files.save(raw_text)
        self._reached('intake_raw_saved')
        key = hashlib.sha256(json.dumps([source, dedupe_key]).encode()).hexdigest()
        request = {'sender_id': sender_id, 'trust': trust, 'sha256': ref['sha256'], **context}

        ran = False

        def commit():
            nonlocal ran
            event_id = 'e-' + secrets.token_hex(16)
            self.store.put_content(ref['sha256'], ref['path'], principal, principals=[principal])
            event = self.store.record_event(event_id, source, sender_id, ref, dedupe_key, trust, **context)
            if source_receipt is not None:
                source_receipt(event, event['id'] == event_id)
            ran = True
            return 201, event

        self._reached('intake_event_before')
        with self.store._lock:
            self._outermost()
            try:
                if transaction is None:
                    _, result = self.store.execute_idempotent(
                        '@anpai-intake', 'INTERNAL', '/intake/receive', key, request, commit,
                        expires_at=FOREVER)
                else:
                    # F injects its HTTP Idempotency-Key transaction. It invokes
                    # commit() inside that transaction and commits before returning.
                    _, result = transaction(commit)
                if source_receipt is not None and not ran:
                    source_receipt(result, False)
                self._outermost()
            except StoreError as error:
                if transaction is None and error.code == 'IDEMPOTENCY_CONFLICT':
                    raise StoreError('CONFLICT') from None
                raise
        self._reached('intake_event_saved')
        return result if transaction is not None else self.store.get_event(result['id'])

    async def emit(self, plugin_id, params, authorization):
        """C's emit callback, after host permission/manifest checks. No scheduling.

        The service must register plugin:<id> as a non-human principal first.
        Host errors map StoreError(CONFLICT) to RPC -32602 / CONFLICT in F.
        """
        if (not authorization.enabled or params.get('source') not in authorization.sources
                or 'events.emit' not in authorization.grants
                or not {'source', 'sender_id', 'dedupe_key', 'raw_text'} <= set(params)
                or set(params) - {'source', 'sender_id', 'dedupe_key', 'raw_text', 'group_id', 'thread_id'}):
            raise StoreError('FORBIDDEN')
        await asyncio.to_thread(self.receive, **params, principal='plugin:' + plugin_id,
                                trust=authorization.trust)
        return {'accepted': True}

    def _state(self, event_id, stage, status, reason=None, **kwargs):
        processing = {'stage': stage, 'status': status}
        if reason:
            processing['reason'] = reason
        return self.store.set_event_processing(event_id, processing, **kwargs)

    def event_text(self, event):
        return self.files.filter(self.files.read(event['raw_ref']))

    async def process(self, event_id, bot_id, *, retry=False):
        """Explicit processing/retry; failures never schedule their own retry."""
        async with self._processing:
            event = self.store.get_event(event_id)
            state = event.get('processing', {})
            if event['route'] is not None or (state.get('status') in ('failed', 'limited') and not retry):
                return event
            bots = {link['bot_id'] for link in event.get('links', []) if 'bot_id' in link}
            if bots and bots != {bot_id}:
                raise StoreError('CONFLICT')
            self.store.link_event(event_id, {'bot_id': bot_id}, link_key='intake-target')
            try:
                text = self.event_text(event)
                if event['triage'] is None:
                    self._state(event_id, 'received', 'processing')
                    if self.triage is None:
                        return self._state(event_id, 'received', 'failed', 'TRIAGE_NOT_CONFIGURED')
                    # 一个默认分诊；测试可注入，失败停下，绝不自动重试。
                    value = await asyncio.wait_for(self.triage({
                        'external': True, 'trust': 'external', 'text': text,
                        'event_id': event_id}), self.timeout)
                    if isinstance(value, str):
                        if len(value) > 1048576:
                            raise ValueError('triage size')
                        value = json.loads(value, object_pairs_hook=_object)
                    if (not isinstance(value, dict) or set(value) != {'category', 'urgency', 'summary'}
                            or any(not isinstance(v, str) or not v.strip() for v in value.values())
                            or value['urgency'] not in ('low', 'normal', 'high')):
                        raise ValueError('invalid triage')
                    value = {k: self.files.filter(v) for k, v in value.items()}
                    event = self._state(event_id, 'triaged', 'pending', triage=value)
                    await self._checkpoint('intake_triage_saved')
                listen = self.store.get_bot(bot_id)['definition']['listen']
                route = match_route(listen, event, text)
                if route == 'wake':
                    # 额度/熔断恢复与受信来源 thread 映射由服务适配器注入，
                    # 不发明额度或上下文。未配置拒绝唤醒，不借用 channel pair 额度。
                    plan = self.quota(copy.deepcopy(event), bot_id) if self.quota else None
                    if plan is None:
                        return self._state(event_id, 'triaged', 'limited', 'ADMISSION_NOT_CONFIGURED')
                    charge_id, charges = plan
                    self.store.admit_event_route(event_id, charge_id, charges, 'wake',
                        links=[{'bot_id': bot_id}], processing={
                            'stage': 'routed', 'status': 'pending', 'reason': 'QUEUED'})
                elif route == 'escalate':
                    self._escalate(event)
                else:
                    self.store.route_event(event_id, route, links=[{'bot_id': bot_id}],
                        processing={'stage': 'routed', 'status': 'recovered'})
                await self._checkpoint('intake_route_saved')
            except asyncio.CancelledError:
                current = self.store.get_event(event_id)
                self._state(event_id, current['processing']['stage'], 'failed', 'PROCESSING_INTERRUPTED')
                raise
            except Exception:
                current = self.store.get_event(event_id)
                # Never persist exceptions: model/provider errors may contain secrets.
                return self._state(event_id, current['processing']['stage'], 'failed', 'PROCESSING_FAILED')
        await self.drain(bot_id)
        return self.store.get_event(event_id)

    def _escalate(self, event):
        def commit():
            context = escalation_context(event)
            decision = self._create_escalation_decision(context)
            self.store.route_event(event['id'], 'escalate', links=[{'decision_id': decision['id']}],
                                   processing={'stage': 'routed', 'status': 'recovered'})
            return 201, {'decision_id': decision['id']}
        self.store.execute_idempotent('@anpai-intake', 'INTERNAL', '/intake/escalate',
                                      event['id'], {}, commit, expires_at=FOREVER)

    def _create_escalation_decision(self, context):
        decision = self.store.create_decision('d-' + secrets.token_hex(16), context,
                                              ['稍后处理'], '稍后处理')
        self.store.append_stream_event('decision.created', decision)
        return decision

    def _events(self, bot_id=None):
        after = 0
        while True:
            page = self.store.list_events(after=after, limit=100, bot_id=bot_id)
            yield from page['items']
            if page['next_after'] is None:
                break
            after = page['next_after']

    async def drain(self, bot_id):
        """Deliver at most one queued event. No turn insertion while busy/active."""
        async with self._delivery:
            if self.deliver is None or bot_id in self._active or self.busy(bot_id):
                return
            for event in self._events(bot_id):
                state = event.get('processing', {})
                if event['route'] != 'wake' or state.get('reason') != 'QUEUED' or state['status'] != 'pending':
                    continue
                event_id = event['id']
                self._state(event_id, 'routed', 'processing', 'DELIVERY_UNCONFIRMED')
                await self._checkpoint('intake_delivery_before')
                self._active.add(bot_id)
                try:
                    await self.deliver(bot_id, external_summary(event))
                    current = self.store.get_event(event_id)
                    if not any(link.get('message_id') for link in current.get('links', [])):
                        raise ValueError('delivery must link a channel message')
                    self._state(event_id, 'routed', 'recovered', 'DELIVERED')
                    await self._checkpoint('intake_delivery_saved')
                except DeliveryNotStarted:
                    self._active.discard(bot_id)
                    self._state(event_id, 'routed', 'failed', 'DELIVERY_NOT_STARTED')
                    if self.busy(bot_id):
                        return
                    continue
                except asyncio.CancelledError:
                    self._state(event_id, 'routed', 'failed', 'DELIVERY_UNCONFIRMED')
                    raise
                except Exception:
                    self._state(event_id, 'routed', 'failed', 'DELIVERY_UNCONFIRMED')
                    raise StoreError('CONFLICT') from None
                return

    async def turn_finished(self, bot_id):
        """F calls after a confirmed terminal receipt, never before turn end."""
        self._active.discard(bot_id)
        await self.drain(bot_id)

    def recover(self):
        """No launch, replay or automatic retry. Return events needing attention.

        F may explicitly process pending received/triaged IDs and drain confirmed
        idle bots. Interrupted/uncertain delivery remains visible and is not replayed.
        """
        pending = []
        for event in self._events():
            state = event.get('processing', {})
            if state.get('status') == 'processing':
                linked = any(link.get('message_id') for link in event.get('links', []))
                event = self._state(event['id'], state['stage'],
                    'recovered' if linked else 'failed',
                    'DELIVERED' if linked else 'RECOVERY_REQUIRED')
            if event.get('processing', {}).get('status') != 'recovered':
                pending.append(event)
        return pending
