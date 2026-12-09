"""Trusted bridge from intake's queue to isolated, shadow-only event turns."""
import asyncio
import json
import uuid

from core.channel import Channel
from core.intake import Intake
from core.intake.intake import DeliveryNotStarted
from core.api import APIError
from core.connectors.policy import account_home
from core.connectors import policy as external_policy
from core.store import StoreError
from core.store._clock import parsed

from .events import atomic, rows
from .sessions import Turn, connector, dispatch, isolation_tier, live, now, save_text, set_state


class _QuotedTriage(dict):
    """An external reference; legacy classifiers may resolve its text on demand."""
    def __init__(self, value, files):
        super().__init__(value)
        self._files = files

    def __missing__(self, key):
        if key == 'text':
            return self._files.filter(self._files.read(self['raw_ref']))
        raise KeyError(key)

    def get(self, key, default=None):
        return self[key] if key == 'text' else super().get(key, default)


class ServiceIntake(Intake):
    def _record_envelope(self, event):
        envelope = {'external': True, 'trust': 'external', 'event_id': event['id'],
                    'raw_ref': dict(event['raw_ref'])}
        self.store.execute_idempotent('@anpai-external', 'INTERNAL', '/external/envelope',
            event['id'], envelope, lambda: (201, envelope), expires_at='9999-12-31T23:59:59Z')
        return envelope

    def receive(self, *, source_receipt=None, **kwargs):
        def record(event, inserted):
            if event['trust'] == 'external':
                self._record_envelope(event)
            if source_receipt is not None:
                source_receipt(event, inserted)
        return super().receive(source_receipt=record, **kwargs)

    @property
    def triage(self):
        callback = self._triage
        if callback is None:
            return None

        async def quoted(data):
            found = rows(self.store, "SELECT response FROM idempotency WHERE principal='@anpai-external' "
                         "AND method='INTERNAL' AND path='/external/envelope' AND key=?", data['event_id'])
            if len(found) == 1:
                envelope = json.loads(found[0]['response'])
            else:
                event = self.store.get_event(data['event_id'])
                if event['trust'] != 'external':
                    return await callback(data)
                # Events saved by older versions have an authoritative raw Ref
                # but no envelope yet. Recover it from the ledger, not the input.
                envelope = self._record_envelope(event)
            result = await callback(_QuotedTriage(envelope, self.files))
            self.store.execute_idempotent('@anpai-external', 'INTERNAL', '/external/triage-input',
                envelope['event_id'], envelope, lambda: (201, envelope), expires_at='9999-12-31T23:59:59Z')
            return result
        return quoted

    @triage.setter
    def triage(self, callback):
        self._triage = callback

    WAIT_USAGE = '等待未结清用量入账'
    WAIT_UNKNOWN = '等待处理结果不明的上一轮'
    WAIT_LIMIT = '等待额度熔断处理'
    WAIT_RUN = '等待全局运行名额结算'
    QUEUE_REASONS = ('QUEUED', WAIT_USAGE, WAIT_UNKNOWN, WAIT_LIMIT, WAIT_RUN)

    def _create_escalation_decision(self, context):
        from .decisions import create_decision
        return create_decision(self.work.backend, context, ['稍后处理'], '稍后处理')

    def filtered_ref(self, ref, raw, text):
        if raw == text:
            return ref
        ref = self.files.save(raw)
        return self.store.put_content(ref['sha256'], ref['path'], 'local')

    def mark_queue(self, bot_id, reason, status='pending'):
        for event in self._events(bot_id):
            state = event.get('processing', {})
            if (event['route'] == 'wake' and state.get('status') == 'pending'
                    and state.get('reason') in self.QUEUE_REASONS and state['reason'] != reason):
                self._state(event['id'], 'routed', status, reason)

    async def turn_finished(self, bot_id):
        self.work.runtime.bindings.drain(bot_id)
        await super().turn_finished(bot_id)

    async def drain(self, bot_id):
        if self.work.unrecorded():
            self.mark_queue(bot_id, self.WAIT_USAGE)
            return
        if self.work.unknown(bot_id):
            self.mark_queue(bot_id, self.WAIT_UNKNOWN)
            return
        if self.work.runtime.quota.global_tripped():
            self.mark_queue(bot_id, self.WAIT_LIMIT, 'limited')
            return
        if self.work.runtime.quota.global_runs_pending():
            self.mark_queue(bot_id, self.WAIT_RUN)
            return
        self.mark_queue(bot_id, 'QUEUED')
        try:
            return await super().drain(bot_id)
        except StoreError:
            deferred = self.work.deferred.pop(bot_id, None)
            if deferred is None:
                raise
            event_id, reason = deferred
            self._active.discard(bot_id)
            if reason == self.WAIT_RUN:
                self._state(event_id, 'routed', 'pending', reason)
            elif reason:
                self._state(event_id, 'routed', 'limited', reason)
            else:
                wait = (self.WAIT_USAGE if self.work.unrecorded() else self.WAIT_UNKNOWN if self.work.unknown(bot_id)
                        else self.WAIT_LIMIT if self.work.runtime.quota.global_tripped() else 'QUEUED')
                self._state(event_id, 'routed', 'pending', wait)


