"""Backend on a real SQLite ledger: handlers, connector reports, recovery and the service entry."""
import hashlib
import http.client
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, Connector, ledger
from core.backend.sessions import InterruptNotDispatched, record_process

ROOT = Path(__file__).resolve().parents[3]
BOT = {'name': 'lead', 'avatar': 'L', 'type': 'lead', 'mode': 'resident',
       'executors': [{'cli': 'script', 'model': 'fixture', 'effort': 'low'}], 'studio': 'm1',
       'brief': 'm1/brief.md', 'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}


class Script(Connector):
    """Test double: keeps each turn so the test itself drives the connector's reports."""
    version, capabilities = 'test', {'interrupt': True}
    supervisor_capabilities = frozenset({'conversation', 'decision', 'task', 'dispatch', 'ledger_read_once'})

    def __init__(self):
        self.sent, self.interrupted = [], []

    def start(self, session, executor):
        return 'native-' + session['id']

    def send(self, turn, text):
        self.sent.append((turn, text))
        if text.rsplit('\n\n', 1)[-1] == 'crash':
            raise RuntimeError('connector crashed after taking the turn')

    def interrupt(self, turn):
        self.interrupted.append(turn)


class Proofs:
    """Stand-in for the signed bridge: one fixed single-use proof bound to the owner."""
    def __init__(self):
        self.used = set()

    def consume_resume(self, proof, principal, session_id, lease_id, generation):
        if proof != 'p' * 32 or (proof, session_id) in self.used:
            raise APIError(403, 'HUMAN_PROOF_REQUIRED')
        self.used.add((proof, session_id))
        return 'owner'


class BackendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.script = Path(tmp.name) / 'data', Script()
        brief = self.dir.parent / 'workspace' / BOT['brief']
        brief.parent.mkdir(parents=True)
        brief.write_text('Synthetic job brief', encoding='utf-8')
        self.open()

    def open(self, cli='script'):
        self.store = ledger(self.dir)
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.dir, {cli: self.script}, Proofs()).start()
        self.addCleanup(self.backend.close)

    def call(self, op, body=None, headers=None, query=None, key=None, **params):
        headers = {'Idempotency-Key': key or uuid.uuid4().hex, **(headers or {})}
        return self.backend.handle(op, params, query or {}, body, headers)

    def fails(self, status, code, *args, **kwargs):
        with self.assertRaises(APIError) as caught:
            self.call(*args, **kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))

    def session(self, bot=None):
        bot = bot or self.call('post_bots', BOT)[1]
        return self.call('post_sessions', {'bot_id': bot['id'], 'workdir': 'm1'})[1]

    def lease(self, s, holder='window'):
        view = self.call('post_session_lease_acquire', {'holder': holder}, id=s['id'])[1]
        return {'X-Anpai-Lease': view['lease_id'], 'X-Anpai-Fence': str(view['generation'])}

    def message(self, s, text, mid=None):
        ref = self.call('post_v1_content', {'text': text, 'media_type': 'text/plain'})[1]
        return {'mid': mid or uuid.uuid4().hex, 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question', 'body_ref': ref}

    def send(self, s, fence, text='hi', key=None, mid=None):
        return self.call('post_sessions_id_messages', self.message(s, text, mid), fence, key=key, id=s['id'])[1]

    def state(self, s, receipt):
        return self.call('get_session_turn', id=s['id'], turn_id=receipt['turn']['id'])[1]['state']

    def history(self, s):
        return self.call('get_v1_sessions_id_messages', id=s['id'])[1]['items']

    def stream(self, after=0):
        return self.backend.events.page(after, 100)['items']

    def test_dispatch_status_and_closed_routes(self):
        self.fails(501, 'NOT_IMPLEMENTED', 'no_such_operation')
        self.assertIn('post_sessions_id_messages', self.backend.operations)
        if 'post_decisions_id_answer' not in self.backend.operations:
            self.fails(403, 'HUMAN_PROOF_REQUIRED', 'post_decisions_id_answer', {}, id='d')
        unproven = Backend(self.store, self.dir)
        with self.assertRaises(APIError) as caught:
            unproven.handle('post_session_resume', {'id': 's'}, {}, {'lease_id': 'l', 'generation': 1,
                            'confirm': True, 'proof': 'p' * 32}, {'Idempotency-Key': 'k'})
        self.assertEqual(caught.exception.code, 'HUMAN_PROOF_REQUIRED')
        status = self.call('get_status')[1]
        self.assertEqual([c['id'] for c in status['connectors']], ['script'])
        self.assertEqual(status['connectors'][0]['capabilities']['interrupt'], True)
        self.assertTrue(status['connectors'][0]['capabilities']['service_lease_required'])
        self.fails(403, 'FORBIDDEN', 'get_sessions', headers={'X-Anpai-Session': 'bot'})

    def test_bot_versions_lock_sessions_and_reject_stale_writes(self):  # 02, 14
        key = uuid.uuid4().hex
        status, bot = self.call('post_bots', BOT, key=key)
        self.assertEqual((status, bot['version'], bot['name']), (201, 1, 'lead'))
        self.assertEqual(self.call('post_bots', BOT, key=key)[1], bot)
        self.fails(409, 'IDEMPOTENCY_CONFLICT', 'post_bots', {**BOT, 'name': 'other'}, key=key)
        self.fails(400, 'INVALID_REQUEST', 'post_bots', {**BOT, 'unexpected': True})
        self.fails(400, 'INVALID_REQUEST', 'post_bots', {**BOT, 'listen': {'version': 1, 'rules': [{'match': {}, 'route': 'wake'}]}})
        s1, changed = self.session(bot), {**BOT, 'name': 'lead-2'}
        status, bot2 = self.call('put_bots_id', changed, {'If-Match': '"1"'}, id=bot['id'])
        self.assertEqual((status, bot2['version'], bot2['name']), (200, 2, 'lead-2'))
        self.fails(409, 'CONFLICT', 'put_bots_id', changed, {'If-Match': '"1"'}, id=bot['id'])
        self.fails(400, 'INVALID_REQUEST', 'put_bots_id', changed, {'If-Match': '2'}, id=bot['id'])
        self.fails(404, 'NOT_FOUND', 'put_bots_id', changed, {'If-Match': '"1"'}, id='missing')
        s2 = self.session(bot2)
        self.assertEqual((s1['bot_version'], s2['bot_version']), (1, 2))
        self.assertEqual(self.call('get_bots_id', id=bot['id'])[1], bot2)
        self.assertEqual(self.call('get_bots', query={'limit': '1'})[1], {'items': [bot2], 'next_after': None})
        sessions = self.call('get_sessions', query={'limit': '1', 'bot': bot['id']})[1]
        self.assertEqual((sessions['items'][0]['id'], sessions['next_after']), (s1['id'], 1))
        objects = self.backend.events.snapshot()['objects']
        self.assertEqual((objects['bots'], [s['bot_version'] for s in objects['sessions']]), ([bot2], [1, 2]))

    def test_content_is_filtered_hashed_and_authorized(self):
        fixture = json.loads((ROOT / 'contracts/security.fixtures.json').read_text())['external_text']
        ref = self.call('post_v1_content', {'text': fixture['input'], 'media_type': 'text/plain'})[1]
        self.assertEqual(ref['sha256'], hashlib.sha256(fixture['redacted'].encode()).hexdigest())
        self.assertEqual(self.call('get_v1_content_sha256', sha256=ref['sha256'])[1],
                         {'body_ref': ref, 'text': fixture['redacted'], 'media_type': 'text/plain'})
        self.fails(404, 'NOT_FOUND', 'get_v1_content_sha256', sha256='0' * 64)
        self.fails(400, 'INVALID_REQUEST', 'post_v1_content', {'text': '\ud800', 'media_type': 'text/plain'})
        foreign = hashlib.sha256(b'foreign').hexdigest()
        self.store.put_content(foreign, 'content/foreign.txt', 'another-principal')
        self.fails(403, 'FORBIDDEN', 'get_v1_content_sha256', sha256=foreign)
        (self.dir / ref['path']).write_text('tampered')
        self.fails(409, 'CONFLICT', 'get_v1_content_sha256', sha256=ref['sha256'])

    def test_send_without_connector_fails_visibly_and_delivers_once(self):  # 06, 14
        # A ledger may still have a session created before the executor went away.
        s = self.session(self.call('post_bots', {**BOT, 'type': 'worker'})[1])
        del self.backend.connectors['script']
        fence, key = self.lease(s), uuid.uuid4().hex
        first = self.send(s, fence, 'hello', key=key, mid='m-1')
        self.assertEqual((first['turn']['state'], first['message']['from'], first['message']['trust']), ('running', 'local', 'owner'))
        self.assertEqual(self.state(s, first), 'failed')
        self.assertEqual(self.send(s, fence, 'hello', key=key, mid='m-1'), first)
        self.fails(409, 'IDEMPOTENCY_CONFLICT', 'post_sessions_id_messages', self.message(s, 'hello', 'm-2'), fence, key=key, id=s['id'])
        self.fails(409, 'CONFLICT', 'post_sessions_id_messages', self.message(s, 'x', 'm-1'), fence, id=s['id'])
        body = self.message(s, 'next')
        self.fails(409, 'CONFLICT', 'post_sessions_id_messages', body, {'X-Anpai-Lease': 'stale', 'X-Anpai-Fence': '1'}, id=s['id'])
        self.fails(400, 'INVALID_REQUEST', 'post_sessions_id_messages', body, id=s['id'])
        foreign = hashlib.sha256(b'foreign').hexdigest()
        self.store.put_content(foreign, 'content/foreign.txt', 'another-principal')
        for ref, status in (({**body['body_ref'], 'path': 'content/other.txt'}, 400), ({**body['body_ref'], 'path': '../escape'}, 400),
                            ({'path': 'content/foreign.txt', 'sha256': foreign}, 403), ({**body['body_ref'], 'sha256': '0' * 64}, 404)):
            with self.subTest(ref=ref), self.assertRaises(APIError) as caught:
                self.call('post_sessions_id_messages', {**body, 'body_ref': ref}, fence, id=s['id'])
            self.assertEqual(caught.exception.status, status)
        second = self.call('post_sessions_id_messages', body, fence, id=s['id'])[1]
        self.assertEqual(self.state(s, second), 'failed')
        self.assertEqual([m['message']['mid'] for m in self.history(s)], ['m-1', body['mid']])
        errors = [e['data']['payload'] for e in self.stream() if e['type'] == 'session.turn_event']
        self.assertEqual(errors, [{'code': 'CONNECTOR_NOT_CONFIGURED', 'cli': 'script',
                                   'reason': 'script: no connector is registered'}] * 2)
        states = [e['data']['state'] for e in self.stream() if e['type'] == 'session.state']
        self.assertEqual(states, ['idle', 'busy', 'idle', 'busy', 'idle'])

    def test_bot_forward_uses_channel_identity_hops_and_idempotency(self):  # 07, 14
        sender = self.session(self.call('post_bots', {**BOT, 'type': 'worker'})[1])
        source = self.session()
        target = self.session()
        sent = self.send(source, self.lease(source), 'forward me', mid='source-mid')
        body = {'mid': 'forward-mid', 'thread': sent['message']['thread'], 'to': target['bot_id'],
                'kind': 'receipt', 'body_ref': sent['message']['body_ref']}
        headers = {'X-Anpai-Session': self.backend.identities.token(sender['id'])}
        self.fails(403, 'FORBIDDEN', 'post_messages_mid_forward', body, headers,
                   key='forward-key', mid='source-mid')
        self.store.register_principal('session:' + sender['id'], 'bot', 'session')
        self.store.grant_content(sent['message']['body_ref']['sha256'], 'session:' + sender['id'])
        status, first = self.call('post_messages_mid_forward', body, headers,
                                  key='forward-key', mid='source-mid')
        self.assertEqual(status, 201)
        self.assertEqual((first['message']['from'], first['message']['to'], first['message']['hop']),
                         (sender['bot_id'], target['bot_id'], 1))
        self.assertEqual((first['session_id'], first['fresh']), (target['id'], True))
        self.assertEqual(self.call('post_messages_mid_forward', body, headers,
                                   key='forward-key', mid='source-mid'), (201, first))
        replay = self.call('post_messages_mid_forward', body, headers,
                           key='another-key', mid='source-mid')[1]
        self.assertFalse(replay['fresh'])
        self.assertEqual([item['message']['mid'] for item in self.history(target)], ['forward-mid'])
        self.fails(409, 'IDEMPOTENCY_CONFLICT', 'post_messages_mid_forward',
                   {**body, 'kind': 'notice'}, headers, key='forward-key', mid='source-mid')
        self.fails(400, 'INVALID_REQUEST', 'post_messages_mid_forward',
                   {**body, 'from': 'forged'}, headers, mid='source-mid')
        self.fails(403, 'FORBIDDEN', 'post_messages_mid_forward', body, mid='source-mid')
        self.fails(404, 'NOT_FOUND', 'post_messages_mid_forward', body, headers,
                   key='missing-source', mid='missing')

    def test_turn_duration_is_atomic_and_replays_with_the_original_turn_identity(self):
        now = ['2026-12-15T00:00:00Z']
        self.enterContext(patch.object(self.store, '_turn_clock', lambda: now[0], create=True))
        session = self.session()
        fence = self.lease(session)
        message = self.message(session, 'synthetic question')
        self.fails(400, 'INVALID_REQUEST', 'post_sessions_id_messages',
                   {**message, 'duration_ms': 1, 'duration_source': 'native'}, fence, id=session['id'])
        _, receipt = self.call('post_sessions_id_messages', message, fence, id=session['id'])
        turn = self.script.sent[-1][0]
        self.assertNotIn('duration_ms', receipt['turn'])
        turn.output('synthetic reply\n')
        spoof = {'ended_at': now[0], 'duration_ms': 1, 'duration_source': 'native'}
        turn.event('tool_result', spoof)
        now[0] = '2026-12-15T00:01:12.400Z'
        expected = {'ended_at': now[0], 'duration_ms': 72400, 'duration_source': 'service'}

        append = self.store.append_stream_event

        def fail_before_commit(kind, data):
            if kind == 'session.state' and data['state'] == 'idle':
                self.assertEqual(self.store.get_turn(turn.id), {**receipt['turn'], **expected, 'state': 'succeeded'})
                raise RuntimeError('synthetic settlement failure')
            return append(kind, data)

        with patch.object(self.store, 'append_stream_event', fail_before_commit):
            with self.assertRaisesRegex(RuntimeError, 'synthetic settlement failure'):
                turn.finish('succeeded', spoof)
        self.assertEqual(self.store.get_turn(turn.id), receipt['turn'])
        self.assertFalse(any(e['type'] == 'session.turn_event' and e['data']['kind'] == 'done'
                             for e in self.stream()))

        self.assertTrue(turn.finish('succeeded', spoof))
        now[0] = '2026-12-15T01:00:00Z'
        self.assertFalse(turn.finish('failed', spoof))
        self.assertFalse(turn.stopped('execution_stopped', {}))
        turn.output('synthetic late text\n')
        route = {'id': session['id'], 'turn_id': turn.id}
        status = self.call('get_session_turn', **route)[1]
        self.assertEqual(status, {**receipt['turn'], **expected, 'state': 'succeeded'})
        events = [e['data'] for e in self.stream() if e['type'] == 'session.turn_event']
        self.assertEqual([(e['kind'], e['late']) for e in events],
                         [('tool_result', False), ('done', False), ('error', True)])
        for event in events:
            self.assertEqual((event['session_id'], event['turn_id']), (session['id'], turn.id))
            if event['kind'] != 'tool_result':
                self.assertFalse(spoof.keys() & event['payload'].keys())
        self.assertEqual(events[0]['payload'], spoof)
        self.assertEqual({k: events[1][k] for k in expected}, expected)
        self.assertTrue(all('duration_ms' not in e for e in (events[0], events[2])))
        other = self.session(self.store.get_bot(session['bot_id']))
        self.fails(404, 'NOT_FOUND', 'get_session_turn', id=other['id'], turn_id=turn.id)
        following = self.send(session, fence)
        self.assertNotIn('duration_ms', following['turn'])

        self.backend.close()
        self.store.close()
        self.open()
        links = {item['turn_id'] for item in self.history(session)}
        self.assertEqual(links, {turn.id, following['turn']['id']})
        self.assertEqual(self.call('get_session_turn', **route)[1], status)
        self.assertEqual([e['data'] for e in self.stream()
                          if e['type'] == 'session.turn_event' and e['data']['kind'] == 'done'], [events[1]])
        restarted = self.call('get_session_turn', id=session['id'], turn_id=following['turn']['id'])[1]
        self.assertEqual(restarted['state'], 'unknown')
        self.assertFalse(expected.keys() & restarted.keys())

    def test_turn_duration_is_finalized_only_on_confirmed_stop_or_failure(self):
        now = ['2026-12-15T00:00:00Z']
        self.enterContext(patch.object(self.store, '_turn_clock', lambda: now[0], create=True))
        session = self.session()
        fence = self.lease(session)
        self.send(session, fence)
        turn = self.script.sent[-1][0]
        self.call('post_sessions_id_interrupt', None, fence, id=session['id'])
        now[0] = '2026-12-15T00:00:04.250Z'
        self.assertFalse(turn.finish('succeeded', {'duration_ms': 1}))
        self.assertEqual(self.store.get_turn(turn.id)['state'], 'cancel_pending')
        self.assertNotIn('duration_ms', self.store.get_turn(turn.id))
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_sessions_id_messages',
                   self.message(session, 'still stopping'), fence, id=session['id'])
        self.assertTrue(turn.stopped('cancel_receipt', {'duration_ms': 1}))
        now[0] = '2026-12-15T00:00:08Z'
        self.assertFalse(turn.stopped('execution_stopped', {}))
        stopped = self.store.get_turn(turn.id)
        self.assertEqual((stopped['state'], stopped['duration_ms'], stopped['duration_source']),
                         ('interrupted', 4250, 'service'))
        events = [e['data']['interrupted_turn'] for e in self.stream()
                  if e['type'] == 'session.state' and 'interrupted_turn' in e['data']]
        self.assertEqual(events, [stopped])

        self.send(session, fence)
        failed = self.script.sent[-1][0]
        now[0] = '2026-12-15T00:00:09Z'
        self.assertTrue(failed.finish('failed'))
        self.assertEqual(self.store.get_turn(failed.id)['duration_ms'], 1000)

        self.send(session, fence)
        unknown = self.script.sent[-1][0]
        self.call('post_sessions_id_interrupt', None, fence, id=session['id'])
        self.assertTrue(unknown.finish('unknown'))
        self.assertTrue(unknown.stopped('execution_stopped', {}))
        status = self.store.get_turn(unknown.id)
        self.assertEqual(status['state'], 'unknown')
        self.assertNotIn('duration_ms', status)

    def test_turn_duration_prefers_only_bound_trusted_native_measurements(self):
        from core.backend.sessions import NativeTurnTiming
        from core.connectors.claude import Session as CLISession, Turn as CLITurn
        from core.connectors.service import ClaudeCode

        now = ['2026-12-15T00:00:00Z']
        self.enterContext(patch.object(self.store, '_turn_clock', lambda: now[0], create=True))
        session = self.session()
        fence = self.lease(session)
        cases = [
            ({'duration_ms': 70000}, 70000, 'native'),
            ({'started_at_ms': 1000, 'ended_at_ms': 71000}, 70000, 'native'),
            ({'session_id': 'different-session', 'duration_ms': 70000}, 72000, 'service'),
            ({'turn_id': 'different-turn', 'duration_ms': 70000}, 72000, 'service'),
            ({'started_at_ms': 71000, 'ended_at_ms': 1000}, 72000, 'service'),
            ({'started_at_ms': -1, 'ended_at_ms': 70000}, 72000, 'service'),
            *[({'duration_ms': value}, 72000, 'service')
              for value in (-1, True, float('inf'), float('nan'), 2**63, '70', 70.5, None)],
        ]
        cases.extend([
            ({'duration_ms': 70000, 'ended_at': None}, 70000, 'native'),
            ({'duration_ms': 70000, 'handle_id': 'different-turn'}, 72000, 'service'),
        ])
        for candidate, duration, source in cases:
            with self.subTest(candidate=candidate):
                now[0] = '2026-12-15T00:00:00Z'
                self.send(session, fence)
                turn = self.script.sent[-1][0]
                fields = dict(candidate)
                ended_at = fields.pop('ended_at', '2026-12-15T00:01:12Z')
                handle = CLITurn(fields.pop('handle_id', turn.id), CLISession(session['id'], '.', None))
                handle.native_timing = NativeTurnTiming(**({'session_id': session['id'], 'turn_id': turn.id} | fields))
                handle.state = 'succeeded'
                handle.events.put({'type': 'session.turn_event', 'data': {
                    'kind': 'done', 'payload': {'duration_ms': 1, 'duration_source': 'native', 'duration': 70},
                }})
                handle.events.put(None)
                handle.drained.set()
                now[0] = ended_at
                ClaudeCode._pump(turn, handle)
                status = self.store.get_turn(turn.id)
                self.assertEqual((status['duration_ms'], status['duration_source']), (duration, source))
                self.assertEqual(status.get('ended_at'), now[0])

    def test_turn_duration_omits_invalid_service_clock_without_native_measurement(self):
        now = ['2026-12-15T00:00:00Z']
        self.enterContext(patch.object(self.store, '_turn_clock', lambda: now[0], create=True))
        session = self.session()
        fence = self.lease(session)
        for invalid in ('2026-12-14T23:59:59Z', '2026-12-15T00:00:01', 'bad-clock', None):
            with self.subTest(invalid=invalid):
                now[0] = '2026-12-15T00:00:00Z'
                self.send(session, fence)
                turn = self.script.sent[-1][0]
                now[0] = invalid
                self.assertTrue(turn.finish('succeeded'))
                status = self.store.get_turn(turn.id)
                self.assertEqual(status['state'], 'succeeded')
                self.assertFalse({'ended_at', 'duration_ms', 'duration_source'} & status.keys())

        # Receipt creation still needs a timestamp if the turn clock is unavailable.
        now[0] = None
        receipt = self.send(session, fence)
        self.assertTrue(receipt['turn']['started_at'].endswith('Z'))
        turn = self.script.sent[-1][0]
        self.assertTrue(turn.finish('succeeded'))
        self.assertNotIn('duration_ms', self.store.get_turn(turn.id))

    def test_output_streams_by_line_then_becomes_the_reply(self):  # 03, 15
        s = self.session()
        self.assertEqual(s['cli_session_id'], 'native-' + s['id'])
        receipt = self.send(s, self.lease(s), 'question')
        turn, text = self.script.sent[-1]
        digest = hashlib.sha256(b'Synthetic job brief').hexdigest()
        self.assertEqual(text, f'岗位说明 · Bot v1 · SHA-256 {digest}\nSynthetic job brief\n\nquestion')
        self.assertTrue(turn.writable())
        mark = self.stream()[-1]['seq']
        turn.output('中文\n第二')
        turn.output('行🙂 password=abc')
        turn.event('usage', {'input_tokens': 3})
        turn.finish('succeeded', {'result': 'ok'})
        events = self.stream(mark)
        outputs = [(e['data']['chunk'], e['data']['offset'], e['data']['late']) for e in events if e['type'] == 'session.output']
        self.assertEqual(outputs, [('中文\n', 0, False), ('第二行🙂 password=[REDACTED]', 7, False)])
        turn_events = [e['data'] for e in events if e['type'] == 'session.turn_event']
        self.assertEqual([(e['kind'], e['late']) for e in turn_events], [('usage', False), ('done', False)])
        self.assertEqual(turn_events[0]['payload'], {'input_tokens': 3, 'output_tokens': None, 'context_used': None, 'context_size': None})
        self.assertEqual((self.state(s, receipt), turn.writable()), ('succeeded', False))
        reply = self.history(s)[-1]['message']
        self.assertEqual((reply['from'], reply['to'], reply['kind'], reply['trust']), (s['bot_id'], 'local', 'handoff', 'owner'))
        self.assertEqual(self.call('get_v1_content_sha256', sha256=reply['body_ref']['sha256'])[1]['text'],
                         '中文\n第二行🙂 password=[REDACTED]')

    def test_output_hides_secrets_split_across_chunks_and_lines(self):  # D9
        s = self.session()
        self.send(s, self.lease(s), 'question')
        turn = self.script.sent[-1][0]
        key = 'sk-' + 'a' * 24
        ant = 'sk-ant-' + 'b' * 24
        body = 'MIIEPRIVATEDATAaaaa'
        pem = '-----BEGIN RSA PRIVATE KEY-----\n' + body + '\n-----END RSA PRIVATE KEY-----\n'
        blob = 'ask-for notes.txt\nnote ' + key + ' ' + ant + '\n' + pem + 'done\n'
        mark = self.stream()[-1]['seq']

        def published():
            return ''.join(e['data']['chunk'] for e in self.stream(mark) if e['type'] == 'session.output')

        for index in range(0, len(blob), 4):
            turn.output(blob[index:index + 4])
            self.assertNotIn(key, published())
            self.assertNotIn(ant, published())
            self.assertNotIn(body, published())
        turn.output('tail-without-newline ' + key)
        turn.finish('succeeded', {'result': 'ok'})
        text = self.call('get_v1_content_sha256', sha256=self.history(s)[-1]['message']['body_ref']['sha256'])[1]['text']
        surface = published() + text
        for secret in (key, ant, body):
            self.assertNotIn(secret, surface)
        self.assertIn('ask-for notes.txt', text)
        self.assertIn('done', text)
        self.assertIn('[REDACTED]', text)

    def test_interrupt_needs_receipt_and_late_events_never_succeed(self):  # 08
        s = self.session()
        fence = self.lease(s)
        receipt = self.send(s, fence, 'long')
        turn = self.script.sent[-1][0]
        turn.output('partial\n')
        self.assertEqual(self.call('post_sessions_id_interrupt', None, fence, id=s['id'])[0], 201)
        self.assertEqual((self.state(s, receipt), self.script.interrupted), ('cancel_pending', [turn]))
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_sessions_id_messages', self.message(s, 'too early'), fence, id=s['id'])
        turn.output('late\n')
        turn.finish('succeeded')
        self.assertEqual(self.state(s, receipt), 'cancel_pending')
        self.assertTrue(turn.stopped('cancel_receipt', {'subtype': 'error_during_execution'}))
        self.assertEqual(self.state(s, receipt), 'interrupted')
        turn.output('after receipt')
        mine = [(e['type'], e['data']['late']) for e in self.stream() if e['data'].get('turn_id') == receipt['turn']['id']]
        self.assertEqual(mine, [('session.output', False), ('session.output', True), ('session.turn_event', True), ('session.output', True)])
        self.fails(409, 'CONFLICT', 'post_sessions_id_interrupt', None, fence, id=s['id'])
        following = self.send(s, fence, 'next')
        self.assertNotEqual(following['turn']['id'], receipt['turn']['id'])
        self.assertEqual(self.call('get_v1_content_sha256', sha256=self.history(s)[1]['message']['body_ref']['sha256'])[1]['text'], 'partial\n')

    def test_cached_refusal_retries_original_turn_once_with_same_key(self):
        s, key = self.session(), 'same-interrupt'
        old = self.lease(s)
        receipt = self.send(s, old, 'long')
        original = self.script.sent[-1][0]
        with patch.object(self.script, 'interrupt', side_effect=InterruptNotDispatched('CONFLICT')):
            first = self.call('post_sessions_id_interrupt', None, old, key=key, id=s['id'])
        self.assertEqual(self.state(s, receipt), 'running')
        self.call('post_session_lease_release', {'lease_id': old['X-Anpai-Lease'],
                                                'generation': int(old['X-Anpai-Fence'])}, id=s['id'])
        new = self.lease(s)
        replay = self.call('post_sessions_id_interrupt', None, new, key=key, id=s['id'])
        self.assertEqual(replay, first)
        self.assertEqual(len(self.script.interrupted), 1)
        self.assertEqual((self.script.interrupted[0].id, self.script.interrupted[0].handle),
                         (original.id, (new['X-Anpai-Lease'], int(new['X-Anpai-Fence']))))
        self.call('post_sessions_id_interrupt', None, new, key=key, id=s['id'])
        self.assertEqual(len(self.script.interrupted), 1)
        self.assertTrue(original.stopped('cancel_receipt', {'stopped': True}))
        following = self.send(s, new, 'next')
        self.call('post_sessions_id_interrupt', None, new, key=key, id=s['id'])
        self.assertEqual(len(self.script.interrupted), 1)
        self.assertEqual(self.state(s, following), 'running')

    def test_first_409_interrupt_cannot_retarget_next_clients_turn(self):
        s, key = self.session(), 'first-rejected-interrupt'
        old = self.lease(s)
        receipt = self.send(s, old, 'original')
        original = self.script.sent[-1][0]
        self.call('post_session_lease_release', {'lease_id': old['X-Anpai-Lease'],
                                                'generation': int(old['X-Anpai-Fence'])}, id=s['id'])
        self.fails(409, 'CONFLICT', 'post_sessions_id_interrupt', None, old, key=key, id=s['id'])
        self.assertEqual(self.state(s, receipt), 'running')
        self.assertEqual(self.script.interrupted, [])
        original.finish('succeeded')
        new = self.lease(s, holder='terminal')
        following = self.send(s, new, 'another client')
        self.fails(409, 'CONFLICT', 'post_sessions_id_interrupt', None, new, key=key, id=s['id'])
        self.assertEqual(self.state(s, receipt), 'succeeded')
        self.assertEqual(self.state(s, following), 'running')
        self.assertEqual(self.script.interrupted, [])

    def test_first_409_interrupt_can_retry_same_turn_with_replacement_lease(self):
        s, key = self.session(), 'retry-rejected-interrupt'
        old = self.lease(s)
        receipt = self.send(s, old, 'original')
        original = self.script.sent[-1][0]
        self.call('post_session_lease_release', {'lease_id': old['X-Anpai-Lease'],
                                                'generation': int(old['X-Anpai-Fence'])}, id=s['id'])
        self.fails(409, 'CONFLICT', 'post_sessions_id_interrupt', None, old, key=key, id=s['id'])
        new = self.lease(s)
        self.assertEqual(self.call('post_sessions_id_interrupt', None, new, key=key, id=s['id'])[0], 201)
        self.assertEqual(self.state(s, receipt), 'cancel_pending')
        self.assertEqual([(t.id, t.handle) for t in self.script.interrupted],
                         [(original.id, (new['X-Anpai-Lease'], int(new['X-Anpai-Fence'])))])

    def test_first_409_without_running_turn_cannot_target_future_turn(self):
        s, key = self.session(), 'idle-interrupt'
        fence = self.lease(s)
        self.fails(409, 'CONFLICT', 'post_sessions_id_interrupt', None, fence, key=key, id=s['id'])
        following = self.send(s, fence, 'future')
        self.fails(409, 'CONFLICT', 'post_sessions_id_interrupt', None, fence, key=key, id=s['id'])
        self.assertEqual(self.state(s, following), 'running')
        self.assertEqual(self.script.interrupted, [])

    def test_cached_pending_interrupt_is_not_dispatched_twice(self):
        s, key = self.session(), 'pending-interrupt'
        fence = self.lease(s)
        receipt = self.send(s, fence, 'long')

        class Deferred:
            def defer(self, function, *args):
                self.pending = function, args
                return True

        deferred = self.backend.probe = Deferred()
        first = self.call('post_sessions_id_interrupt', None, fence, key=key, id=s['id'])
        self.assertEqual(self.call('post_sessions_id_interrupt', None, fence, key=key, id=s['id']), first)
        self.assertEqual(self.script.interrupted, [])
        self.backend.probe = None
        function, args = deferred.pending
        function(*args)
        self.assertEqual(len(self.script.interrupted), 1)
        self.assertEqual(self.state(s, receipt), 'cancel_pending')

    def test_expiry_after_enqueue_prevents_delayed_dispatch(self):
        clock = ['2030-01-01T00:00:00Z']
        with patch('core.store.sqlite._now', side_effect=lambda: clock[0]), \
             patch('core.backend.sessions.now', return_value='2030-01-01T00:00:30Z'):
            s = self.session()
            fence = self.lease(s)

            def expire_after_save(_backend, boundary):
                if boundary == 'message_saved':
                    clock[0] = '2030-01-01T00:00:30Z'

            with patch('core.backend.sessions.reached', side_effect=expire_after_save):
                receipt = self.send(s, fence, 'must not be delivered')
            self.assertEqual(self.script.sent, [])
            self.assertEqual(self.state(s, receipt), 'failed')
            self.assertEqual(len(self.history(s)), 1)

    def test_expiry_before_delayed_interrupt_does_not_send_signal(self):
        clock = ['2030-01-01T00:00:00Z']

        class Deferred:
            def defer(self, function, *args):
                self.pending = (function, args)
                return True

        with patch('core.store.sqlite._now', side_effect=lambda: clock[0]), \
             patch('core.backend.sessions.now', return_value='2030-01-01T00:00:30Z'):
            s = self.session()
            fence = self.lease(s)
            receipt = self.send(s, fence, 'long')
            deferred = self.backend.probe = Deferred()
            self.assertEqual(self.call('post_sessions_id_interrupt', None, fence, id=s['id'])[0], 201)
            clock[0] = '2030-01-01T00:00:30Z'
            self.backend.probe = None
            function, args = deferred.pending
            function(*args)
            self.assertEqual(self.script.interrupted, [])
            self.assertEqual(self.state(s, receipt), 'running')
            errors = [e['data']['payload'] for e in self.stream() if e['data'].get('kind') == 'error']
            self.assertIn({'code': 'INTERRUPT_NOT_DISPATCHED', 'reason': 'CONFLICT'}, errors)
            self.script.sent[-1][0].finish('succeeded')
            self.assertEqual(self.state(s, receipt), 'succeeded')
            self.assertEqual(self.store.get_session(s['id'])['state'], 'idle')

    def test_synchronous_interrupt_callback_does_not_invert_turn_and_store_locks(self):
        s = self.session()
        fence = self.lease(s)
        self.send(s, fence, 'long')
        turn = self.script.sent[-1][0]
        waiting = threading.Event()

        class AnnouncedLock:
            def __init__(self):
                self.lock = threading.RLock()

            def __enter__(self):
                if threading.current_thread() is worker:
                    waiting.set()
                self.lock.acquire()
                return self

            def __exit__(self, *_):
                self.lock.release()

        turn.lock = AnnouncedLock()
        self.script.interrupt = lambda target: target.stopped('cancel_receipt', {'stopped': True})
        outcome = []
        worker = threading.Thread(target=lambda: outcome.append(
            self.call('post_sessions_id_interrupt', None, fence, id=s['id'])))
        with turn.lock:
            worker.start()
            self.assertTrue(waiting.wait(5))
            acquired = self.store._lock.acquire(timeout=2)
            if acquired:
                self.store._lock.release()
        worker.join(5)
        self.assertTrue(acquired, 'dispatch held the store lock while waiting for the turn lock')
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome[0][0], 201)

    def test_replaced_fence_cannot_write_or_interrupt_and_new_fence_keeps_turn_gate(self):
        s = self.session()
        old = self.lease(s)
        receipt = self.send(s, old, 'long')
        original = self.script.sent[-1][0]
        handle = {'lease_id': old['X-Anpai-Lease'], 'generation': int(old['X-Anpai-Fence'])}
        self.call('post_session_lease_release', handle, id=s['id'])
        new = self.lease(s)

        self.fails(409, 'CONFLICT', 'post_sessions_id_messages', self.message(s, 'stale'), old, id=s['id'])
        self.fails(409, 'CONFLICT', 'post_sessions_id_interrupt', None, old, id=s['id'])
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_sessions_id_messages', self.message(s, 'blocked'), new, id=s['id'])
        self.assertEqual(self.call('post_sessions_id_interrupt', None, new, id=s['id'])[0], 201)
        self.assertEqual(self.script.interrupted[-1].handle,
                         (new['X-Anpai-Lease'], int(new['X-Anpai-Fence'])))
        self.assertEqual(self.state(s, receipt), 'cancel_pending')
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_sessions_id_messages', self.message(s, 'still blocked'), new, id=s['id'])
        self.assertTrue(original.stopped('cancel_receipt', {'stopped': True}))

    def test_interrupt_with_replaced_fence_keeps_original_turn_buffer(self):
        s = self.session()
        old = self.lease(s)
        receipt = self.send(s, old, 'long')
        original = self.script.sent[-1][0]
        original.output('buffered output')
        self.call('post_session_lease_release', {
            'lease_id': old['X-Anpai-Lease'], 'generation': int(old['X-Anpai-Fence'])}, id=s['id'])
        new = self.lease(s)
        self.script.interrupt = lambda turn: turn.stopped('cancel_receipt', {'stopped': True})
        self.assertEqual(self.call('post_sessions_id_interrupt', None, new, id=s['id'])[0], 201)
        self.assertEqual(self.state(s, receipt), 'interrupted')
        output = [event['data'] for event in self.stream() if event['type'] == 'session.output']
        self.assertEqual([(item['chunk'], item['turn_id'], item['late']) for item in output],
                         [('buffered output', receipt['turn']['id'], True)])
        self.assertTrue(original.closed)
        self.assertEqual(original.pending, '')

    def test_unknown_still_blocks_after_replacing_lease(self):
        s = self.session()
        old = self.lease(s)
        receipt = self.send(s, old, 'crash')
        self.call('post_session_lease_release', {
            'lease_id': old['X-Anpai-Lease'], 'generation': int(old['X-Anpai-Fence'])}, id=s['id'])
        new = self.lease(s)
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_sessions_id_messages', self.message(s, 'blocked'), new, id=s['id'])
        self.assertEqual(self.state(s, receipt), 'unknown')

    def test_foreign_principal_cannot_use_even_a_matching_lease_handle(self):
        s = self.session()
        resource = self.store.lease_status(s['id'])['resource_id']
        lease = self.store.acquire_lease(resource, 'other-principal', 'window', '2099-01-01T00:00:00Z')
        handle = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        self.fails(409, 'CONFLICT', 'post_sessions_id_messages', self.message(s, 'foreign'), handle, id=s['id'])
        view = self.call('get_session_lease', headers=handle, id=s['id'])[1]
        self.assertIsNone(view['lease_id'])
        self.assertFalse(view['can_write'])

    def test_expired_terminal_conflict_explains_missing_stop_confirmation(self):
        clock = ['2030-01-01T00:00:00Z']
        with patch('core.store.sqlite._now', side_effect=lambda: clock[0]), \
             patch('core.backend.sessions.now', return_value='2030-01-01T00:00:30Z'):
            s = self.session()
            self.lease(s, 'terminal')
            clock[0] = '2030-01-01T00:00:30Z'
            status, result = self.call('post_session_lease_acquire', {'holder': 'window'}, id=s['id'])
        self.assertEqual((status, result['error']['code']), (409, 'CONFLICT'))
        self.assertIn('terminal', result['error']['message'].lower())
        self.assertIn('confirm', result['error']['message'].lower())

    def test_expired_window_can_reacquire_and_old_handle_cannot_write_or_interrupt(self):
        clock = [datetime(2030, 1, 1, tzinfo=timezone.utc)]
        formatted = lambda value: value.isoformat().replace('+00:00', 'Z')
        with patch('core.store.sqlite._now', side_effect=lambda: formatted(clock[0])), \
             patch('core.backend.sessions.now', side_effect=lambda seconds=0: formatted(clock[0] + timedelta(seconds=seconds))):
            s = self.session()
            old = self.lease(s)
            self.fails(409, 'CONFLICT', 'post_session_lease_acquire', {'holder': 'window'}, id=s['id'])
            clock[0] += timedelta(seconds=30)
            new = self.lease(s)  # A second window has the same local principal.
            self.assertEqual(int(new['X-Anpai-Fence']), int(old['X-Anpai-Fence']) + 1)
            self.assertNotEqual(new['X-Anpai-Lease'], old['X-Anpai-Lease'])
            self.fails(409, 'CONFLICT', 'post_sessions_id_messages', self.message(s, 'stale'), old, id=s['id'])
            self.send(s, new, 'active')
            self.fails(409, 'CONFLICT', 'post_sessions_id_interrupt', None, old, id=s['id'])
            self.assertEqual(self.call('post_sessions_id_interrupt', None, new, id=s['id'])[0], 201)

    def test_reclaim_does_not_unblock_running_cancel_pending_or_unknown(self):
        clock = [datetime(2030, 1, 1, tzinfo=timezone.utc)]
        formatted = lambda value: value.isoformat().replace('+00:00', 'Z')
        with patch('core.store.sqlite._now', side_effect=lambda: formatted(clock[0])), \
             patch('core.backend.sessions.now', side_effect=lambda seconds=0: formatted(clock[0] + timedelta(seconds=seconds))):
            for state in ('running', 'cancel_pending', 'unknown'):
                with self.subTest(state=state):
                    s = self.session()
                    old = self.lease(s)
                    receipt = self.send(s, old, 'active')
                    turn = self.script.sent[-1][0]
                    if state == 'cancel_pending':
                        self.call('post_sessions_id_interrupt', None, old, id=s['id'])
                    elif state == 'unknown':
                        turn.finish('unknown', {'code': 'NO_RECEIPT'})
                    clock[0] += timedelta(seconds=30)
                    if state in ('running', 'cancel_pending'):
                        self.fails(409, 'CONFLICT', 'post_session_lease_acquire',
                                   {'holder': 'terminal'}, id=s['id'])
                    new = self.lease(s)
                    self.assertEqual(self.state(s, receipt), state)
                    self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_sessions_id_messages',
                               self.message(s, 'blocked'), new, id=s['id'])

    def test_unknown_blocks_until_stop_evidence_and_owner_resume(self):  # 07, 10
        self.store.register_principal('owner', 'human', 'mac_signed')  # synthetic owner, tests only
        self.store.register_owner('owner')
        s = self.session()
        fence = self.lease(s)
        receipt = self.send(s, fence, 'crash')
        turn = self.script.sent[-1][0]
        self.assertEqual(self.state(s, receipt), 'unknown')
        self.assertEqual(self.stream()[-2]['data']['payload'], {'code': 'CONNECTOR_ERROR'})
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_sessions_id_messages', self.message(s, 'again'), fence, id=s['id'])
        body = {'lease_id': fence['X-Anpai-Lease'], 'generation': int(fence['X-Anpai-Fence']), 'confirm': True, 'proof': 'p' * 32}
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_session_resume', body, id=s['id'])
        self.assertTrue(turn.stopped('execution_stopped', {'process': 'exited'}))
        self.fails(403, 'HUMAN_PROOF_REQUIRED', 'post_session_resume', {**body, 'proof': 'q' * 32}, id=s['id'])
        self.fails(400, 'INVALID_REQUEST', 'post_session_resume', {**body, 'confirm': False}, id=s['id'])
        key = uuid.uuid4().hex
        status, resumed = self.call('post_session_resume', body, key=key, id=s['id'])
        self.assertEqual(self.call('post_session_resume', body, key=key, id=s['id'])[1], resumed)
        self.assertEqual((status, resumed['state'], resumed['cli_session_id']), (201, 'idle', s['cli_session_id']))
        self.assertNotEqual(resumed['id'], s['id'])
        states = {x['id']: x['state'] for x in self.call('get_sessions')[1]['items']}
        self.assertEqual((states[s['id']], self.state(s, receipt)), ('unknown', 'unknown'))
        self.send(resumed, fence, 'continue')
        self.assertEqual(self.script.sent[-1][0].session['id'], resumed['id'])

    def test_restart_marks_active_work_unknown_without_replay(self):  # 06, 07
        s = self.session()
        receipt = self.send(s, self.lease(s), 'persist me')
        before, epoch, sent = self.history(s), self.backend.events.snapshot()['epoch'], len(self.script.sent)
        self.backend.close()
        self.store.close()
        self.open()
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in self.dir.glob('ledger.sqlite3*')}, {0o600})
        self.assertEqual((self.history(s), self.state(s, receipt), len(self.script.sent)), (before, 'unknown', sent))
        snapshot = self.backend.events.snapshot()
        self.assertEqual((snapshot['epoch'], [x['state'] for x in snapshot['objects']['sessions']]), (epoch, ['unknown']))
        self.assertEqual(self.stream(snapshot['high_watermark'] - 1)[0]['data']['state'], 'unknown')
        self.assertFalse(self.call('get_session_lease', id=s['id'])[1]['held'])
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_sessions_id_messages', self.message(s, 'x'), self.lease(s), id=s['id'])

    def restart_with_process(self, alive, *, cli='script', evidence=None):
        self.backend.connectors[cli] = self.script
        bot = self.call('post_bots', {**BOT, 'executors': [{**BOT['executors'][0], 'cli': cli}]})[1]
        s = self.session(bot)
        receipt = self.send(s, self.lease(s), 'persist me')
        identity = {'pid': 12345, 'pgid': 12345, 'started_at': 'Tue Nov 10 15:19:38 2026'}
        process = type('Process', (), {'pid': identity['pid']})()
        with patch('core.backend.sessions.observe_process', return_value=identity):
            self.assertTrue(record_process(self.backend, receipt['turn']['id'], process))
        if evidence is not None:
            turn = self.script.sent[-1][0]
            turn.finish('unknown')
            self.assertTrue(turn.stopped('execution_stopped', evidence))
        sent = len(self.script.sent)
        self.backend.close()
        self.store.close()
        with patch('core.backend.sessions.process_running', return_value=alive) as check:
            self.open(cli)
        if cli == 'script':
            check.assert_called_once_with(identity)
        self.assertEqual(len(self.script.sent), sent)
        fence = self.lease(s)
        body = {'lease_id': fence['X-Anpai-Lease'], 'generation': int(fence['X-Anpai-Fence']),
                'confirm': True, 'proof': 'q' * 32}
        return s, receipt, fence, body

    def test_native_restart_never_infers_stop_from_root_exit(self):
        for cli in ('codex', 'grok', 'acp'):
            with self.subTest(cli=cli):
                s, receipt, _, body = self.restart_with_process(False, cli=cli)
                self.assertEqual(self.state(s, receipt), 'unknown')
                self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_session_resume', body, id=s['id'])
                self.assertIsNone(self.store._conn.execute(
                    'SELECT kind FROM turn_stop_evidence WHERE turn_id=?', (receipt['turn']['id'],),
                ).fetchone())

    def test_native_restart_does_not_accept_old_root_only_evidence(self):
        s, receipt, _, body = self.restart_with_process(False, cli='codex', evidence={
            'source': 'process_exited', 'pid': 12345, 'pgid': 12345,
            'started_at': 'Tue Nov 10 15:19:38 2026',
        })
        self.assertEqual(self.state(s, receipt), 'unknown')
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_session_resume', body, id=s['id'])

    def test_a09_acp_restart_rejects_legacy_group_only_evidence(self):
        s, receipt, _, body = self.restart_with_process(False, cli='acp', evidence={
            'pid': 12345, 'process_group_stopped': True, 'cleanup_error': None, 'process_snapshot': [],
        })
        self.assertEqual(self.state(s, receipt), 'unknown')
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_session_resume', body, id=s['id'])

    def test_opencode_restart_requires_a_private_session_snapshot(self):
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_owner('owner')
        group = {'pid': 12345, 'process_group_stopped': True, 'cleanup_error': None}
        snapshot = {'pid': 12345, 'pgid': 12345, 'session': 12345, 'started': [100]}
        for evidence in (None, {**group, 'process_snapshot': []},
                         {**group, 'process_snapshot': [{**snapshot, 'session': 12346}]}):
            with self.subTest(evidence=evidence):
                s, receipt, _, body = self.restart_with_process(False, cli='opencode', evidence=evidence)
                self.assertEqual(self.state(s, receipt), 'unknown')
                self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_session_resume', body, id=s['id'])
                if evidence is None:
                    self.assertIsNone(self.store._conn.execute(
                        'SELECT kind FROM turn_stop_evidence WHERE turn_id=?', (receipt['turn']['id'],),
                    ).fetchone())
        s, _, _, body = self.restart_with_process(False, cli='opencode', evidence={
            **group, 'process_snapshot': [snapshot],
        })
        status, resumed = self.call('post_session_resume', {**body, 'proof': 'p' * 32}, id=s['id'])
        self.assertEqual((status, resumed['cli_session_id']), (201, s['cli_session_id']))

    def test_native_restart_resumes_with_resolved_legacy_stop_evidence(self):
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_owner('owner')
        # Use the pre-upgrade startup and resume behavior to record and resolve the old turn.
        with patch('core.backend.sessions.NATIVE_STOP_PROOF', frozenset()):
            original, _, _, body = self.restart_with_process(False, cli='codex')
            status, resumed = self.call('post_session_resume', {**body, 'proof': 'p' * 32}, id=original['id'])
        self.assertEqual((status, resumed['cli_session_id']), (201, original['cli_session_id']))

        self.backend.close()
        self.store.close()
        with patch('core.backend.sessions.process_running', return_value=False):
            self.open('codex')
        fence = self.lease(resumed)
        body = {'lease_id': fence['X-Anpai-Lease'], 'generation': int(fence['X-Anpai-Fence']),
                'confirm': True, 'proof': 'p' * 32}
        status, continued = self.call('post_session_resume', body, id=resumed['id'])
        self.assertEqual((status, continued['state'], continued['cli_session_id']),
                         (201, 'idle', original['cli_session_id']))
        self.assertNotEqual(continued['id'], resumed['id'])
        self.send(continued, fence, 'continue')
        self.assertEqual(self.script.sent[-1][0].session['id'], continued['id'])

    def test_native_restart_preserves_persisted_stop_evidence(self):
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_owner('owner')
        s, receipt, _, body = self.restart_with_process(False, cli='grok', evidence={
            'process_group_stopped': True, 'cleanup_error': None,
        })
        status, resumed = self.call('post_session_resume', {**body, 'proof': 'p' * 32}, id=s['id'])
        self.assertEqual((status, resumed['cli_session_id']), (201, s['cli_session_id']))
        self.assertEqual(self.state(s, receipt), 'unknown')

    def test_restart_with_exited_process_adds_stop_evidence_before_proof(self):  # 07, 10
        s, receipt, fence, body = self.restart_with_process(False)
        evidence = self.store._conn.execute(
            'SELECT kind,evidence_ref FROM turn_stop_evidence WHERE turn_id=?', (receipt['turn']['id'],),
        ).fetchone()
        self.assertEqual(evidence['kind'], 'execution_stopped')
        ref = json.loads(evidence['evidence_ref'])
        saved = json.loads((self.dir / ref['path']).read_text())
        self.assertEqual(saved['source'], 'process_exited')
        self.fails(403, 'HUMAN_PROOF_REQUIRED', 'post_session_resume', body, id=s['id'])
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_sessions_id_messages', self.message(s, 'not resolved'), fence, id=s['id'])
        self.assertEqual(self.state(s, receipt), 'unknown')

    def test_restart_with_live_process_stays_blocked_and_explains_status(self):  # 07, 10
        s, receipt, _, body = self.restart_with_process(True)
        self.assertEqual(self.store._conn.execute(
            'SELECT count(*) FROM turn_stop_evidence WHERE turn_id=?', (receipt['turn']['id'],),
        ).fetchone()[0], 0)
        self.fails(409, 'TURN_STOP_UNCONFIRMED', 'post_session_resume', body, id=s['id'])
        events = [e for e in self.stream() if e['type'] == 'session.turn_event'
                  and e['data']['turn_id'] == receipt['turn']['id']]
        self.assertEqual(events[-1]['data']['payload']['code'], 'PROCESS_STILL_RUNNING')
        self.assertEqual(self.state(s, receipt), 'unknown')

    def test_decisions_expire_inside_the_service(self):  # 14
        backend = Backend(self.store, self.dir, decision_ttl=0.1).start()
        self.addCleanup(backend.close)
        d = backend.handle('post_decisions', {}, {}, {'context': 'c', 'options': ['y'], 'recommend': 'y'},
                           {'Idempotency-Key': 'k'})[1]
        for _ in range(200):
            if self.store.get_decision(d['id'])['state'] == 'expired':
                break
            time.sleep(.01)
        self.assertEqual(self.call('get_decisions')[1]['items'][0]['state'], 'expired')

    def test_snapshot_and_pages_share_one_cursor(self):  # 15
        s = self.session()
        self.store.create_decision('d-1', 'ctx', ['yes', 'no'], 'yes')
        snap = self.backend.events.snapshot()
        self.assertEqual((snap['high_watermark'], snap['objects']['decisions'][0]['id']), (self.stream()[-1]['seq'], 'd-1'))
        self.assertEqual(self.backend.events.page(snap['high_watermark'], 50, snap['epoch']), {'items': [], 'next_after': None})
        self.send(s, self.lease(s), 'one')
        self.script.sent[-1][0].finish('succeeded')
        first = self.backend.events.page(snap['high_watermark'], 1, snap['epoch'])
        self.assertEqual((len(first['items']), first['items'][0]['version'], first['next_after']),
                         (1, 1, first['items'][0]['seq']))
        for after, epoch, status in ((10 ** 6, None, 400), (0, 'stale-epoch', 410), (-1, None, 400)):
            with self.subTest(after=after, epoch=epoch), self.assertRaises(APIError) as caught:
                self.backend.events.page(after, 10, epoch)
            self.assertEqual(caught.exception.status, status)
        self.backend.close()
        self.store.close()
        for path in self.dir.glob('ledger.sqlite3*'):
            path.unlink()
        self.open()
        with self.assertRaises(APIError) as caught:
            self.backend.events.page(0, 10, snap['epoch'])
        self.assertEqual(caught.exception.status, 410)

    def test_python_m_core_api_serves_the_ledger(self):  # 02, 06 over real HTTP
        data = self.dir / 'service'
        inherited = self.dir / 'inherited'
        inherited_bin = self.dir / 'inherited-bin'
        inherited_bin.mkdir()
        bypassed = self.dir / 'cli-bypassed'
        for name in ('claude', 'codex', 'grok', 'kimi'):
            candidate = inherited_bin / name
            candidate.write_text(f'#!/bin/sh\n: > {shlex.quote(str(bypassed))}\necho fixture 1.0\n')
            candidate.chmod(0o700)
        env = {'LC_ALL': 'C', 'TMPDIR': str(self.dir), 'ANPAI_RUNTIME_DIR': str(inherited),
               'PATH': str(inherited_bin) + os.pathsep + os.defpath}
        runtime = self.dir / 'run'
        fixtures = self.dir / 'fixtures'
        fixtures.mkdir()
        probed = self.dir / 'cli-fixtures-probed'
        for name in ('codex', 'grok', 'kimi'):
            fixture = fixtures / name
            fixture.write_text(
                f'#!/bin/sh\n[ "$#" -eq 1 ] && [ "$1" = --version ] || exit 99\n'
                f'echo {name} >> {shlex.quote(str(probed))}\necho fixture 1.0\n')
            fixture.chmod(0o700)
        executable = self.dir / 'claude'
        executable.write_text('#!/bin/sh\nexit 99\n', encoding='utf-8')
        executable.chmod(0o700)
        (self.dir / 'm1').mkdir()
        (self.dir / BOT['brief']).write_text('Synthetic job brief', encoding='utf-8')

        entry = """
import runpy
import sys
from unittest.mock import patch

fixtures = sys.argv.pop(1)
with patch('core.connectors.wiring._search_directories', return_value=(fixtures,)):
    runpy.run_module('core.api', run_name='__main__', alter_sys=True)
"""

        def launch():
            proc = subprocess.Popen([sys.executable, '-B', '-c', entry, str(fixtures),
                                     '--data-dir', str(data), '--runtime-dir', str(runtime), '--port', '0',
                                     '--workspace', str(self.dir), '--claude-command', str(executable)],
                                    cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)
            self.addCleanup(proc.stdout.close)
            self.addCleanup(lambda: proc.poll() is None and (proc.kill(), proc.wait()))
            return proc, json.loads(proc.stdout.readline())

        def request(method, path, body=None, **headers):
            conn = http.client.HTTPConnection(address['host'], address['port'], timeout=10)
            token = (data / 'run/token').read_text().strip()
            try:
                conn.request(method, path, json.dumps(body) if body is not None else None,
                             {'Authorization': 'Bearer ' + token, 'Idempotency-Key': uuid.uuid4().hex, **headers})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()
        proc, address = launch()
        self.assertEqual(request('GET', '/v1/status')[1]['service'], 'anpai')
        with self.subTest(boundary='CLI'):
            self.assertFalse(bypassed.exists())
            self.assertCountEqual(probed.read_text().splitlines(), ('codex', 'grok', 'kimi'))
        with self.subTest(boundary='runtime'):
            self.assertFalse(inherited.exists())
            self.assertTrue((runtime / 'human-proof.sock').exists())
        lead = request('GET', '/v1/bots')[1]['items'][0]
        refusal, reason = request('POST', '/v1/sessions', {'bot_id': lead['id'], 'workdir': 'm1'})
        self.assertEqual((refusal, reason['error']['code']), (403, 'FORBIDDEN'))
        self.assertEqual(request('GET', '/v1/sessions')[1]['items'], [])
        available = request('GET', '/v1/connectors/claude-code/supervisor-capability')[1]
        self.assertFalse(available['effective'])
        self.assertNotIn('mapping', available)
        configured = {**BOT, 'type': 'worker',
                      'executors': [{'cli': 'claude-code', 'model': 'fixture', 'effort': 'low'}]}
        status, bot = request('POST', '/v1/bots', configured)
        status2, s = request('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': 'm1'})
        self.assertEqual((status, status2, s['state']), (201, 201, 'idle'))
        executable.unlink()
        lease = request('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': 'window'})[1]
        ref = request('POST', '/v1/content', {'text': 'hello', 'media_type': 'text/plain'})[1]
        message = {'mid': 'm-1', 'thread': s['id'], 'to': bot['id'], 'kind': 'question', 'body_ref': ref}
        status, receipt = request('POST', f'/v1/sessions/{s["id"]}/messages', message,
                                  **{'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])})
        self.assertEqual(status, 201)
        self.assertEqual(request('GET', f'/v1/sessions/{s["id"]}/turns/{receipt["turn"]["id"]}')[1]['state'], 'failed')
        snapshot = request('GET', '/v1/snapshot')[1]
        stream = request('GET', f'/v1/stream/events?after=0&limit=100&epoch={snapshot["epoch"]}')[1]
        error = next(e['data']['payload'] for e in stream['items'] if e['type'] == 'session.turn_event')
        self.assertEqual(error, {'code': 'CONNECTOR_NOT_CONFIGURED', 'cli': 'claude-code',
                                 'reason': 'claude CLI executable not found or not executable'})
        # The default supervisor is seeded on first start and the hand-made bot follows it.
        self.assertEqual([b['name'] for b in request('GET', '/v1/snapshot')[1]['objects']['bots']],
                         ['主管', 'lead'])
        proc.terminate()
        self.assertEqual(proc.wait(10), 0)
        proc, address = launch()
        self.assertEqual([b['name'] for b in request('GET', '/v1/bots')[1]['items']], ['主管', 'lead'])
        self.assertEqual(request('GET', '/v1/sessions')[1]['items'][0]['state'], 'unknown')
        self.assertEqual(request('GET', f'/v1/sessions/{s["id"]}/messages')[1]['items'][0]['message'], receipt['message'])


if __name__ == '__main__':
    unittest.main()
