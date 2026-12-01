"""Durable supervisor inbox through HTTP, the signed bridge and a real fake CLI process."""
import concurrent.futures
import hashlib
import http.client
import json
import os
from pathlib import Path
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from core.testing.safe_temp import test_directory


ROOT = Path(__file__).resolve().parents[3]
BOT = {'name': 'synthetic', 'avatar': 'S', 'type': 'lead', 'mode': 'resident',
       'executors': [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}],
       'studio': 'studio', 'brief': 'brief.md', 'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
CHILD = """
import runpy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import time
from core.connectors.claude import LeaseGate
from core.identity import bridge
from core.store import Store

# Put a real fake CLI on either side of a window lease release.
root = Path(sys.argv[sys.argv.index('--data-dir') + 1]).parent
write_input = LeaseGate.write
def with_inbox_write_paused(self, turn, fd, data, **kwargs):
    held = root / 'inbox-write-held'
    if (root / 'pause-inbox-write').exists() and not held.exists() and '合成交回标记'.encode() in data:
        held.touch()
        deadline = time.monotonic() + 8
        while not (root / 'resume-inbox-write').exists():
            if time.monotonic() >= deadline:
                raise TimeoutError('fixture never resumed the write')
            time.sleep(.01)
    return write_input(self, turn, fd, data, **kwargs)
LeaseGate.write = with_inbox_write_paused

# Age the real ask receipt before it is persisted. Other clocks and leases stay real.
execute = Store.execute_idempotent
def with_aged_question(self, principal, method, path, *args, **kwargs):
    if path == '/decisions/origin':
        kwargs['created_at'] = (datetime.now(timezone.utc) - timedelta(seconds=310)).isoformat()
    return execute(self, principal, method, path, *args, **kwargs)
Store.execute_idempotent = with_aged_question
bridge.HumanProofBridge.__init__, start = (
    lambda self, directory, authority, verify: start(self, directory, authority, lambda _: b'fixture-peer'),
    bridge.HumanProofBridge.__init__,
)
runpy.run_module('core.api', run_name='__main__')
"""
DONE = [{'result': 'success'}, {'exit': 0}]


def key():
    return uuid.uuid4().hex


def ask_steps(marker):
    return [{'run': ['anpai', 'ask', '--context', marker, '--option', '选择甲', '--option', '选择乙',
                     '--recommend', '选择甲']}]


