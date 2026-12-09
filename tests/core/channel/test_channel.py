"""Unified channel: one target session, mid dedupe, hop cap and the auto-wake throttle."""
import hashlib
import json
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.channel import (KINDS, Actor, Channel, ChannelError, WakeLimit, pair_id)
from core.store import Store

START = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, value=START):
        self.value = value
        self.tick = 0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)
        self.tick += seconds


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'ledger.db'
        self.store = Store(self.path, epoch='channel-test')
        self.addCleanup(self._close)
        self.clock = Clock()
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick)
        self.lead = self.bot('lead', 'owner')
        self.worker = self.bot('worker', 'external')
        self.peer = self.bot('peer', 'external')
        self.s_lead = self.session(self.lead)
        self.s_worker = self.session(self.worker)
        self.s_peer = self.session(self.peer)
        self.ref = self.content('body text')

    def _close(self):
        try:
            self.store.close()
        except Exception:  # noqa: BLE001 - already closed by a reopen
            pass

    # -- fixtures ---------------------------------------------------------------
    def bot(self, bot_id, trust='owner'):
        self.store.create_bot(bot_id, bot_id, {'trust': trust})
        return bot_id

    def session(self, bot_id, state='idle'):
        sid = 's-' + uuid.uuid4().hex[:10]
        self.store.create_session(sid, bot_id, 'claude', 'human', '/work')
        if state == 'idle':
            self.store.transition_session(sid, 'idle')
        elif state == 'busy':
            self.store.transition_session(sid, 'idle')
            self.store.transition_session(sid, 'busy')
        elif state == 'ended':
            self.store.transition_session(sid, 'idle')
            self.store.transition_session(sid, 'ended')
        elif state == 'unknown':
            self.store.transition_session(sid, 'unknown')
        return sid

    def content(self, text):
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        path = f'content/{digest[:2]}/{digest}.txt'
        self.store.put_content(digest, path, 'owner')
        return {'path': path, 'sha256': digest}

    def body(self, mid='m-1', thread='t-1', kind='dispatch', ref=None, **extra):
        body = {'mid': mid, 'thread': thread, 'kind': kind, 'body_ref': ref or self.ref}
        body.update(extra)
        return body

    def messages(self, session_id):
        return self.store.list_messages(session_id)['items']

    def fails(self, code, function, *args, **kwargs):
        with self.assertRaises(ChannelError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def owner(self, bot_id=None, session_id=None):
        return Actor(bot_id or self.lead, 'owner', session_id)

    # -- delivery ---------------------------------------------------------------
    def test_every_kind_lands_in_one_target_session_only(self):
        for index, kind in enumerate(KINDS):
            receipt = self.channel.deliver(self.body(mid=f'm-{index}', kind=kind),
                                           actor=self.owner(), session_id=self.s_worker)
            self.assertTrue(receipt['fresh'])
            self.assertEqual((receipt['session_id'], receipt['message']['kind']),
                             (self.s_worker, kind))
        stored = self.messages(self.s_worker)
        self.assertEqual([m['kind'] for m in stored], list(KINDS))
        self.assertEqual({(m['from'], m['to'], m['trust'], m['hop']) for m in stored},
                         {(self.lead, self.worker, 'owner', 0)})
        self.assertEqual((self.messages(self.s_lead), self.messages(self.s_peer)), ([], []))

        by_bot = self.channel.deliver(self.body(mid='m-bot'), actor=self.owner(), bot_id=self.peer)
        self.assertEqual(by_bot['session_id'], self.s_peer)
        self.assertEqual([m['mid'] for m in self.messages(self.s_peer)], ['m-bot'])
        self.assertEqual(len(self.messages(self.s_worker)), len(KINDS))

    def test_same_mid_is_delivered_once_and_new_content_is_refused(self):
        first = self.channel.deliver(self.body(), actor=self.owner(), session_id=self.s_worker)
        again = self.channel.deliver(self.body(), actor=self.owner(), session_id=self.s_worker)
        self.assertEqual((first['fresh'], again['fresh'], first['seq'], again['seq']),
                         (True, False, again['seq'], first['seq']))
        self.fails('IDEMPOTENCY_CONFLICT', self.channel.deliver,
                   self.body(kind='handoff'), actor=self.owner(), session_id=self.s_worker)
        self.fails('IDEMPOTENCY_CONFLICT', self.channel.deliver,
                   self.body(), actor=self.owner(), session_id=self.s_peer)
        self.fails('CONFLICT', self.channel.deliver,
                   self.body(), actor=Actor(self.peer, 'external'), session_id=self.s_worker)
        stored = self.messages(self.s_worker)
        self.assertEqual([(m['mid'], m['kind'], m['body_ref']) for m in stored],
                         [('m-1', 'dispatch', self.ref)])
        self.assertEqual(self.messages(self.s_peer), [])

    def test_restart_keeps_messages_and_replays_the_original_receipt(self):
        first = self.channel.deliver(self.body(), actor=self.owner(), session_id=self.s_worker)
        self.store.close()
        self.store = Store(self.path, epoch='channel-test')
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick)
        again = self.channel.deliver(self.body(), actor=self.owner(), session_id=self.s_worker)
        self.assertEqual((again['fresh'], again['seq'], len(self.messages(self.s_worker))),
                         (False, first['seq'], 1))
        fresh = self.channel.deliver(self.body(mid='m-2'), actor=self.owner(), session_id=self.s_worker)
        self.assertEqual((fresh['fresh'], len(self.messages(self.s_worker))), (True, 2))

    def test_bot_delivery_chooses_one_live_session_and_refuses_crosstalk(self):
        pool = self.bot('pool', 'external')
        older_idle = self.session(pool)
        newer_busy = self.session(pool, 'busy')
        receipt = self.channel.deliver(self.body(), actor=self.owner(), bot_id=pool)
        self.assertEqual(receipt['session_id'], older_idle)
        self.assertEqual([m['mid'] for m in self.messages(older_idle)], ['m-1'])
        self.assertEqual(self.messages(newer_busy), [])

        self.channel.deliver(self.body(mid='m-2'), actor=self.owner(), session_id=newer_busy)
        self.assertEqual([m['mid'] for m in self.messages(newer_busy)], ['m-2'])
        self.fails('FORBIDDEN', self.channel.deliver, self.body(mid='m-3', to=self.lead),
                   actor=self.owner(), session_id=newer_busy)
        self.assertEqual(len(self.messages(older_idle)), 1)

        self.store.transition_session(older_idle, 'ended')
        self.store.transition_session(newer_busy, 'idle')
        self.store.transition_session(newer_busy, 'ended')
        self.fails('NOT_FOUND', self.channel.deliver, self.body(mid='m-4'),
                   actor=self.owner(), bot_id=pool)
        self.fails('NOT_FOUND', self.channel.deliver, self.body(mid='m-5'),
                   actor=self.owner(), bot_id='missing')
        self.fails('INVALID_REQUEST', self.channel.deliver, self.body(mid='m-6'), actor=self.owner())
        self.fails('INVALID_REQUEST', self.channel.deliver, self.body(mid='m-7'),
                   actor=self.owner(), session_id=self.s_peer, bot_id=self.worker)

    def test_client_cannot_write_from_trust_or_hop(self):
        for extra in ({'from': 'lead'}, {'trust': 'owner'}, {'hop': 0}, {'unexpected': True}):
            self.fails('INVALID_REQUEST', self.channel.deliver, {**self.body(), **extra},
                       actor=self.owner(), session_id=self.s_worker)
        self.assertEqual(self.messages(self.s_worker), [])

    def test_bad_body_refs_are_rejected_without_writing(self):
        bad = [
            {**self.ref, 'path': '../escape.txt'},
            {**self.ref, 'path': '/absolute.txt'},
            {**self.ref, 'path': 'content\\win.txt'},
            {**self.ref, 'path': 'C:/drive.txt'},
            {**self.ref, 'sha256': self.ref['sha256'].upper()},
            {**self.ref, 'sha256': 'abc'},
            {**self.ref, 'extra': 'x'},
            {'path': self.ref['path'], 'sha256': '0' * 64},
        ]
        for ref in bad:
            with self.subTest(ref=ref):
                self.fails('INVALID_REQUEST', self.channel.deliver, self.body(mid='bad', ref=ref),
                           actor=self.owner(), session_id=self.s_worker)
        self.assertEqual(self.messages(self.s_worker), [])

    # -- forwarding and loops ---------------------------------------------------
    def test_forward_walks_hops_and_stops_at_the_ninth(self):
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick,
                               wake_limit=WakeLimit(maximum=100, window_seconds=600))
        self.channel.deliver(self.body(mid='h0'), actor=self.owner(), session_id=self.s_worker)
        current = 'h0'
        for hop in range(1, 9):
            mid = f'h{hop}'
            receipt = self.channel.forward(current, {'mid': mid, 'body_ref': self.ref},
                                           actor=self.owner(), session_id=self.s_worker,
                                           auto_wake=False)
            self.assertEqual((receipt['message']['hop'], receipt['message']['thread']), (hop, 't-1'))
            current = mid
        refused = self.fails('RATE_LIMITED', self.channel.forward,
                             current, {'mid': 'h9', 'body_ref': self.ref},
                             actor=self.owner(), session_id=self.s_worker, auto_wake=False)
        self.assertEqual((refused.details['reason'], refused.details['hop']), ('HOP_LIMIT', 9))
        mids = [m['mid'] for m in self.messages(self.s_worker)]
        self.assertEqual(mids, [f'h{i}' for i in range(9)])
        self.assertEqual([m['hop'] for m in self.messages(self.s_worker)], list(range(9)))

    def test_forward_never_raises_trust(self):
        self.channel.deliver(self.body(mid='from-worker', kind='question'),
                             actor=Actor(self.worker, 'external'), session_id=self.s_lead)
        raised = self.channel.forward('from-worker', {'mid': 'f1', 'body_ref': self.ref},
                                      actor=self.owner(), session_id=self.s_worker,
                                      auto_wake=False)
        self.assertEqual((raised['message']['trust'], raised['message']['hop']), ('external', 1))
        lowered = self.channel.forward('f1', {'mid': 'f2', 'body_ref': self.ref},
                                       actor=Actor(self.worker, 'external'),
                                       session_id=self.s_lead, auto_wake=False)
        self.assertEqual((lowered['message']['trust'], lowered['message']['hop']), ('external', 2))

    def test_forward_rejects_unknown_source_wrong_thread_and_client_fields(self):
        self.channel.deliver(self.body(mid='src'), actor=self.owner(), session_id=self.s_worker)
        self.fails('NOT_FOUND', self.channel.forward, 'missing',
                   {'mid': 'x', 'body_ref': self.ref}, actor=self.owner(), session_id=self.s_worker)
        self.fails('INVALID_REQUEST', self.channel.forward, 'src',
                   {'mid': 'x', 'thread': 'other', 'body_ref': self.ref},
                   actor=self.owner(), session_id=self.s_worker)
        self.fails('INVALID_REQUEST', self.channel.forward, 'src',
                   {'mid': 'x', 'body_ref': self.ref, 'from': 'lead'},
                   actor=self.owner(), session_id=self.s_worker)
        self.fails('FORBIDDEN', self.channel.forward, 'src',
                   {'mid': 'x', 'to': self.lead, 'body_ref': self.ref},
                   actor=self.owner(), session_id=self.s_worker)

    # -- auto-wake throttle -----------------------------------------------------
    def test_auto_wake_limit_opens_one_decision_and_stops_delivery(self):
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick,
                               wake_limit=WakeLimit(maximum=2, window_seconds=60))
        self.channel.deliver(self.body(mid='w1'), actor=self.owner(),
                             session_id=self.s_worker, auto_wake=True)
        replay = self.channel.deliver(self.body(mid='w1'), actor=self.owner(),
                                      session_id=self.s_worker, auto_wake=True)
        self.assertFalse(replay['fresh'])
        self.channel.deliver(self.body(mid='w2'), actor=Actor(self.worker, 'external'),
                             session_id=self.s_lead, auto_wake=True)
        refused = self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid='w3'),
                             actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        self.assertEqual((refused.details['reason'], refused.details['used'],
                          refused.details['maximum'], refused.details['pair']),
                         ('WAKE_LIMIT', 2, 2, pair_id(self.lead, self.worker)))
        self.assertEqual([m['mid'] for m in self.messages(self.s_worker)], ['w1'])

        decisions = self.store.list_decisions()
        self.assertEqual(len(decisions), 1)
        decision = decisions[0]
        self.assertEqual((decision['state'], decision['id']), ('open', refused.details['decision_id']))
        self.assertIn('互相叫醒太多次', decision['context'])
        self.assertIn('没有投递', decision['context'])
        self.assertEqual(decision['context'].splitlines(), [
            'lead和worker互相叫醒太多次，这次先拦下了', '60 秒内 2 次，这条消息没有投递'])
        self.assertEqual(decision['recommend'], decision['options'][0])
        events = [e for e in self.store.stream_events(after=0, limit=100)['items']
                  if e['type'] == 'decision.created']
        self.assertEqual([e['data']['id'] for e in events], [decision['id']])

        retry = self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid='w3'),
                           actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        self.assertEqual(retry.details['decision_id'], decision['id'])
        self.assertEqual(len(self.store.list_decisions()), 1)
        self.assertEqual([m['mid'] for m in self.messages(self.s_worker)], ['w1'])

        self.clock.advance(61)
        after_window = self.channel.deliver(self.body(mid='w4'), actor=self.owner(),
                                            session_id=self.s_worker, auto_wake=True)
        self.assertTrue(after_window['fresh'])
        self.assertEqual([m['mid'] for m in self.messages(self.s_worker)], ['w1', 'w4'])

    def test_wake_decision_without_known_bots_names_two_employees(self):
        """顾问 §21.1：两方都查不到名字时，第一行整个换成「两个员工」。"""
        refusal = {'pair': pair_id('ghost-a', 'ghost-b'), 'window_start': '2026-11-10T09:00:00Z', 'used': 2}
        envelope = {'from': 'ghost-a', 'to': 'ghost-b', 'mid': 'w9', 'kind': 'dispatch'}
        decision_id = self.channel._wake_decision(refusal, envelope)
        self.assertEqual(self.store.get_decision(decision_id)['context'].splitlines()[0],
                         '两个员工互相叫醒太多次，这次先拦下了')

    def test_pair_windows_advance_after_reopen_on_same_boot(self):
        limit = WakeLimit(maximum=1, window_seconds=600)
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick, wake_limit=limit)

        def deliver(mid):
            return self.channel.deliver(self.body(mid=mid), actor=self.owner(),
                                        session_id=self.s_worker, auto_wake=True)

        self.assertTrue(deliver('before-reopen')['fresh'])
        self.store.close()
        self.store = Store(self.path)
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick, wake_limit=limit)
        self.clock.advance(30 * 60)
        for minute in (40, 50, 60):
            with self.subTest(minute=minute):
                self.clock.advance(600)
                self.assertTrue(deliver(f'after-reopen-{minute}')['fresh'])
                refusal = self.fails('RATE_LIMITED', deliver, f'over-{minute}')
                self.assertEqual(refusal.details['used'], 1)
                self.assertEqual(refusal.details['window_start'],
                                 self.clock.value.isoformat().replace('+00:00', 'Z'))
        self.assertEqual([m['mid'] for m in self.messages(self.s_worker)],
                         ['before-reopen', 'after-reopen-40', 'after-reopen-50', 'after-reopen-60'])

    def test_pair_window_recovers_after_reboot(self):
        limit = WakeLimit(maximum=1, window_seconds=600)

        def deliver(mid):
            channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick, wake_limit=limit)
            return channel.deliver(self.body(mid=mid), actor=self.owner(), session_id=self.s_worker, auto_wake=True)

        self.clock.advance(5500)
        with patch('core.store._clock.boot_id', return_value='old-boot'):
            self.assertTrue(deliver('before-reboot')['fresh'])
        self.store.close()
        self.store = Store(self.path)
        self.clock.value += timedelta(minutes=10)
        self.clock.tick = 1
        with patch('core.store._clock.boot_id', return_value='new-boot'):
            self.assertTrue(deliver('after-reboot')['fresh'])
            refusal = self.fails('RATE_LIMITED', deliver, 'same-window')
            self.assertEqual(refusal.details['used'], 1)
            self.clock.advance(500)
            self.assertTrue(deliver('next-window')['fresh'])
        self.assertEqual([m['mid'] for m in self.messages(self.s_worker)],
                         ['before-reboot', 'after-reboot', 'next-window'])

    def test_pair_reboot_rollback_inside_paid_slot_stays_limited(self):
        def deliver(mid):
            return self.channel.deliver(self.body(mid=mid), actor=self.owner(),
                                        session_id=self.s_worker, auto_wake=True)

        self.clock.advance(300)
        with patch('core.store._clock.boot_id', return_value='old-boot'):
            self.assertTrue(deliver('paid')['fresh'])
        self.clock.value -= timedelta(seconds=1)
        self.clock.tick = 1
        with patch('core.store._clock.boot_id', return_value='new-boot'):
            refusal = self.fails('RATE_LIMITED', deliver, 'rollback')
            self.assertNotIn('used', refusal.details)
            self.clock.advance(1)
            self.assertTrue(deliver('caught-up')['fresh'])
        self.assertEqual([m['mid'] for m in self.messages(self.s_worker)], ['paid', 'caught-up'])

    def test_legacy_pair_without_reference_accepts_first_wake_in_new_window(self):
        def deliver(mid):
            channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick)
            return channel.deliver(self.body(mid=mid), actor=self.owner(), session_id=self.s_worker, auto_wake=True)

        self.assertTrue(deliver('legacy')['fresh'])
        with self.store._write():
            self.store._conn.execute("UPDATE idempotency SET response=json_remove(response,'$.window_seconds') "
                                     "WHERE path LIKE '/channel/wake/%'")
            self.store._conn.execute("DELETE FROM idempotency WHERE path='/clock/reference'")
        self.store.close()
        self.store = Store(self.path)
        self.clock.advance(600)
        self.assertTrue(deliver('first-post-upgrade')['fresh'])
        self.assertEqual([m['mid'] for m in self.messages(self.s_worker)], ['legacy', 'first-post-upgrade'])

    def test_legacy_slot_uses_message_window_when_written_in_next_window(self):
        limit = WakeLimit(maximum=1, window_seconds=60)
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick, wake_limit=limit)
        self.channel.deliver(self.body(mid='old'), actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        with self.store._write():
            self.store._conn.execute(
                "UPDATE idempotency SET response=json_remove(json_set(response,'$.at',?), '$.window_seconds') "
                "WHERE path LIKE '/channel/wake/%'", ((START + timedelta(seconds=61)).isoformat(),))
            self.store._conn.execute("DELETE FROM idempotency WHERE path='/clock/reference'")
        self.store.close()
        self.store = Store(self.path)
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick, wake_limit=limit)
        result = self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid='same-slot'),
                            actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        self.assertEqual((result.details['used'], result.details['window_start']),
                         (1, '2026-11-10T09:00:00Z'))
        markers = self.store._conn.execute(
            "SELECT response FROM idempotency WHERE path='/clock/invalid'").fetchall()
        self.assertEqual([json.loads(r[0])['reason'] for r in markers], ['invalid time or window'])
        self.clock.advance(60)
        delivered = self.channel.deliver(self.body(mid='new-slot'), actor=self.owner(),
                                         session_id=self.s_worker, auto_wake=True)
        self.assertTrue(delivered['fresh'])
        self.assertEqual([m['mid'] for m in self.messages(self.s_worker)], ['old', 'new-slot'])

    def test_future_slot_mark_is_durable_on_direct_and_forward_refusals(self):
        for hours, direction in ((24, 'direct'), (25, 'direct'), (26, 'direct'), (26, 'forward')):
            with self.subTest(hours=hours, direction=direction):
                peer = self.bot(f'peer-{hours}-{direction}')
                session = self.session(peer)
                self.clock.value = START
                started_tick = self.clock.tick
                self.channel.deliver(self.body(mid=peer), actor=self.owner(), session_id=session, auto_wake=True)
                self.clock.value -= timedelta(hours=hours)
                mid = 'blocked-' + peer
                if direction == 'forward':
                    refusal = self.fails('RATE_LIMITED', self.channel.forward, peer,
                        {'mid': mid, 'body_ref': self.ref}, actor=self.owner(), session_id=session)
                else:
                    refusal = self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid=mid),
                        actor=self.owner(), session_id=session, auto_wake=True)
                self.assertNotIn('used', refusal.details)
                marker = self.store._conn.execute(
                    "SELECT key FROM idempotency WHERE principal='@anpai-clock' AND key LIKE ?",
                    ('%' + peer + '%window%',)).fetchone()
                self.assertEqual(marker is not None, hours == 26)
                if marker:
                    self.store.close()
                    self.store = Store(self.path)
                    self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick)
                    self.assertIsNotNone(self.store._conn.execute(
                        "SELECT 1 FROM idempotency WHERE path='/clock/invalid' AND key=?", (marker['key'],)
                    ).fetchone())
                    self.clock.advance(3600)
                    self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid=mid),
                               actor=self.owner(), session_id=session, auto_wake=True)
                    self.clock.value += timedelta(days=4)
                    self.clock.tick = started_tick + (self.clock.value - START).total_seconds()
                    self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid=mid),
                               actor=self.owner(), session_id=session, auto_wake=True)
                self.assertEqual([m['mid'] for m in self.messages(session)], [peer])
        self.assertFalse(self.store.list_decisions())
        self.assertEqual(self.store._conn.execute(
            "SELECT count(*) FROM idempotency WHERE path LIKE '/channel/wake/%'").fetchone()[0], 4)

    def test_decision_without_slot_does_not_anchor_pair(self):
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick,
                               wake_limit=WakeLimit(maximum=0, window_seconds=60))
        self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid='decision-only'),
                   actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        self.assertEqual(len(self.store.list_decisions()), 1)
        self.assertFalse(self.messages(self.s_worker))
        self.assertIsNone(self.store._conn.execute(
            "SELECT 1 FROM idempotency WHERE path LIKE '/channel/wake/%'").fetchone())
        self.clock.value -= timedelta(days=2)
        fresh = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick,
                        wake_limit=WakeLimit(maximum=1, window_seconds=60))
        self.assertTrue(fresh.deliver(self.body(mid='first-slot'), actor=self.owner(),
                                      session_id=self.s_worker, auto_wake=True)['fresh'])

    def test_human_driven_messages_are_not_throttled(self):
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick,
                               wake_limit=WakeLimit(maximum=0, window_seconds=60))
        self.channel.deliver(self.body(mid='h1'), actor=self.owner(), session_id=self.s_worker)
        refused = self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid='h2'),
                             actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        self.assertEqual(refused.details['used'], 0)
        self.assertEqual([m['mid'] for m in self.messages(self.s_worker)], ['h1'])

    def test_failed_delivery_does_not_consume_the_auto_wake_allowance(self):
        self.channel = Channel(self.store, clock=self.clock, elapsed=lambda: self.clock.tick,
                               wake_limit=WakeLimit(maximum=1, window_seconds=60))
        self.fails('INVALID_REQUEST', self.channel.deliver,
                   self.body(mid='bad', ref={'path': 'content/none.txt', 'sha256': '0' * 64}),
                   actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        self.channel.deliver(self.body(mid='ok'), actor=self.owner(),
                             session_id=self.s_worker, auto_wake=True)
        self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid='over'),
                   actor=self.owner(), session_id=self.s_worker, auto_wake=True)

    # -- identity ---------------------------------------------------------------
    def test_actor_session_must_belong_to_the_actor_bot(self):
        self.fails('FORBIDDEN', self.channel.deliver, self.body(mid='m-1'),
                   actor=Actor(self.lead, 'owner', self.s_worker), session_id=self.s_worker)
        self.channel.deliver(self.body(mid='m-2'), actor=Actor(self.lead, 'owner', self.s_lead),
                             session_id=self.s_worker)
        self.assertEqual(Actor.from_bot(self.store, self.lead).trust, 'owner')
        self.assertEqual(Actor.from_bot(self.store, self.worker).trust, 'external')
        self.fails('INVALID_REQUEST', self.channel.deliver, self.body(mid='m-3'),
                   actor='lead', session_id=self.s_worker)


if __name__ == '__main__':
    unittest.main()
