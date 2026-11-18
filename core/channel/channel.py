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
import logging
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from core.limits._clock import MAX_CLOCK_SKEW, warn
from core.store import StoreError

KINDS = ('dispatch', 'handoff', 'notice', 'question', 'receipt')
TRUST = ('external', 'colleague', 'owner')  # ascending: forwarding keeps or lowers it
MAX_HOP = 8
CODES = ('INVALID_REQUEST', 'FORBIDDEN', 'NOT_FOUND', 'CONFLICT',
         'IDEMPOTENCY_CONFLICT', 'RATE_LIMITED')

INTERNAL = '@anpai-channel'
_MESSAGE_PATH = '/channel/message'
_WAKE_PATH = '/channel/wake/'
_WAKE_DECISION_PATH = '/channel/wake-decision'
_LOG = logging.getLogger(__name__)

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
    """Internal: the auto-wake cap is reached; the delivery transaction rolls back."""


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


def _stamp(value):
    return value.isoformat().replace('+00:00', 'Z')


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

    def __init__(self, store, *, clock=None, wake_limit=None):
        self.store = store
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.wake_limit = wake_limit or WakeLimit()
        self._lock = threading.RLock()

    # -- delivery ---------------------------------------------------------------
    def deliver_event(self, event_id, session_id, body_ref):
        """Trusted intake adapter: summary-only body, external trust, atomic link.

        Does not start a turn. Intake/E already admitted this event; the M2 pair
        throttle is not a substitute for M3 quotas. Call only after the service
        establishes an isolated external session. A crash after this commit never
        requires appending the message again.
        """
        def commit():
            event = self.store.get_event(event_id)
            session = self.store.get_session(session_id)
            if session['origin'] != 'event' or event['route'] != 'wake' or not any(
                    link.get('bot_id') == session['bot_id'] for link in event.get('links', [])):
                raise ChannelError('FORBIDDEN')
            # 待 owner 确认：这是本地关联 ID，不推定来源对话或 thread 额度映射。
            mid = 'event-' + event_id
            message = {'mid': mid, 'thread': mid, 'kind': 'notice',
                       'from': 'event:' + event_id, 'to': session['bot_id'],
                       'trust': 'external', 'hop': 0, 'body_ref': body_ref}
            stored = self.store.append_message(session_id, message)
            self.store.link_event(event_id, {'bot_id': session['bot_id'],
                'session_id': session_id, 'message_id': mid}, link_key='intake-delivery')
            return 201, {'message': message, 'session_id': session_id, 'seq': stored['seq']}

        return self.store.execute_idempotent(INTERNAL, 'INTERNAL', '/channel/event', event_id,
            {'session_id': session_id, 'body_ref': body_ref}, commit,
            expires_at='9999-12-31T23:59:59Z')[1]

    def deliver(self, body, *, actor, session_id=None, bot_id=None, auto_wake=False):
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
        return self._deliver(session, envelope, actor, auto_wake)

    def forward(self, source_mid, body, *, actor, session_id=None, bot_id=None, auto_wake=True):
        """Forward a stored message: hop + 1, trust never raised, the 9th hop is refused."""
        try:
            actor = self._actor(actor)
            source = self._message(source_mid)
            session = self._target(session_id, bot_id)
        except StoreError as error:
            raise ChannelError(error.code, str(error)) from None
        hop = source['hop'] + 1
        if hop > MAX_HOP:
            raise ChannelError('RATE_LIMITED', 'hop limit reached', reason='HOP_LIMIT',
                               source_mid=source_mid, hop=hop, maximum=MAX_HOP)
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
        return self._deliver(session, envelope, actor, auto_wake)

    # -- ledger -----------------------------------------------------------------
    def _deliver(self, session, envelope, actor, auto_wake):
        ran, refusal = [], {}
        pair = pair_id(actor.bot_id, session['bot_id'])

        def operation():
            ran.append(True)
            if auto_wake:
                window, at = self._window(pair)
                used = self._wake_used(pair, window)
                if used >= self.wake_limit.maximum:
                    refusal.update(pair=pair, window_start=window, used=used,
                                   maximum=self.wake_limit.maximum)
                    raise _Refuse()
            stored = self.store.append_message(session['id'], envelope)
            if auto_wake:
                self._record_wake(pair, window, used + 1, envelope, at)
            return 201, {'message': envelope, 'session_id': session['id'], 'seq': stored['seq']}

        request = {**envelope, 'session_id': session['id'], 'auto_wake': bool(auto_wake)}
        try:
            with self._lock:
                _, receipt = self.store.execute_idempotent(
                    actor.bot_id, 'MESSAGE', _MESSAGE_PATH, envelope['mid'], request, operation)
        except _Refuse:
            decision = self._wake_decision(refusal, envelope)
            raise ChannelError('RATE_LIMITED', 'auto-wake limit reached', reason='WAKE_LIMIT',
                               decision_id=decision, mid=envelope['mid'], **refusal) from None
        except StoreError as error:
            raise ChannelError(error.code, str(error)) from None
        return {**receipt, 'fresh': bool(ran)}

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

    def _target(self, session_id, bot_id):
        if (session_id is None) == (bot_id is None):
            raise ChannelError('INVALID_REQUEST', 'give exactly one of session_id or bot_id')
        if session_id is not None:
            return self.store.get_session(session_id)
        self.store.get_bot(bot_id)  # NOT_FOUND for an unknown bot before looking at sessions
        found = _select(self.store,
                        "SELECT id,bot_id,state FROM sessions WHERE bot_id=? AND state!='ended'"
                        " ORDER BY CASE state WHEN 'idle' THEN 0 WHEN 'busy' THEN 1"
                        " WHEN 'starting' THEN 2 ELSE 3 END, rowid DESC LIMIT 1", bot_id)
        if not found:
            raise ChannelError('NOT_FOUND', 'target bot has no live session', bot_id=bot_id)
        return found[0]

    def _actor(self, actor):
        if not isinstance(actor, Actor):
            raise ChannelError('INVALID_REQUEST', 'actor must be an authenticated Actor')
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
    def _window(self, pair):
        seconds = self.wake_limit.window_seconds
        now = _now_utc(self.clock)
        records = _select(self.store, "SELECT response FROM idempotency WHERE principal=? AND method='INTERNAL' AND path=?",
                          INTERNAL, _WAKE_PATH + pair)
        if records:
            ceiling = now + MAX_CLOCK_SKEW
            latest, outlier = now, False
            for row in records:
                receipt = json.loads(row['response'])
                start = datetime.fromisoformat(receipt['window_start'].replace('Z', '+00:00'))
                written = datetime.fromisoformat(receipt['at'].replace('Z', '+00:00'))
                candidates = [start]
                # Legacy writers could read the clock again after choosing a window.
                if start <= written < start + timedelta(seconds=seconds):
                    candidates.append(written)
                if any(recorded > ceiling for recorded in candidates):
                    outlier = True
                    continue
                latest = max(latest, *candidates)
            if latest > now or outlier:
                warn(_LOG, ('channel', str(self.store.path), pair),
                     'channel clock rollback detected for wake pair', ignored_future=outlier)
                now = latest
        start = int(now.timestamp()) // seconds * seconds
        return _stamp(datetime.fromtimestamp(start, timezone.utc)), _stamp(now)

    def _internal(self, path, key, operation=None):
        """Internal rows in the store's idempotency table (same pattern as
        core.backend.decisions). Reads probe with a sentinel; writes join the caller's
        transaction, so a wake slot and its message commit or roll back together."""
        def absent():
            raise _Missing()
        try:
            return self.store.execute_idempotent(INTERNAL, 'INTERNAL', path, key, {},
                                                 operation or absent)[1]
        except _Missing:
            return None

    def _wake_used(self, pair, window):
        used = 0
        while used <= self.wake_limit.maximum:
            if self._internal(_WAKE_PATH + pair, f'{window}|{used + 1}') is None:
                return used
            used += 1
        return used

    def _record_wake(self, pair, window, number, envelope, at):
        record = {'pair': pair, 'window_start': window, 'number': number,
                  'mid': envelope['mid'], 'from': envelope['from'], 'to': envelope['to'],
                  'at': at}
        self._internal(_WAKE_PATH + pair, f'{window}|{number}', lambda: (201, record))

    def _wake_decision(self, refusal, envelope):
        pair, window = refusal['pair'], refusal['window_start']
        first, second = envelope['from'], envelope['to']
        context = (f'两个 bot 之间自动叫醒已到上限：{first} 和 {second} 在 {window} 起的 '
                   f'{self.wake_limit.window_seconds} 秒内已互相叫醒 {refusal["used"]}/'
                   f'{refusal["maximum"]} 次。消息 {envelope["mid"]}（{envelope["kind"]}）'
                   f'已被拦下，没有投递。要不要继续这对 bot 的自动唤醒？')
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