class EventStore:
    """Route intake's admission through Quota without changing intake's rules."""
    def __init__(self, runtime):
        self.runtime = runtime

    def __getattr__(self, name):
        return getattr(self.runtime.backend.store, name)

    def admit_event_route(self, event_id, charge_id, plan, route, *, links=(), processing=None):
        if plan != {'event_id': event_id, 'bot': links[0]['bot_id']}:
            raise ValueError('untrusted admission plan')
        event = self.get_event(event_id)
        thread, started = self.event_thread(event_id)
        return self.runtime.quota.admit_event_route(event_id, charge_id, route,
            bot=plan['bot'], thread=thread, thread_started_at=parsed(started),
            amounts={'tokens': 0, 'runs': 0, 'wakeups': 1, 'turns': 1, 'hops': 1},
            links=links, processing=processing)


def object_no_duplicates(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('duplicate result key')
        value[key] = item
    return value


def structured(text):
    if len(text.encode('utf-8')) > 1048576:
        raise ValueError('result too large')
    result = json.loads(text, object_pairs_hook=object_no_duplicates)
    if (not isinstance(result, dict) or set(result) != {'draft', 'action'}
            or not isinstance(result['draft'], str) or not result['draft']
            or not isinstance(result['action'], dict)
            or set(result['action']) != {'target', 'action', 'arguments'}
            or not isinstance(result['action']['target'], dict)):
        raise ValueError('invalid structured result')
    return result


class ExternalTurn(Turn):
    """Keep unvalidated output private; publish only one structured result."""
    def __init__(self, *args, event_id, delivery_admission=None, admission_envelope=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.event_id, self.result_text = event_id, ''
        self.policy_refusal = None
        self.delivery_denial = None
        self.delivery_admission = delivery_admission
        self.admission_envelope = admission_envelope
        self.binding_id = None
        self.direct_delivery = False

    def writable(self):
        if not super().writable():
            return False
        bindings = self.backend.m3.bindings
        bot_id = self.session['bot_id']
        if self.binding_id is not None and not bindings.may_send(self.binding_id, self.event_id, bot_id):
            if self.direct_delivery:
                self.delivery_denial = 'FORBIDDEN'
            return False
        if self.delivery_admission is not None:
            try:
                bindings.check_delivery_start(self)
            except StoreError as exc:
                self.delivery_denial = exc.code
                return False
        return True

    def confirm_input(self):
        if self.direct_delivery and not self.input_confirmed:
            self.input_confirmed = self.backend.m3.bindings.confirm(self.event_id, self.id)

    def environment(self):
        return {}  # no callback token, send credentials, or inherited environment

    def output(self, chunk):
        if isinstance(chunk, str) and len(self.result_text) <= 1048576:
            self.result_text += chunk

    def event(self, kind, payload):
        if kind == 'usage':
            super().event(kind, payload)

    def _close(self, state):
        if self.delivery_denial:
            self.backend.m3.bindings.deny_prepared_delivery(self.event_id, self.delivery_denial)
        elif self.direct_delivery and not self.input_confirmed:
            self.backend.m3.bindings.block_unconfirmed(self.event_id)
        if state == 'succeeded':
            try:
                result = structured(self.result_text)
                gate = self.backend.action_gate
                filtered = {'draft': gate._filter(result['draft']),
                            'action': gate.filter_request(result['action'])}
                self._append_text(json.dumps(filtered, ensure_ascii=False, sort_keys=True))
            except (ValueError, TypeError, UnicodeError):
                pass
        self.message = None  # no unstructured handoff or automatic external reply
        super()._close(state)

    def finish(self, state, payload=None):
        if payload and payload.get('code') in ('EXTERNAL_MANAGED_POLICY_REJECTED', 'EXTERNAL_WORKDIR_CHANGED'):
            self.policy_refusal = payload.get('reason') or '无法确认外部会话启动条件'
        if super().finish(state, payload):
            if self.policy_refusal:
                self.backend.store.set_event_processing(self.event_id, {
                    'stage': 'routed', 'status': 'limited', 'reason': self.policy_refusal})
            self.backend.m3.work.completed(self.event_id, self.session['bot_id'], self.id)

    def stopped(self, kind, evidence):
        was_closed = self.closed
        result = super().stopped(kind, evidence)
        if result and self.closed and not was_closed:
            self.backend.m3.work.completed(self.event_id, self.session['bot_id'], self.id)
        return result


class ExternalWork:
    def __init__(self, runtime):
        self.runtime, self.backend = runtime, runtime.backend
        self.deferred = {}

    def isolation(self, bot):
        driver = connector(self.backend, bot['definition']['executors'][0]['cli'])
        tier = isolation_tier(driver)
        base = self.backend.data_dir.resolve() / 'external'
        if tier == 'tool_policy' and (base.is_symlink() or base.is_relative_to(account_home() / 'ai')):
            return 'none'
        return tier

    def restriction(self, bot, workspace=None):
        try:
            self.backend.supervisor_gate.require_session(bot, bot['definition']['executors'][0])
        except StoreError as exc:
            return str(exc)
        tier = self.isolation(bot)
        if tier not in ('tool_policy', 'verified'):
            return '外部会话隔离未就绪，已放入列表'
        if tier == 'tool_policy':
            # Before a session ID exists, only pre-screen against the parent.
            # deliver() and the connector recheck against the actual new workspace.
            workspace = workspace or self.backend.data_dir.resolve() / 'external'
            allowed, reason = external_policy.external_policy_decision(workspace)
            if not allowed:
                return reason
        return None

    def plan(self, event, bot_id):
        return 'wake', {'event_id': event['id'], 'bot': bot_id}

    def unrecorded(self):
        return bool(rows(self.backend.store,
            "SELECT e.id FROM events e WHERE json_extract(e.processing,'$.reason')='USAGE_UNRECORDED' "
            "OR EXISTS (SELECT 1 FROM event_links l JOIN sessions s ON s.id=l.session_id "
            "JOIN session_turns t ON t.session_id=s.id WHERE l.event_id=e.id AND l.message_id IS NOT NULL "
            "AND s.origin='event' AND t.state IN ('succeeded','failed','interrupted','unknown') "
            "AND NOT EXISTS (SELECT 1 FROM event_operations o WHERE o.event_id=e.id "
            "AND o.kind='usage' AND o.operation_key=t.id)) LIMIT 1"))

    def unknown(self, bot_id):
        return bool(rows(self.backend.store, "SELECT t.id FROM session_turns t JOIN sessions s ON s.id=t.session_id "
            "WHERE s.bot_id=? AND t.state='unknown' AND NOT EXISTS "
            "(SELECT 1 FROM turn_unknown_resolutions r WHERE r.turn_id=t.id) LIMIT 1", bot_id))

    def busy(self, bot_id, *, include_quota=True):
        if (self.unrecorded() or (include_quota and self.runtime.quota.global_tripped())
                or self.backend.inbox.ledger.reserving(bot_id)):
            return True
        return bool(rows(self.backend.store, "SELECT t.id FROM session_turns t JOIN sessions s ON s.id=t.session_id "
            "WHERE s.bot_id=? AND t.state IN ('running','cancel_pending','unknown') AND NOT EXISTS "
            "(SELECT 1 FROM turn_unknown_resolutions r WHERE r.turn_id=t.id) LIMIT 1", bot_id))

    async def deliver(self, bot_id, envelope):
        try:
            with atomic(self.backend.store):
                turn, text = self.prepare(bot_id, envelope)
        except Exception:
            if bot_id in self.deferred:
                raise
            # No connector input can start until the prepared Turn commits.
            raise DeliveryNotStarted() from None
        if turn is None:
            self.deferred[bot_id] = (envelope['event_id'], text)
            raise StoreError('RATE_LIMITED', text)
        self.launch(turn, text)
        refusal = turn.delivery_denial or turn.policy_refusal
        if refusal:
            self.deferred[bot_id] = (envelope['event_id'], refusal)
            raise StoreError(turn.delivery_denial or 'FORBIDDEN')

    def prepare(self, bot_id, envelope, *, assigned=False, direct=False):
        """Reserve a turn, or return (None, reason) so clock marks can commit."""
        store = self.backend.store
        bot = store.get_bot(bot_id)
        executor = bot['definition']['executors'][0]
        driver = connector(self.backend, executor['cli'])
        sid, resource, turn_id = (uuid.uuid4().hex for _ in range(3))
        base = self.backend.data_dir.resolve() / 'external'
        workspace = base / sid
        reason = self.restriction(bot, workspace)
        if reason:
            if not (assigned or direct):
                self.deferred[bot_id] = (envelope['event_id'], reason)
            raise StoreError('FORBIDDEN', reason)
        tier = self.isolation(bot)
        if base.is_symlink():
            raise StoreError('FORBIDDEN')
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        policy = {'tools': [], 'workspace': str(workspace), 'read_only': True,
                  'shared_memory': False, 'environment': {}, 'structured_only': True}
        spec = {'id': sid, 'bot_id': bot_id, 'bot_version': bot['version'], 'cli': executor['cli'],
                'origin': 'event', 'workdir': 'external/' + sid, 'external_policy': policy}
        event_id = envelope['event_id']
        delivery = self.runtime.bindings.ledger.delivery(event_id) if not (assigned or direct) else None
        rerouted = delivery is not None and delivery['state'] == 'rerouted'
        # Recheck against ordinary human turns and the inbox while holding the ledger lock.
        if self.busy(bot_id):
            if not (assigned or direct):
                self.deferred[bot_id] = (event_id, None)
            raise StoreError('CONFLICT', 'WORKER_BUSY')
        if assigned:
            admission = self.runtime.quota.assignment_admission(event_id, bot_id)
        else:
            saved = rows(store, "SELECT response FROM idempotency WHERE principal='@anpai-quota' "
                         "AND method='INTERNAL' AND path=? AND key='wake'", '/quota/route/' + event_id)
            admission = json.loads(saved[0]['response']) if saved else None
        snapshot = (self.runtime.quota.queued_snapshot(store.get_event(event_id), bot_id, admission)
                    if admission else None)
        if snapshot is None:
            reason = '当前额度不足或准入窗口已变化' if admission or assigned else '缺少额度准入记录'
            if not assigned and not direct and admission and self.runtime.quota.global_runs_pending(
                    admission['usage_buckets'], except_event=event_id):
                reason = ServiceIntake.WAIT_RUN
            return None, reason
        if rerouted:
            intake = self.runtime.intake
            ref = envelope['raw_ref']
            raw = intake.files.read(ref)
            envelope = {**envelope, 'summary': intake.files.filter(envelope['summary']),
                        'raw_ref': intake.filtered_ref(ref, raw, intake.files.filter(raw))}
        text = json.dumps(envelope, ensure_ascii=False, sort_keys=True)
        store.execute_idempotent('@anpai-quota', 'INTERNAL', '/quota/start/' + event_id, 'start',
            {'event_id': event_id, 'bot': bot_id}, lambda: (200, {'snapshot': snapshot}),
            expires_at='9999-12-31T23:59:59Z')
        workspace.mkdir(mode=0o700)  # exclusive: a fresh, empty directory for each event
        try:
            spec['_external_dir_identity'] = external_policy.external_directory_identity(workspace)
            native = driver.start(spec, executor)
        except Exception:
            workspace.rmdir()
            raise
        store.create_session(sid, bot_id, executor['cli'], 'event', spec['workdir'],
                             bot_version=bot['version'], cli_session_id=native)
        store.execute_idempotent('@anpai-external', 'INTERNAL', '/session/isolation', sid,
            {'external_isolation': tier}, lambda: (200, {'external_isolation': tier}),
            expires_at='9999-12-31T23:59:59Z')
        store.register_input_resource(resource, executor['cli'], native)
        store.link_session_resource(sid, resource)
        lease = store.acquire_lease(resource, 'local', 'window', now(3600))
        set_state(store, sid, 'idle')
        ref = save_text(self.backend, text, 'local')
        message = Channel(store).deliver_event(event_id, sid, ref, assigned=assigned,
                                               turn_id=turn_id if assigned or direct else None)['message']
        store.create_turn(turn_id, sid)
        session = set_state(store, sid, 'busy')
        turn = ExternalTurn(self.backend, session, turn_id, (lease['lease_id'], lease['generation']),
                            message, principal='local', event_id=event_id,
                            delivery_admission=admission if direct or rerouted else None,
                            admission_envelope=envelope if direct or rerouted else None)
        return turn, text

    def launch(self, turn, text):
        live(self.backend)[turn.id] = turn
        dispatch(self.backend, turn, 'send', text)

    def completed(self, event_id, bot_id, turn_id):
        if self.runtime.loop and not self.backend.closing.is_set():
            self.runtime._spawn(self.finish(event_id, bot_id, turn_id))

    async def finish(self, event_id, bot_id, turn_id, *, drain=True):
        store = self.backend.store
        event, turn = store.get_event(event_id), store.get_turn(turn_id)
        try:
            if not any(report['execution_id'] == turn_id for report in store.list_event_usage(event_id)):
                saved = rows(store, "SELECT response FROM idempotency WHERE principal='@anpai-quota' "
                    "AND method='INTERNAL' AND path=? AND key='start'", '/quota/start/' + event_id)
                if not saved:
                    raise ValueError('missing admission snapshot')
                snapshot = json.loads(saved[0]['response'])['snapshot']
                usage = rows(store, "SELECT payload FROM turn_events WHERE turn_id=? AND kind='usage' "
                             "AND late=0 ORDER BY seq DESC LIMIT 1", turn_id)
                counts = json.loads(usage[0]['payload']) if usage else {}
                tokens = [counts.get('input_tokens'), counts.get('output_tokens')]
                total = sum(tokens) if turn['state'] != 'unknown' and all(type(n) is int and n >= 0 for n in tokens) else None
                completed = None if turn['state'] == 'unknown' else 1
                if self._never_started(turn):
                    total, completed = 0, 0
                thread, started = store.event_thread(event_id)
                self.runtime.quota.commit_usage(event_id, turn_id, bot=bot_id, source=event['source'],
                    thread=thread, thread_started_at=parsed(started), snapshot=snapshot,
                    amounts={'tokens': total, 'runs': completed, 'wakeups': 0, 'turns': 0, 'hops': 0})
        except Exception:
            store.set_event_processing(event_id, {'stage': 'routed', 'status': 'failed', 'reason': 'USAGE_UNRECORDED'})
            return  # do not start further automatic work with an unaccounted turn
        if event.get('processing', {}).get('reason') == 'USAGE_UNRECORDED':
            store.set_event_processing(event_id, {'stage': 'routed', 'status': 'recovered', 'reason': 'DELIVERED'})
        if turn['state'] == 'succeeded' and not store.list_action_invocations(event_id=event_id)['items']:
            try:
                output = rows(store, "SELECT payload FROM turn_events WHERE turn_id=? AND kind='text' "
                              "AND late=0 ORDER BY seq", turn_id)
                result = structured(''.join(json.loads(item['payload'])['chunk'] for item in output))
                action = result['action']
                from .decisions import create_decision
                from .m3_routes import _action_title, _descriptor, _raw
                target = action['target']
                path = (target['plugin_id'], action['action']) if target.get('kind') == 'plugin' else None
                effect = _descriptor(self.backend, action, path)

                def pending_decision(request):
                    def make_decision():
                        # 顾问 §21.1：核心通知草稿是常走的路，签答用例就走这里。
                        if request['target'].get('kind') == 'plugin':
                            tail = _action_title(self.backend, request) or '没写明要做什么'
                        else:
                            tail = '发一条通知' if request['action'] == 'notify' else '没写明要做什么'
                        # 草稿是模型给的外部文字：先过清洗出口，再按规则 B 照原样写。
                        context = f'外部消息有一份处理草稿：{tail}\n' + _raw(gate._filter(result['draft']))
                        return 201, create_decision(self.backend, context,
                            ['批准', '拒绝'], '拒绝', action=request, action_approve_option='批准')
                    return store.execute_idempotent('@anpai-external', 'INTERNAL',
                        '/event/draft-decision', turn_id, request, make_decision,
                        expires_at='9999-12-31T23:59:59Z')[1]['id']

                gate = self.runtime.action_gate
                from .gate import remember_rule
                base = getattr(gate, '_p15_base_evaluate', None)
                initial = base(action, path=path, declared_effect=effect) if base is not None else None
                saved = gate.save_draft(store, event_id, 'local', action, result['draft'],
                    lambda text, owner: save_text(self.backend, text, owner), draft_key=turn_id,
                    create_decision=pending_decision, path=path, declared_effect=effect)
                remember_rule(store, gate, saved, gate.filter_request(action), initial=initial,
                              path=path, declared_effect=effect)
            except (APIError, ValueError, TypeError, KeyError, StoreError):
                store.set_event_processing(event_id, {'stage': 'routed', 'status': 'failed',
                                                      'reason': 'STRUCTURED_RESULT_OR_DRAFT_INVALID'})
        if drain:
            await self.runtime.intake.turn_finished(bot_id)
            # A failed report blocks all bots, so releasing it must wake every
            # eligible queue, not just the bot that produced the report.
            bindings = self.runtime.bindings
            for waiting_bot in bindings.ledger.queued_workers():
                if waiting_bot != bot_id:
                    bindings.drain(waiting_bot)
            for event in self.runtime.intake._events():
                if event['route'] == 'wake' and event.get('processing', {}).get('status') == 'pending':
                    for link in event.get('links', []):
                        if link.get('bot_id') and link['bot_id'] != bot_id:
                            await self.runtime.intake.drain(link['bot_id'])

    def _never_started(self, turn):
        store = self.backend.store
        if turn['state'] == 'failed':
            return bool(rows(store, "SELECT 1 FROM turn_events WHERE turn_id=? AND kind='error' AND late=0 "
                "AND json_extract(payload,'$.code') IN ('NOT_STARTED','SESSION_NOT_STARTED',"
                "'CONNECTOR_NOT_CONFIGURED','EXTERNAL_ORIGIN_MISMATCH',"
                "'EXTERNAL_MANAGED_POLICY_REJECTED','EXTERNAL_WORKDIR_CHANGED')",
                turn['id']))
        if turn['state'] == 'interrupted':
            evidence = rows(store, "SELECT evidence_ref FROM turn_stop_evidence WHERE turn_id=? "
                            "AND kind='execution_stopped'", turn['id'])
            if evidence:
                try:
                    ref = json.loads(evidence[0]['evidence_ref'])
                    result = json.loads(self.runtime.intake.files.read(ref))
                except (StoreError, ValueError, TypeError):
                    return False
                return (isinstance(result, dict) and result.get('code') == 'NOT_STARTED'
                        and result.get('started') is False)
        return False

    def recover(self):
        store = self.backend.store
        candidates = rows(store, "SELECT DISTINCT l.event_id,l.bot_id,t.id,t.state FROM event_links l "
            "JOIN sessions s ON s.id=l.session_id JOIN session_turns t ON t.session_id=s.id "
            "WHERE l.message_id IS NOT NULL AND s.origin='event' "
            "AND t.state IN ('succeeded','failed','interrupted','unknown') ORDER BY t.rowid")
        for item in candidates:
            reports = store.list_event_usage(item['event_id'])
            has_usage = any(report['execution_id'] == item['id'] for report in reports)
            has_draft = bool(store.list_action_invocations(event_id=item['event_id'])['items'])
            failed_usage = store.get_event(item['event_id']).get('processing', {}).get('reason') == 'USAGE_UNRECORDED'
            if not has_usage or failed_usage or (item['state'] == 'succeeded' and not has_draft):
                self.runtime._ensure_loop()
                asyncio.run_coroutine_threadsafe(self.finish(item['event_id'], item['bot_id'],
                    item['id'], drain=False), self.runtime.loop).result(timeout=30)