def script(match, steps):
    return {'match': match, 'steps': steps}


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('CI', None)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='msi-', dir=test_directory('/private/tmp' if sys.platform == 'darwin' else None))))
        (self.root / 'ws' / 'studio').mkdir(parents=True)
        (self.root / 'ws' / 'worker').mkdir()
        (self.root / 'ws' / BOT['brief']).write_text('Synthetic job brief', encoding='utf-8')
        self.data = self.root / 'data'
        self.state = self.data / 'run' / 'test'
        self.config = self.root / 'fixture.json'
        self.config.write_text(json.dumps({'fake': {'turn_timeout': 12, 'cancel_timeout': 1,
            'default': {'steps': [{'text': '合成回送已阅\n'}] + DONE},
            'scripts': [
                script('ASK_MAIN', ask_steps('迟答问题甲') + DONE),
                script('ASK_OTHER', ask_steps('无关问题乙') + DONE),
                script('DISPATCH_HERE', [{'wait': True}] + DONE),
                script('KEEP_BUSY', [{'result': 'success'}, {'wait': True}, {'exit': 0}]),
                script('Task: HOLD_RUN', [{'wait': True}] + DONE),
                script('Task: NEEDS_DECISION', ask_steps('后台需要人定') + DONE),
                script('Task: SILENT', DONE),
            ]}}), encoding='utf-8')
        self.addCleanup(self.stop)
        self.start()

    def start(self):
        self.proc = subprocess.Popen([sys.executable, '-c', CHILD, '--data-dir', str(self.data),
            '--port', '0', '--workspace', str(self.root / 'ws'), '--test-config', str(self.config)],
            cwd=ROOT, env={**os.environ, 'ANPAI_TEST_MODE': '1', 'PYTHONDONTWRITEBYTECODE': '1'},
            stdout=subprocess.PIPE)
        self.assertTrue(select.select([self.proc.stdout], [], [], 10)[0], 'fixture service did not announce its port')
        target = json.loads(self.proc.stdout.readline())
        self.target = (target['host'], target['port'])
        self.token = (self.data / 'run' / 'token').read_text().strip()

    def stop(self, *, crash=False):
        if self.proc.poll() is None:
            (self.proc.kill if crash else self.proc.terminate)()
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=3)
        finally:
            self.proc.stdout.close()
        for start in self.audit(event='start'):
            pid = start['pid']
            if any(row['pid'] == pid for row in self.audit(event='exit')):
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            # Only an active child from this isolated fixture can own this private process group.
            try:
                if os.getpgid(pid) == start['pgid']:
                    os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def http(self, method, path, body=None, expected=200, headers=None, idem=None):
        conn = http.client.HTTPConnection(*self.target, timeout=8)
        try:
            conn.request(method, path, None if body is None else json.dumps(body).encode(),
                         {'Authorization': 'Bearer ' + self.token, 'Idempotency-Key': idem or key(), **(headers or {})})
            response = conn.getresponse()
            status, data = response.status, json.loads(response.read())
        finally:
            conn.close()
        self.assertEqual(status, expected, data)
        return data

    def socket(self, name, request):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(str(self.data / 'run' / name))
            conn.sendall(json.dumps(request).encode() + b'\n')
            with conn.makefile('rb') as stream:
                return json.loads(stream.readline())

    def proof(self, kind, **fields):
        return self.socket('human-proof.sock', {'type': kind, 'request_id': key(), **fields})['proof']

    def fault(self, scenario, **fields):
        return self.socket('test/control.sock', {'op': 'fault', 'scenario': scenario, **fields})

    def wait(self, probe):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            value = probe()
            if value:
                return value
            time.sleep(.02)
        self.fail('fixture wait timed out')

    def sql(self, query, *values):
        with sqlite3.connect(self.data.joinpath('ledger.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(query, values)]

    def audit(self, native=None, *, event=None):
        log = self.state / 'audit.jsonl'
        if not log.exists():
            return []
        lines = [json.loads(line) for line in log.read_text().splitlines()]
        return [line for line in lines if (not native or line['native_id'] == native)
                and (not event or line['event'] == event)]

    def bot(self, worker=False):
        return self.http('POST', '/v1/bots', BOT | ({'type': 'worker', 'studio': 'worker'} if worker else {}), 201)

    def session(self, bot, worker=False):
        return self.http('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': 'worker' if worker else 'studio'}, 201)

    def lease(self, session):
        return self.http('POST', f'/v1/sessions/{session["id"]}/lease/acquire', {'holder': 'window'}, 201)

    def release(self, session, lease):
        self.http('POST', f'/v1/sessions/{session["id"]}/lease/release',
                  {k: lease[k] for k in ('lease_id', 'generation')}, 201)

    def send(self, session, lease, text):
        ref = self.http('POST', '/v1/content', {'text': text, 'media_type': 'text/plain'}, 201)
        return self.http('POST', f'/v1/sessions/{session["id"]}/messages',
                         {'mid': key(), 'thread': session['id'], 'to': session['bot_id'],
                          'kind': 'question', 'body_ref': ref}, 201,
                         {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])})['turn']

    def end(self, session, turn):
        def settled():
            item = self.http('GET', f'/v1/sessions/{session["id"]}/turns/{turn["id"]}')
            return item if item['state'] == 'succeeded' else None
        return self.wait(settled)

    def inject(self, session, steps):
        self.fault('inject', session_id=session['id'], steps=steps)

    def questions(self):
        return self.http('GET', '/v1/decisions')['items']

    def ask(self, session, lease, command='ASK_MAIN'):
        turn = self.send(session, lease, command)
        self.end(session, turn)
        return self.questions()[-1], turn

    def answer_input(self, question):
        return {'answer': '选择乙', 'proof': self.proof('issue', decision_id=question['id'], answer='选择乙')}

    def answer(self, question, body, idem):
        return self.http('POST', f'/v1/decisions/{question["id"]}/answer', body, 201, idem=idem)

    def inbox(self, bot, suffix='', headers=None, expected=200):
        return self.http('GET', f'/v1/inbox/{bot["id"]}/items' + suffix, headers=headers, expected=expected)

    def item(self, bot, source_id):
        return next((item for item in self.inbox(bot)['items'] if item['source_id'] == source_id), None)

    def history(self, session):
        return self.http('GET', f'/v1/sessions/{session["id"]}/messages')['items']

    def delivered(self, bot, source, session, marker):
        def receipt():
            item = self.item(bot, source)
            return item if item and item.get('receipt') else None
        item = self.wait(receipt)
        self.assertEqual(item['state'], 'delivered')
        receipt = item['receipt']
        self.assertEqual((receipt['id'], receipt['target_session_id']), (item['receipt_id'], session['id']))
        self.end(session, {'id': receipt['turn_id']})
        entry, = [m for m in self.history(session) if m['message']['mid'] == receipt['message_id']]
        self.assertEqual(entry['turn_id'], receipt['turn_id'])
        text = self.http('GET', '/v1/content/' + entry['message']['body_ref']['sha256'])['text']
        self.assertIn(marker, text)
        digest = hashlib.sha256(text.encode()).hexdigest()
        launch, = [a for a in self.audit(session['cli_session_id'], event='start') if a['prompt_sha256'] == digest]
        return item, text, launch

    def dispatch(self, bot, session, lease, title):
        turn = self.send(session, lease, 'DISPATCH_HERE')
        self.wait(lambda: self.audit(session['cli_session_id'], event='start'))
        identity = self.wait(lambda: self.identity(session))
        worker = self.bot(worker=True)
        target = self.session(worker, worker=True)
        headers = {'X-Anpai-Session': identity}
        task = self.http('POST', '/v1/tasks', {'title': title, 'owner_bot': bot['id'], 'change': True}, 201, headers)
        body = {'task_id': task['id'], 'task_revision': task['revision'], 'executor': worker['id'],
                'session_id': target['id'], 'bot_version': worker['version'], 'model': 'fixture', 'effort': 'low'}
        idem = key()
        run = self.http('POST', '/v1/runs', body, 201, headers, idem)
        self.inject(session, [])
        self.end(session, turn)
        return run, target, (body, headers, idem), turn

    def identity(self, session):
        file = self.state / f'identity-{session["cli_session_id"]}.json'
        return json.loads(file.read_text())['anpai_session'] if file.exists() else None

    def wait_run(self, run):
        def terminal():
            current = self.http('GET', f'/v1/runs/{run["id"]}')
            return current if current['status'] == 'done' else None
        return self.wait(terminal)

    def result(self, worker):
        self.wait(lambda: self.audit(worker['cli_session_id'], event='start'))
        self.inject(worker, [{'run': [sys.executable, '-c',
            "from pathlib import Path; Path('one.txt').write_text('a'); Path('two.txt').write_text('b')"]},
            {'text': '合成交回标记\n'}])

    def original(self, run):
        return self.sql('SELECT mid FROM messages WHERE kind=? AND thread=? AND "from"=?',
                        'handoff', run['task_id'], run['executor'])

    def test_02_late_signed_answer_concurrent_retry_returns_to_one_conversation(self):
        bot = self.bot()
        first, other = self.session(bot), self.session(bot)
        question, turn = self.ask(first, self.lease(first))
        other_lease = self.lease(other)
        unrelated, _ = self.ask(other, other_lease, 'ASK_OTHER')
        age, = self.sql("SELECT (julianday('now')-julianday(created_at))*86400 AS age FROM idempotency "
                        "WHERE path='/decisions/origin' AND key=?", question['id'])
        self.assertGreater(age['age'], 300)
        body, idem = self.answer_input(question), key()
        # Treat the first success as lost and replay the exact request from three callers.
        self.answer(question, body, idem)
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            replies = list(pool.map(lambda _: self.answer(question, body, idem), range(3)))
        self.assertTrue(all(reply == replies[0] for reply in replies))
        item, text, _ = self.delivered(bot, question['id'], first, '迟答问题甲')
        self.assertIn('选择乙', text)
        self.assertEqual((item['origin_turn_id'], item['conversation_id']), (turn['id'], first['id']))
        self.assertNotEqual(item['receipt']['turn_id'], turn['id'])
        self.assertEqual([q['state'] for q in self.questions() if q['id'] == unrelated['id']], ['open'])
        self.assertEqual(len(self.audit(first['cli_session_id'], event='start')), 2)
        self.assertEqual(len(self.audit(other['cli_session_id'], event='start')), 1)
        self.assertEqual(len(self.inbox(bot)['items']), 1)
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM stream_events WHERE type='decision.answered'"),
                         [{'n': 1}])
        identity = {'X-Anpai-Session': self.identity(other)}
        self.inbox(bot, headers=identity, expected=403)
        active = self.send(other, other_lease, 'KEEP_BUSY')
        self.assertEqual(self.inbox(bot, headers=identity)['items'], [])
        self.inject(other, [])
        self.end(other, active)
        active = self.send(other, other_lease, 'KEEP_BUSY')
        self.inbox(self.bot(), headers=identity, expected=403)
        self.inject(other, [])
        self.end(other, active)

    def recovery(self, bot, record):
        path = f'/v1/inbox/{bot["id"]}/resume'
        body = {'recovery_id': record['id'], 'confirm': True}
        self.http('POST', path, body | {'proof': '0' * 64}, 403)
        proof = self.proof('issue_inbox_resume', bot_id=bot['id'], recovery_id=record['id'],
                           service_generation=record['service_generation'])
        payload, idem = body | {'proof': proof}, key()
        confirmed = self.http('POST', path, payload, idem=idem)
        # A lost response or repeated click must replay the original confirmation.
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            replays = list(pool.map(lambda _: self.http('POST', path, payload, idem=idem), range(3)))
        self.assertTrue(all(replay == confirmed for replay in replays))
        return confirmed

    def restart_case(self, started, confirm_first=False):
        bot = self.bot()
        session = self.session(bot)
        lease = self.lease(session)
        question, _ = self.ask(session, lease)
        self.release(session, lease)
        boundary = 'inbox_input_started' if started else 'inbox_before_start'
        # The baseline fails on the product's missing inbox path before arming its missing hooks.
        self.inbox(bot)
        self.fault('pause_at_' + boundary)
        answered = self.answer(question, self.answer_input(question), key())
        self.wait(lambda: self.socket('test/control.sock', {'op': 'status'})['hits'].get(boundary))
        pending = self.item(bot, question['id'])
        self.assertFalse(pending.get('receipt'))
        native, count = session['cli_session_id'], 2 if started else 1
        self.assertEqual(len(self.audit(native, event='start')), count)
        history = self.history(session)
        self.stop(crash=True)
        self.start()
        self.assertEqual(self.history(session), history)
        self.assertIn(answered, self.questions())
        saved = self.item(bot, question['id'])
        self.assertEqual((saved['id'], saved['state']), (pending['id'], 'blocked'))
        time.sleep(.18)
        self.assertEqual(len(self.audit(native, event='start')), count)
        record = self.inbox(bot)['recovery']
        if started:
            self.recovery(bot, record)
            time.sleep(.18)
            saved = self.item(bot, question['id'])
            self.assertEqual((saved['state'], saved['blocked_reason']), ('blocked', 'START_UNCONFIRMED'))
            self.assertEqual(saved['display_status'], '待核查')
            self.assertEqual(len(self.audit(native, event='start')), count)
        else:
            if confirm_first:
                self.recovery(bot, record)
                time.sleep(.18)
                self.assertEqual(len(self.audit(native, event='start')), count)
            handle = {k: v for k, v in self.lease(session).items() if k in ('lease_id', 'generation')}
            route = f'/v1/sessions/{session["id"]}/resume'
            self.http('POST', route, handle | {'confirm': True, 'proof': '0' * 64}, 403)
            proof = self.proof('issue_resume', session_id=session['id'], **handle)
            target = self.http('POST', route, handle | {'confirm': True, 'proof': proof}, 201)
            self.assertNotEqual(target['id'], session['id'])
            self.assertEqual(target['cli_session_id'], native)
            if not confirm_first:
                time.sleep(.18)
                self.assertEqual(len(self.audit(native, event='start')), count)
                self.recovery(bot, record)
            item, _, _ = self.delivered(bot, question['id'], target, '选择乙')
            self.stop()
            self.start()
            time.sleep(.18)
            self.assertEqual(self.item(bot, question['id'])['receipt_id'], item['receipt_id'])
            self.assertEqual(len(self.audit(native, event='start')), count + 1)

    def test_03_restart_before_start_needs_both_proofs(self):
        self.restart_case(started=False)

    def test_03_confirmation_before_session_resume_delivers_once(self):
        self.restart_case(started=False, confirm_first=True)

    def test_03_restart_after_input_does_not_replay(self):
        self.restart_case(started=True)

    def handoff_across_window_release(self, *, replace_lease):
        bot = self.bot()
        session = self.session(bot)
        lease = self.lease(session)
        run, worker, _, _ = self.dispatch(bot, session, lease, 'HOLD_RUN')
        (self.root / 'pause-inbox-write').touch()
        self.result(worker)
        try:
            self.wait((self.root / 'inbox-write-held').exists)
            self.release(session, lease)
            replacement = self.lease(session) if replace_lease else None
        finally:
            (self.root / 'resume-inbox-write').touch()

        self.wait_run(run)
        original, = self.original(run)
        if replacement:
            item = self.wait(lambda: (item if (item := self.item(bot, original['mid'])) and
                                      item['state'] == 'blocked' else None))
            self.assertEqual(item['blocked_reason'], 'START_UNCONFIRMED')
            self.assertIsNone(item['receipt'])
            self.assertEqual(len(self.audit(session['cli_session_id'], event='start')), 1)
            self.release(session, replacement)
        else:
            item, _, _ = self.delivered(bot, original['mid'], session, '合成交回标记')
            self.assertEqual(len(self.audit(session['cli_session_id'], event='start')), 2)
            self.assertEqual(self.sql('SELECT state FROM sessions WHERE id=?', session['id']),
                             [{'state': 'idle'}])
            self.assertFalse(self.http('GET', f'/v1/sessions/{session["id"]}/lease')['held'])
        self.assertEqual([row['id'] for row in self.inbox(bot)['items']], [item['id']])
        self.assertEqual(len(self.sql('SELECT * FROM inbox_starts WHERE item_id=?', item['id'])), 1)

    def test_08_handoff_survives_window_release_during_write(self):
        self.handoff_across_window_release(replace_lease=False)

    def test_08_handoff_never_takes_over_a_replacement_lease(self):
        self.handoff_across_window_release(replace_lease=True)

    def test_08_original_handoff_and_inbox_commit_before_delivery(self):
        bot = self.bot()
        session = self.session(bot)
        run, worker, retry, origin = self.dispatch(bot, session, self.lease(session), 'HOLD_RUN')
        self.assertEqual(self.http('GET', f'/v1/runs/{run["id"]}')['status'], 'running')
        self.inbox(bot)
        self.fault('pause_at_handoff_inbox_committed')
        self.result(worker)
        self.wait(lambda: self.socket('test/control.sock', {'op': 'status'})['hits'].get('handoff_inbox_committed'))
        original, = self.original(run)
        pending = self.item(bot, original['mid'])
        self.assertEqual(pending['origin_turn_id'], origin['id'])
        self.assertFalse(pending.get('receipt'))
        self.assertEqual(len(self.audit(session['cli_session_id'], event='start')), 1)
        for name in ('one.txt', 'two.txt'):
            self.assertTrue((self.root / 'ws' / 'worker' / name).is_file())
        self.fault('clear')
        item, _, _ = self.delivered(bot, original['mid'], session, '合成交回标记')
        self.assertEqual(item['id'], pending['id'])
        self.wait_run(run)
        body, headers, idem = retry
        self.assertEqual(self.http('POST', '/v1/runs', body, 201, headers, idem)['id'], run['id'])
        self.assertEqual(self.original(run), [original])
        # Forwarding the existing handoff through the real channel cannot wake the same bot again.
        source, = self.sql('SELECT body_ref FROM messages WHERE mid=?', original['mid'])
        forward = {'mid': key(), 'thread': run['task_id'], 'to': bot['id'],
                   'kind': 'handoff', 'body_ref': json.loads(source['body_ref'])}
        self.http('POST', f'/v1/messages/{original["mid"]}/forward', forward, 201,
                  {'X-Anpai-Session': self.identity(worker)})
        time.sleep(.25)
        self.assertEqual([i['id'] for i in self.inbox(bot)['items']], [pending['id']])
        self.assertEqual(len(self.audit(session['cli_session_id'], event='start')), 2)

    def test_09_busy_queue_drains_by_real_process_exit_and_outcomes_are_distinct(self):
        bot = self.bot()
        session = self.session(bot)
        lease = self.lease(session)
        question, _ = self.ask(session, lease)
        run, worker, _, _ = self.dispatch(bot, session, lease, 'HOLD_RUN')
        other = self.session(bot)
        busy = self.send(other, self.lease(other), 'KEEP_BUSY')
        native = session['cli_session_id']
        other_native = other['cli_session_id']
        busy_start = self.wait(lambda: self.audit(other_native, event='start'))[0]
        self.wait(lambda: self.sql("SELECT 1 FROM turn_events WHERE turn_id=? AND kind='usage'", busy['id']))
        self.answer(question, self.answer_input(question), key())
        self.result(worker)
        self.wait_run(run)
        mid = self.original(run)[0]['mid']
        page = self.inbox(bot, '?limit=1')
        tail = self.inbox(bot, '?after=' + str(page['next_after']))
        first, second = page['items'] + tail['items']
        self.assertEqual([i['source_id'] for i in [first, second]], [question['id'], mid])
        self.assertLess(first['enqueue_seq'], second['enqueue_seq'])
        self.assertTrue(all(i['state'] == 'queued' and not i.get('receipt') for i in [first, second]))
        self.assertEqual(len(self.audit(native, event='start')), 2)
        self.assertEqual(len(self.audit(other_native, event='start')), 1)
        self.assertFalse(self.audit(event='signal'))
        self.assertFalse(self.audit(other_native, event='exit'))
        self.inject(other, [])
        self.end(other, busy)
        _, _, launch1 = self.delivered(bot, question['id'], session, '迟答问题甲')
        _, _, launch2 = self.delivered(bot, mid, session, '合成交回标记')
        exits = {a['pid']: a['time'] for a in self.audit(event='exit')}
        self.assertLess(exits[busy_start['pid']], launch1['time'])
        self.assertLess(exits[launch1['pid']], launch2['time'])
        self.assertEqual(len(self.audit(native, event='start')), 4)
        self.assertEqual(len(self.audit(other_native, event='start')), 1)
        result, = self.sql('SELECT kind,handoff_mid FROM run_outcomes WHERE run_id=?', run['id'])
        self.assertEqual(result, {'kind': 'result', 'handoff_mid': mid})
        self.assertEqual(len(self.inbox(bot)['items']), 2)

    def test_09_needs_decision_and_silent_runs(self):
        for title, want in [('NEEDS_DECISION', 'needs_decision'), ('SILENT', 'silent')]:
            with self.subTest(kind=want):
                bot = self.bot()
                session = self.session(bot)
                run, _, _, _ = self.dispatch(bot, session, self.lease(session), title)
                self.wait_run(run)
                result, = self.sql('SELECT id,kind,decision_id FROM run_outcomes WHERE run_id=?', run['id'])
                self.assertEqual(result['kind'], want)
                if want == 'needs_decision':
                    decision, = [q for q in self.questions() if q['id'] == result['decision_id']]
                    self.assertEqual((decision['state'], decision['context']), ('open', '后台需要人定'))
                    self.delivered(bot, result['id'], session, '后台需要人定')
                else:
                    self.assertIsNone(result['decision_id'])
                    time.sleep(.18)
                    self.assertEqual(self.inbox(bot)['items'], [])
                    self.assertEqual(len(self.audit(session['cli_session_id'], event='start')), 1)


if __name__ == '__main__':
    unittest.main()
