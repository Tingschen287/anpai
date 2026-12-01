"""Live stream events for bot writes and decision expiry (fix/trial-live-events).

One subscription receives bot.created, bot.updated and decision.expired; what the stream delivers
is the same record a replay from the cursor returns, and it validates against the StreamEvent
contract. Idempotent replays, stale If-Match, failed writes and repeated expiry add no event; an
answer that arrives after expiry is refused with 409 CONFLICT and the message 决定已过期.
"""
import json
import socket
import struct
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from core.api import APIError, LocalService
from core.backend import Backend, Connector, ledger
from core.backend.decisions import expire_decision, expire_due
from core.backend.redact import decision_history
from core.backend.registry import LOCAL
from core.identity import ProofAuthority
from contracts.mock_service import validate

BOT = {'name': 'lead', 'avatar': 'L', 'type': 'lead', 'mode': 'resident',
       'executors': [{'cli': 'script', 'model': 'fixture', 'effort': 'low'}], 'studio': 'm1',
       'brief': 'm1/brief.md', 'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
QUESTION = {'context': '继续吗？', 'options': ['继续', '停止'], 'recommend': '继续'}


class Script(Connector):
    version = 'test'

    def send(self, turn, text):
        raise AssertionError('no turn runs in this test')

    def interrupt(self, turn):
        raise AssertionError('no turn runs in this test')


class LiveEventTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / 'data'
        brief = self.dir.parent / 'workspace' / BOT['brief']
        brief.parent.mkdir(parents=True)
        brief.write_text('Synthetic job brief', encoding='utf-8')
        self.store = ledger(self.dir)
        self.addCleanup(self.store.close)
        self.store.register_principal(LOCAL, 'human', 'mac_signed')
        self.store.register_owner(LOCAL)
        self.proofs = ProofAuthority(self.store, LOCAL, b'k' * 32)
        self.backend = Backend(self.store, self.dir, {'script': Script()}, self.proofs).start()
        self.addCleanup(self.backend.close)
        self.cursor = 0

    def call(self, op, body=None, headers=None, key=None, **params):
        headers = {'Idempotency-Key': key or uuid.uuid4().hex, **(headers or {})}
        return self.backend.handle(op, params, {}, body, headers)

    def fails(self, status, code, *args, **kwargs):
        with self.assertRaises(APIError) as caught:
            self.call(*args, **kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))
        return caught.exception

    def receive(self):
        """What one subscription is pushed next: the WS handler pages the same source."""
        items = self.backend.events.page(self.cursor, 100)['items']
        for item in items:
            validate({'$ref': '#/components/schemas/StreamEvent'}, item)
        self.cursor = items[-1]['seq'] if items else self.cursor
        return items

    def question(self):
        return self.call('post_decisions', QUESTION)[1]

    def signed(self, decision):
        """The window signs while the decision is open; the request may reach the service later."""
        proof = self.proofs.issue(b'peer', uuid.uuid4().hex, decision['id'], '继续')['proof']
        return {'answer': '继续', 'proof': proof}

    def assertReplayMatches(self, pushed):
        """Replaying from the start, one record per page, returns exactly what was pushed, and the
        ledger rows are those records."""
        replayed, after = [], 0
        while True:
            page = self.backend.events.page(after, 1)
            replayed += page['items']
            if page['next_after'] is None:
                break
            after = page['next_after']
        self.assertEqual(replayed, pushed)
        self.assertEqual([{'version': 1, **row} for row in self.store.stream_events()['items']], pushed)
        self.assertEqual([e['seq'] for e in replayed], list(range(1, len(pushed) + 1)))

    def test_same_websocket_receives_all_three_new_events_and_replays(self):
        service = LocalService(self.dir.parent / 'api', backend=self.backend,
                               events=self.backend.events).start()
        self.addCleanup(service.close)
        snapshot = self.backend.events.snapshot()
        client = socket.create_connection(service.address, timeout=5)
        self.addCleanup(client.close)
        client.sendall((f'GET /v1/stream?epoch={snapshot["epoch"]}&after={snapshot["high_watermark"]} HTTP/1.1\r\n'
                        f'Host: {service.authority}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                        'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\n'
                        f'Authorization: Bearer {service.token}\r\n\r\n').encode())
        handshake = b''
        while not handshake.endswith(b'\r\n\r\n'):
            part = client.recv(1)
            if not part:
                raise EOFError('websocket handshake closed')
            handshake += part
        self.assertIn(b' 101 ', handshake)

        def exact(size):
            result = b''
            while len(result) < size:
                part = client.recv(size - len(result))
                if not part:
                    raise EOFError('websocket closed')
                result += part
            return result

        def read_event():
            header = exact(2)
            size = header[1] & 127
            if size == 126:
                size = struct.unpack('!H', exact(2))[0]
            elif size == 127:
                size = struct.unpack('!Q', exact(8))[0]
            return json.loads(exact(size))

        _, created = self.call('post_bots', BOT)
        _, updated = self.call('put_bots_id', {**BOT, 'name': 'lead-2'},
                               {'If-Match': '"1"'}, id=created['id'])
        decision = self.question()
        expired = expire_decision(self.backend, decision['id'])
        received = [read_event() for _ in range(4)]
        replay = self.backend.events.page(snapshot['high_watermark'], 100, snapshot['epoch'])['items']
        self.assertEqual(received, replay)
        self.assertEqual([event['type'] for event in received],
                         ['bot.created', 'bot.updated', 'decision.created', 'decision.expired'])
        self.assertEqual([received[i]['data'] for i in (0, 1, 3)], [created, updated, expired])
        for event in received:
            validate({'$ref': '#/components/schemas/StreamEvent'}, event)

    def test_one_subscription_receives_bot_create_and_update(self):
        status, bot = self.call('post_bots', BOT, key='create')
        self.assertEqual((status, bot['version']), (201, 1))
        pushed = self.receive()
        self.assertEqual([(e['type'], e['data']) for e in pushed], [('bot.created', bot)])
        self.assertEqual(self.call('post_bots', BOT, key='create')[1], bot)  # idempotent replay
        self.fails(400, 'INVALID_REQUEST', 'post_bots', {**BOT, 'unexpected': True}, key='invalid')
        self.fails(409, 'IDEMPOTENCY_CONFLICT', 'post_bots', {**BOT, 'name': 'other'}, key='create')
        changed = {**BOT, 'name': 'lead-2'}
        status, bot2 = self.call('put_bots_id', changed, {'If-Match': '"1"'}, key='update', id=bot['id'])
        self.assertEqual((status, bot2['version'], bot2['name']), (200, 2, 'lead-2'))
        pushed += self.receive()
        self.assertEqual([(e['type'], e['data']) for e in pushed[1:]], [('bot.updated', bot2)])
        self.assertEqual(self.call('put_bots_id', changed, {'If-Match': '"1"'}, key='update', id=bot['id'])[1], bot2)
        self.fails(409, 'CONFLICT', 'put_bots_id', changed, {'If-Match': '"1"'}, id=bot['id'])  # stale If-Match
        self.fails(404, 'NOT_FOUND', 'put_bots_id', changed, {'If-Match': '"1"'}, id='missing')
        self.fails(400, 'INVALID_REQUEST', 'put_bots_id', {**changed, 'unexpected': True}, {'If-Match': '"2"'}, id=bot['id'])
        self.assertEqual(self.backend.events.snapshot()['objects']['bots'], [bot2])
        self.assertReplayMatches(pushed)

    def test_expiry_publishes_once_and_keeps_the_answer(self):
        unanswered = self.question()
        pushed = self.receive()
        self.assertEqual([e['type'] for e in pushed], ['decision.created'])
        expired = expire_decision(self.backend, unanswered['id'])
        pushed += self.receive()
        self.assertEqual([(e['type'], e['data']) for e in pushed[1:]], [('decision.expired', expired)])
        self.assertEqual((expired['state'], expired['answer']), ('expired', None))
        for _ in range(2):  # repeated expiry, through the sweep as well, adds nothing
            expire_decision(self.backend, unanswered['id'])
            self.assertEqual(expire_due(self.backend, 0), [])
            self.assertEqual(self.receive(), [])

        answered = self.question()
        pushed += self.receive()
        status, receipt = self.call('post_decisions_id_answer', self.signed(answered), key='answer', id=answered['id'])
        self.assertEqual((status, receipt['state']), (201, 'answered'))
        pushed += self.receive()
        self.assertEqual([e['type'] for e in pushed[-1:]], ['decision.answered'])
        expired = expire_decision(self.backend, answered['id'])
        pushed += self.receive()
        kind, data = pushed[-1]['type'], pushed[-1]['data']
        self.assertEqual((kind, data), ('decision.expired', expired))
        self.assertEqual((data['state'], data['answer'], data['answered_by'], data['answered_via']),
                         ('expired', '继续', LOCAL, 'mac_signed'))
        self.assertEqual(expire_decision(self.backend, answered['id']), expired)
        self.assertEqual(self.receive(), [])

        late = self.question()
        pushed += self.receive()
        pending = self.signed(late)
        expire_decision(self.backend, late['id'])
        pushed += self.receive()
        for key in ('late', 'late-again'):
            rejected = self.fails(409, 'CONFLICT', 'post_decisions_id_answer', pending, key=key, id=late['id'])
            self.assertEqual(rejected.message, '决定已过期')
        late_record = self.store.get_decision(late['id'])
        self.assertEqual((late_record['state'], late_record['answer']), ('expired', None))
        self.assertEqual([e['type'] for e in self.backend.events.page(0, 100)['items']
                          if e['data'].get('id') == late['id']], ['decision.created', 'decision.expired'])
        self.assertEqual(self.receive(), [])
        self.assertReplayMatches(pushed)

    def test_executed_decision_cannot_expire_or_publish_an_event(self):
        decision = self.question()
        self.receive()
        self.call('post_decisions_id_answer', self.signed(decision), key='answer-executed', id=decision['id'])
        self.receive()
        self.store.mark_decision_executed(decision['id'])
        with self.assertRaises(APIError) as caught:
            expire_decision(self.backend, decision['id'])
        self.assertEqual((caught.exception.status, caught.exception.code), (409, 'CONFLICT'))
        self.assertEqual(self.store.get_decision(decision['id'])['state'], 'executed')
        self.assertEqual(self.receive(), [])

    def test_sweep_publishes_the_same_expiry_event(self):
        """The service TTL thread and the trial clock both go through expire_due."""
        swept = self.question()
        self.receive()
        self.assertEqual([d['id'] for d in expire_due(self.backend, 0)], [swept['id']])
        pushed = self.receive()
        self.assertEqual([(e['type'], e['data']['state']) for e in pushed], [('decision.expired', 'expired')])
        self.assertEqual(pushed[0]['data'], self.store.get_decision(swept['id']))
        self.assertEqual(expire_due(self.backend, 0), [])
        self.assertEqual(self.receive(), [])

    def test_late_signed_action_has_no_gate_or_delivery_effect(self):
        body = {**QUESTION, 'action': {'target': {'kind': 'core'}, 'action': 'notify',
                                       'arguments': {'text': 'synthetic action'}},
                'action_approve_option': '继续'}
        decision = self.call('post_decisions', body)[1]
        pending = self.signed(decision)
        expire_decision(self.backend, decision['id'])
        with (patch.object(self.backend, 'record_decision_gate') as gate,
              patch.object(self.backend.inbox.ledger, 'enqueue') as enqueue,
              patch.object(self.proofs, 'consume', wraps=self.proofs.consume) as consume):
            error = self.fails(409, 'CONFLICT', 'post_decisions_id_answer', pending,
                               id=decision['id'])
        self.assertEqual(error.message, '决定已过期')
        gate.assert_not_called()
        enqueue.assert_not_called()
        consume.assert_not_called()
        self.assertEqual(self.store.get_decision(decision['id'])['state'], 'expired')

    def test_late_answer_on_an_answered_decision_keeps_the_plain_conflict(self):
        decision = self.question()
        first, second = self.signed(decision), self.signed(decision)
        self.assertEqual(self.call('post_decisions_id_answer', first, key='first', id=decision['id'])[0], 201)
        self.receive()
        rejected = self.fails(409, 'CONFLICT', 'post_decisions_id_answer', second, key='second', id=decision['id'])
        self.assertEqual(rejected.message, 'CONFLICT')
        self.assertEqual(self.receive(), [])

    def test_expired_payload_is_redacted_like_other_decision_events(self):
        """Page delivery runs decision_history on the expired record, as for created and answered:
        the window's bearer is gone and a credential issued since is masked."""
        secret, issued = 'synthetic-window-opaque-marker', 'a' * 42 + 'A'
        action = {'target': {'kind': 'core'}, 'action': 'notify', 'arguments': {'text': secret}}
        with patch.object(self.backend.identities, 'redaction_values', return_value=(secret,)):
            decision = self.call('post_decisions', {**QUESTION, 'context': f'继续 {secret} {issued}',
                                                    'action': action, 'action_approve_option': '继续'})[1]
            self.receive()
            self.call('post_decisions_id_answer', self.signed(decision), key='answer', id=decision['id'])
            answered = self.receive()[0]
            expire_decision(self.backend, decision['id'])
            event = self.receive()[0]
            page = json.dumps(self.backend.events.page(0, 100), ensure_ascii=False)
            snapshot = self.backend.events.snapshot()['objects']['decisions'][0]
        raw = self.store.get_decision(decision['id'])
        self.assertIn(issued, raw['context'])
        self.assertEqual((answered['type'], event['type']), ('decision.answered', 'decision.expired'))
        self.assertEqual(event['data'], decision_history(raw, (secret,)))
        self.assertEqual(event['data']['context'], snapshot['context'])
        for value in (secret, issued):
            self.assertNotIn(value, page)


if __name__ == '__main__':
    unittest.main()
