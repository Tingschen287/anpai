"""Unified message channel: one envelope, one delivery path, one anti-loop throttle.

The ledger is the only source of truth. A message is committed through ``core.store``
(``messages`` + ``session_messages``) and keyed by its ``mid`` in the store's idempotency
table, so a retry returns the original receipt and a restart never redelivers. The
envelope's ``from``, ``trust`` and ``hop`` are filled here from the authenticated
``Actor`` -- a request body never sets them.

Auto-wake between the same pair of bots is capped per fixed time window. Over the cap
nothing is delivered and one "要你定" decision is opened for the owner; the channel
never decides to continue on its own.
"""
import json
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timezone

from core.store import StoreError
from core.store._clock import FOREVER, WindowCheck, parsed, stamp

KINDS = ('dispatch', 'handoff', 'notice', 'question', 'receipt')
TRUST = ('external', 'colleague', 'owner')  # ascending: forwarding keeps or lowers it
MAX_HOP = 8
CODES = ('INVALID_REQUEST', 'FORBIDDEN', 'NOT_FOUND', 'CONFLICT',
         'IDEMPOTENCY_CONFLICT', 'RATE_LIMITED')

INTERNAL = '@anpai-channel'
_MESSAGE_PATH = '/channel/message'
_WAKE_PATH = '/channel/wake/'
_WAKE_DECISION_PATH = '/channel/wake-decision'

# Mirrors contracts/message.schema.json: local relative path, lowercase sha256.
_PATH = re.compile(r'^(?!/)(?!.*(?:^|/)\.\.(?:/|$))(?![A-Za-z]:)(?!.*\\).+$')
_SHA = re.compile(r'^[a-f0-9]{64}$')
_BODY = {'mid', 'thread', 'kind', 'to', 'body_ref'}
_FORWARD = {'mid', 'kind', 'to', 'thread', 'body_ref'}


class ChannelError(Exception):
    """A refused delivery. ``code`` is one of the contract's Error.code values."""
    def __init__(self, code, message=None, **details):
        super().__init__(message or code)
        self.code = code if code in CODES else 'CONFLICT'
        self.message = message or code
        self.details = details


class _Refuse(Exception):
    """Internal: refuse before adding a message or a wake slot."""


class _Missing(Exception):
    """Internal: probe for an absent idempotency row."""


@dataclass(frozen=True)
class WakeLimit:
    """Auto-wake allowance for one unordered bot pair inside one fixed window."""
    maximum: int = 5
    window_seconds: int = 600

    def __post_init__(self):
        if not isinstance(self.maximum, int) or isinstance(self.maximum, bool) or self.maximum < 0:
            raise ValueError('maximum must be a non-negative integer')
        if not isinstance(self.window_seconds, int) or isinstance(self.window_seconds, bool) \
                or self.window_seconds < 1:
            raise ValueError('window_seconds must be a positive integer')


@dataclass(frozen=True)
class Actor:
    """The verified sender, supplied by the authenticated layer (never by a request body)."""
    bot_id: str
    trust: str
    session_id: str = None

    def __post_init__(self):
        if not isinstance(self.bot_id, str) or not self.bot_id:
            raise ValueError('bot_id is required')
        if self.trust not in TRUST:
            raise ValueError('trust must be one of owner/colleague/external')

    @classmethod
    def from_bot(cls, store, bot_id, session_id=None):
        """Trust follows the bot definition: the owner's own supervisor is owner, others external."""
        definition = store.get_bot(bot_id)['definition']
        return cls(bot_id, 'owner' if definition.get('trust') == 'owner' else 'external', session_id)


def _now_utc(clock):
    value = clock()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def pair_id(first, second):
    """One unordered pair per two bots, so A->B and B->A share the anti-loop allowance."""
    return '|'.join(sorted((first, second)))


