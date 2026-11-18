"""Unified channel: one target session, mid dedupe, hop cap and the auto-wake throttle."""
import hashlib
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

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'ledger.db'
        self.store = Store(self.path, epoch='channel-test')
        self.addCleanup(self._close)
        self.clock = Clock()
        self.channel = Channel(self.store, clock=self.clock)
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
        self.channel = Channel(self.store, clock=self.clock)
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
        self.channel = Channel(self.store, clock=self.clock,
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
        self.channel = Channel(self.store, clock=self.clock,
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
        self.assertIn('自动叫醒已到上限', decision['context'])
        self.assertIn('没有投递', decision['context'])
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

    def test_human_driven_messages_are_not_throttled(self):
        self.channel = Channel(self.store, clock=self.clock,
                               wake_limit=WakeLimit(maximum=0, window_seconds=60))
        self.channel.deliver(self.body(mid='h1'), actor=self.owner(), session_id=self.s_worker)
        refused = self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid='h2'),
                             actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        self.assertEqual(refused.details['used'], 0)
        self.assertEqual([m['mid'] for m in self.messages(self.s_worker)], ['h1'])

    def test_auto_wake_clock_rollback_keeps_pair_window_after_restart(self):
        limit = WakeLimit(maximum=2, window_seconds=60)
        self.channel = Channel(self.store, clock=self.clock, wake_limit=limit)
        self.channel.deliver(self.body(mid='first'), actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        self.clock.advance(-61)
        self.store.close()
        self.store = Store(self.path, epoch='channel-test')
        self.channel = Channel(self.store, clock=self.clock, wake_limit=limit)
        with patch('core.limits._clock.monotonic', return_value=100):
            with self.assertLogs('core.channel', level='WARNING'):
                self.channel.deliver(self.body(mid='rollback'), actor=self.owner(), session_id=self.s_worker, auto_wake=True)
            with self.assertNoLogs('core.channel', level='WARNING'):
                refused = self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid='blocked'),
                                     actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        with patch('core.limits._clock.monotonic', return_value=700):
            with self.assertLogs('core.channel', level='WARNING') as logs:
                self.channel._window(pair_id(self.lead, self.worker))
            self.assertIn('suppressed=1', logs.output[0])
        self.assertEqual((refused.details['used'], refused.details['window_start']),
                         (2, '2026-11-10T09:00:00Z'))
        self.clock.advance(122)
        self.assertTrue(self.channel.deliver(self.body(mid='next'), actor=self.owner(),
                                             session_id=self.s_worker, auto_wake=True)['fresh'])

    def test_auto_wake_clock_rollback_during_delivery_cannot_open_old_window(self):
        instants = iter([START, START - timedelta(seconds=61), START - timedelta(seconds=61)])
        self.channel = Channel(self.store, clock=lambda: next(instants),
                               wake_limit=WakeLimit(maximum=1, window_seconds=60))
        self.channel.deliver(self.body(mid='first'), actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        with self.assertLogs('core.channel', level='WARNING'):
            refused = self.fails('RATE_LIMITED', self.channel.deliver, self.body(mid='blocked'),
                                 actor=self.owner(), session_id=self.s_worker, auto_wake=True)
        self.assertEqual((refused.details['used'], refused.details['window_start']),
                         (1, '2026-11-10T09:00:00Z'))

    def test_legacy_wake_receipt_uses_charged_window_not_write_time(self):
        self.channel = Channel(self.store, clock=self.clock,
                               wake_limit=WakeLimit(maximum=1, window_seconds=60))
        self.channel.deliver(self.body(mid='legacy'), actor=self.owner(),
                             session_id=self.s_worker, auto_wake=True)
        pair = pair_id(self.lead, self.worker)
        with self.assertLogs('core.channel', level='WARNING'):
            for index, written in enumerate(('2026-11-10T08:59:30Z', '2026-11-10T09:01:30Z')):
                with self.subTest(written=written):
                    with self.store._write():
                        self.store._conn.execute("UPDATE idempotency SET response=json_set(response,'$.at',?) "
                            "WHERE principal='@anpai-channel' AND path=?", (written, '/channel/wake/' + pair))
                    self.clock.value = START - timedelta(seconds=45)
                    window, _ = self.channel._window(pair)
                    self.assertEqual(window, '2026-11-10T09:00:00Z')
                    self.assertEqual(self.channel._wake_used(pair, window), 1)
                    refused = self.fails('RATE_LIMITED', self.channel.deliver,
                        self.body(mid=f'legacy-blocked-{index}'), actor=self.owner(),
                        session_id=self.s_worker, auto_wake=True)
                    self.assertEqual((refused.details['used'], refused.details['window_start']), (1, window))

    def test_far_future_wake_receipt_does_not_lock_pair(self):
        self.channel = Channel(self.store, clock=self.clock,
                               wake_limit=WakeLimit(maximum=1, window_seconds=60))
        self.clock.value = datetime(2037, 11, 10, 9, tzinfo=timezone.utc)
        self.channel.deliver(self.body(mid='future'), actor=self.owner(),
                             session_id=self.s_worker, auto_wake=True)
        self.clock.value = START
        with self.assertLogs('core.channel', level='WARNING') as logs:
            try:
                result = self.channel.deliver(self.body(mid='current'), actor=self.owner(),
                                              session_id=self.s_worker, auto_wake=True)
            except ChannelError as error:
                self.fail(f'future wake receipt blocked the current window: {error.code}')
        self.assertTrue(result['fresh'])
        self.assertTrue(any('future' in line for line in logs.output))

    def test_wake_rollback_tolerance_24_25_and_26_hours(self):
        self.channel = Channel(self.store, clock=self.clock,
                               wake_limit=WakeLimit(maximum=2, window_seconds=60))
        self.channel.deliver(self.body(mid='first'), actor=self.owner(),
                             session_id=self.s_worker, auto_wake=True)
        pair = pair_id(self.lead, self.worker)
        for hours in (24, 25, 26):
            with self.subTest(hours=hours):
                self.clock.value = START - timedelta(hours=hours)
                window, _ = self.channel._window(pair)
                expected = START if hours <= 25 else self.clock.value
                self.assertEqual(window, expected.isoformat().replace('+00:00', 'Z'))

    def test_wake_rollback_warnings_are_rate_limited_per_pair(self):
        self.channel.deliver(self.body(mid='first'), actor=self.owner(),
                             session_id=self.s_worker, auto_wake=True)
        self.clock.advance(-61)
        pair = pair_id(self.lead, self.worker)
        with patch('core.limits._clock.monotonic', return_value=100):
            with self.assertLogs('core.channel', level='WARNING') as logs:
                for _ in range(100):
                    self.channel._window(pair)
            self.assertEqual(len(logs.output), 1)
        with patch('core.limits._clock.monotonic', return_value=700):
            with self.assertLogs('core.channel', level='WARNING') as logs:
                self.channel._window(pair)
            self.assertEqual(len(logs.output), 1)
            self.assertIn('suppressed=99', logs.output[0])

    def test_failed_delivery_does_not_consume_the_auto_wake_allowance(self):
        self.channel = Channel(self.store, clock=self.clock,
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