def _select(store, sql, *args):
    """Read-only bridge, the same shape as core.backend.events.rows: no public Store accessor
    exists for these reads and this module never writes through it."""
    if not sql.lstrip().upper().startswith('SELECT'):
        raise ValueError('read-only bridge')
    with store._lock:
        return [dict(row) for row in store._conn.execute(sql, args)]


class Channel:
    """Deliver, forward and throttle messages for bots and sessions.

    ``store`` is an open ``core.store.Store``. ``clock`` returns the current datetime
    (tests advance it to cross a window). Only this process writes, and each delivery
    runs in one ledger transaction.
    """

    def __init__(self, store, *, clock=None, wake_limit=None, elapsed=None):
        self.store = store
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.wake_limit = wake_limit or WakeLimit()
        self.elapsed = elapsed
        self._lock = threading.RLock()

    # -- delivery ---------------------------------------------------------------
    def deliver_event(self, event_id, session_id, body_ref, *, assigned=False, turn_id=None):
        """Delivery from trusted intake or a service-authorized assignment.

        Does not start a turn. Intake/E already admitted this event; the M2 pair
        throttle is not a substitute for M3 quotas. Call only after the service
        establishes an isolated external session. A crash after this commit never
        requires appending the message again.
        """
        def commit():
            event = self.store.get_event(event_id)
            session = self.store.get_session(session_id)
            route = 'list' if assigned else 'wake'
            if session['origin'] != 'event' or event['route'] != route or not any(
                    link.get('bot_id') == session['bot_id'] for link in event.get('links', [])):
                raise ChannelError('FORBIDDEN')
            # 待 owner 确认：这是本地关联 ID，不推定来源对话或 thread 额度映射。
            mid = 'event-' + event_id
            message = {'mid': mid, 'thread': mid, 'kind': 'notice',
                       'from': 'event:' + event_id, 'to': session['bot_id'],
                       'trust': 'external', 'hop': 0, 'body_ref': body_ref}
            stored = self.store.append_message(session_id, message, turn_id=turn_id)
            self.store.link_event(event_id, {'bot_id': session['bot_id'],
                'session_id': session_id, 'message_id': mid}, link_key='intake-delivery')
            return 201, {'message': message, 'session_id': session_id, 'seq': stored['seq']}

        return self.store.execute_idempotent(INTERNAL, 'INTERNAL', '/channel/event', event_id,
            {'session_id': session_id, 'body_ref': body_ref}, commit,
            expires_at='9999-12-31T23:59:59Z')[1]

    def deliver(self, body, *, actor, session_id=None, bot_id=None, auto_wake=False, turn_id=None):
        """Put a message into exactly one target session.

        ``body`` is MessageInput-shaped (mid/thread/kind/body_ref, optional to); ``to`` is
        optional when the target is given. ``auto_wake`` marks a wake the receiving bot
        did not ask for, so it counts against the pair's allowance. Returns a receipt:
        ``{'message', 'session_id', 'seq', 'fresh'}``.
        """
        try:
            actor = self._actor(actor)
            session = self._target(session_id, bot_id)
            envelope = self._envelope(body, actor, session, hop=0, trust=actor.trust)
        except StoreError as error:
            raise ChannelError(error.code, str(error)) from None
        return self._deliver(session, envelope, actor, auto_wake, turn_id=turn_id)

    def forward(self, source_mid, body, *, actor, session_id=None, bot_id=None, auto_wake=True):
        """Forward a stored message: hop + 1, trust never raised, the 9th hop is refused."""
        try:
            with self._lock, self.store._write():
                try:
                    return self._forward(source_mid, body, actor, session_id, bot_id, auto_wake)
                except ChannelError as error:
                    if error.details.get('reason') != 'WAKE_LIMIT':
                        raise
                    refusal = error  # Commit the existing wake-limit decision.
        except StoreError as error:
            raise ChannelError(error.code, str(error)) from None
        raise refusal

    def _forward(self, source_mid, body, actor, session_id, bot_id, auto_wake):
        actor = self._actor(actor)
        source = self._message(source_mid)
        session = self._target(session_id, bot_id, for_forward=True)
        hop = source['hop'] + 1
        trust = TRUST[min(TRUST.index(actor.trust), TRUST.index(source['trust']))]
        if not isinstance(body, dict):
            raise ChannelError('INVALID_REQUEST', 'body must be an object')
        unknown = set(body) - _FORWARD
        if unknown:
            raise ChannelError('INVALID_REQUEST', 'unknown fields', fields=sorted(unknown))
        thread = body.get('thread', source['thread'])
        if thread != source['thread']:
            raise ChannelError('INVALID_REQUEST', 'a forward stays in the source thread')
        envelope = self._envelope({'mid': body.get('mid'), 'thread': thread,
                                   'kind': body.get('kind', source['kind']),
                                   'to': body.get('to', session['bot_id']),
                                   'body_ref': body.get('body_ref')},
                                  actor, session, hop=hop, trust=trust)
        principal = 'session:' + actor.session_id if actor.session_id else actor.bot_id
        self.store.require_forward(source, envelope['body_ref'], bot_id=actor.bot_id,
                                   principal=principal, target=session)
        if hop > MAX_HOP:
            raise ChannelError('RATE_LIMITED', 'hop limit reached', reason='HOP_LIMIT',
                               source_mid=source_mid, hop=hop, maximum=MAX_HOP)
        return self._deliver(session, envelope, actor, auto_wake)

    # -- ledger -----------------------------------------------------------------
    def _deliver(self, session, envelope, actor, auto_wake, *, turn_id=None):
        ran, refusal = [], {}
        pair = pair_id(actor.bot_id, session['bot_id'])

        def operation():
            ran.append(True)
            if auto_wake:
                check = WindowCheck(self.store, _now_utc(self.clock), self.elapsed)
                window, used = self._wake_window(pair, check)
                if window is None:
                    refusal.update(pair=pair, maximum=self.wake_limit.maximum)
                    raise _Refuse()
                if used >= self.wake_limit.maximum:
                    refusal.update(pair=pair, window_start=window, used=used,
                                   maximum=self.wake_limit.maximum)
                    raise _Refuse()
            stored = self.store.append_message(session['id'], envelope, turn_id=turn_id)
            if auto_wake:
                self._record_wake(pair, window, used + 1, envelope, stamp(check.wall))
                check.charged(('pair', pair, self.wake_limit.window_seconds))
            return 201, {'message': envelope, 'session_id': session['id'], 'seq': stored['seq']}

        request = {**envelope, 'session_id': session['id'], 'auto_wake': bool(auto_wake)}
        if turn_id is not None:
            request['turn_id'] = turn_id
        try:
            with self._lock, self.store._write():
                try:
                    _, receipt = self.store.execute_idempotent(
                        actor.bot_id, 'MESSAGE', _MESSAGE_PATH, envelope['mid'], request, operation)
                except _Refuse:
                    if 'window_start' in refusal:
                        refusal['decision_id'] = self._wake_decision(refusal, envelope)
                else:
                    return {**receipt, 'fresh': bool(ran)}
        except StoreError as error:
            raise ChannelError(error.code, str(error)) from None
        message = 'auto-wake limit reached' if 'window_start' in refusal else 'auto-wake window cannot be verified'
        raise ChannelError('RATE_LIMITED', message, reason='WAKE_LIMIT', mid=envelope['mid'], **refusal)

    def _message(self, mid):
        if not isinstance(mid, str) or not mid:
            raise ChannelError('INVALID_REQUEST', 'mid is required')
        found = _select(self.store, 'SELECT mid,thread,"from","to",kind,trust,hop,body_ref'
                                    ' FROM messages WHERE mid=?', mid)
        if not found:
            raise ChannelError('NOT_FOUND', 'unknown message')
        item = found[0]
        item['body_ref'] = json.loads(item['body_ref'])
        return item

    def _target(self, session_id, bot_id, *, for_forward=False):
        if (session_id is None) == (bot_id is None):
            raise ChannelError('INVALID_REQUEST', 'give exactly one of session_id or bot_id')
        if session_id is not None:
            return self.store.get_session(session_id)
        self.store.get_bot(bot_id)  # NOT_FOUND for an unknown bot before looking at sessions
        # With only event sessions, let require_forward return the same 403 as an explicit target.
        found = _select(self.store,
                        "SELECT id,bot_id,state,origin FROM sessions WHERE bot_id=? AND state!='ended'"
                        " ORDER BY (? AND origin='event'), CASE state WHEN 'idle' THEN 0 WHEN 'busy' THEN 1"
                        " WHEN 'starting' THEN 2 ELSE 3 END, rowid DESC LIMIT 1", bot_id, for_forward)
        if not found:
            raise ChannelError('NOT_FOUND', 'target bot has no live session', bot_id=bot_id)
        return found[0]

    def _actor(self, actor):
        if not isinstance(actor, Actor):
            raise ChannelError('INVALID_REQUEST', 'actor must be an authenticated Actor')
        if actor == Actor('local', 'owner'):
            return actor
        self.store.get_bot(actor.bot_id)
        if actor.session_id is not None:
            session = self.store.get_session(actor.session_id)
            if session['bot_id'] != actor.bot_id:
                raise ChannelError('FORBIDDEN', 'actor session belongs to another bot')
        return actor

    def _envelope(self, body, actor, session, *, hop, trust):
        if not isinstance(body, dict):
            raise ChannelError('INVALID_REQUEST', 'body must be an object')
        unknown = set(body) - _BODY
        if unknown:
            raise ChannelError('INVALID_REQUEST', 'unknown fields', fields=sorted(unknown))
        for name in ('mid', 'thread', 'kind', 'body_ref'):
            if name not in body:
                raise ChannelError('INVALID_REQUEST', f'{name} is required')
        mid, thread, kind = body['mid'], body['thread'], body['kind']
        if not isinstance(mid, str) or not mid:
            raise ChannelError('INVALID_REQUEST', 'mid must be a non-empty string')
        if not isinstance(thread, str) or not thread:
            raise ChannelError('INVALID_REQUEST', 'thread must be a non-empty string')
        if kind not in KINDS:
            raise ChannelError('INVALID_REQUEST', 'unknown kind', kinds=KINDS)
        ref = body['body_ref']
        if not isinstance(ref, dict) or set(ref) != {'path', 'sha256'}:
            raise ChannelError('INVALID_REQUEST', 'body_ref must be {path,sha256}')
        if not isinstance(ref['path'], str) or not _PATH.match(ref['path']):
            raise ChannelError('INVALID_REQUEST', 'body_ref path must stay in the workspace')
        if not isinstance(ref['sha256'], str) or not _SHA.match(ref['sha256']):
            raise ChannelError('INVALID_REQUEST', 'body_ref sha256 must be 64 lowercase hex')
        to = body.get('to', session['bot_id'])
        if not isinstance(to, str) or not to:
            raise ChannelError('INVALID_REQUEST', 'to must be a non-empty string')
        if to != session['bot_id']:
            raise ChannelError('FORBIDDEN', 'target session belongs to another bot',
                               to=to, session_bot=session['bot_id'])
        return {'mid': mid, 'thread': thread, 'to': to, 'kind': kind, 'body_ref': ref,
                'from': actor.bot_id, 'trust': trust, 'hop': hop}

    # -- anti-loop ledger -------------------------------------------------------
    def _window(self, at):
        seconds = self.wake_limit.window_seconds
        start = at.timestamp() // seconds * seconds
        return datetime.fromtimestamp(start, timezone.utc)

    def _internal(self, path, key, operation=None):
        """Internal rows in the store's idempotency table (same pattern as
        core.backend.decisions). Reads probe with a sentinel; writes join the caller's
        transaction, so a wake slot and its message commit or roll back together."""
        def absent():
            raise _Missing()
        try:
            return self.store.execute_idempotent(INTERNAL, 'INTERNAL', path, key, {},
                operation or absent, expires_at=FOREVER if path.startswith(_WAKE_PATH) else None)[1]
        except _Missing:
            return None

    def _wake_window(self, pair, check):
        path = _WAKE_PATH + pair
        slots, unsafe = {}, False
        latest = None
        for row in self.store._conn.execute("""
            SELECT i.key,i.response,m.mid,m."from",m."to" FROM idempotency i
            LEFT JOIN messages m ON m.mid=json_extract(i.response,'$.mid')
            WHERE i.principal=? AND i.method='INTERNAL' AND i.path=?
        """, (INTERNAL, path)):
            slot = json.loads(row['response'])
            start = parsed(slot.get('window_start'))
            number = slot.get('number')
            fits = (start is not None and self._window(start) == start
                    and slot.get('window_seconds', self.wake_limit.window_seconds) == self.wake_limit.window_seconds
                    and type(number) is int and number > 0 and row['key'] == f"{stamp(start)}|{number}"
                    and row['mid'] is not None and slot.get('pair') == pair
                    and slot.get('from') == row['from'] and slot.get('to') == row['to']
                    and pair_id(row['from'], row['to']) == pair)
            if check.invalid([INTERNAL, path, row['key'], 'window'], slot.get('window_start'), fits):
                unsafe = True
                continue
            when = parsed(slot.get('at'))
            bad_time = check.invalid([INTERNAL, path, row['key'], 'at'], slot.get('at'),
                                     when is not None and self._window(when) == start)
            accepted_at = start if bad_time else when
            latest = max(latest or accepted_at, accepted_at)
            slots[start] = max(slots.get(start, 0), number)
        reference = check.reference(('pair', pair, self.wake_limit.window_seconds))
        selected = None if unsafe else check.select(self._window, max(slots, default=None), latest, reference)
        return (stamp(selected), slots.get(selected, 0)) if selected is not None else (None, 0)

    def _record_wake(self, pair, window, number, envelope, at):
        record = {'pair': pair, 'window_start': window, 'number': number,
                  'mid': envelope['mid'], 'from': envelope['from'], 'to': envelope['to'],
                  'at': at, 'window_seconds': self.wake_limit.window_seconds}
        self._internal(_WAKE_PATH + pair, f'{window}|{number}', lambda: (201, record))

    def _bot_name(self, bot_id):
        """顾问 §21.1：查不到名字的一方写「一个员工」；两方都查不到时第一行整个换掉。"""
        try:
            return self.store.get_bot(bot_id)['name']
        except StoreError:
            return None

    def _wake_decision(self, refusal, envelope):
        pair, window = refusal['pair'], refusal['window_start']
        first, second = self._bot_name(envelope['from']), self._bot_name(envelope['to'])
        # 决定正文两行：第一行说谁和谁，第二行写次数。不出现 id 和 UTC 时间。
        head = ('两个员工互相叫醒太多次，这次先拦下了' if first is None and second is None
                else f'{first or "一个员工"}和{second or "一个员工"}互相叫醒太多次，这次先拦下了')
        context = (f'{head}\n'
                   f'{self.wake_limit.window_seconds} 秒内 {refusal["used"]} 次，这条消息没有投递')
        options = ['停止这对 bot 的自动唤醒', '恢复这对 bot 的自动唤醒']

        def create():
            decision = self.store.create_decision('d-' + secrets.token_hex(16), context,
                                                  options, options[0])
            self.store.append_stream_event('decision.created', decision)
            return 201, {'decision_id': decision['id']}

        try:
            with self._lock:
                return self._internal(_WAKE_DECISION_PATH, f'{pair}|{window}', create)['decision_id']
        except StoreError as error:
            raise ChannelError(error.code, str(error)) from None
