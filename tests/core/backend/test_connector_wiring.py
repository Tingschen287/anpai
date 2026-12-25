"""Availability, configuration and external-event isolation of the production registry."""
import ast
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import uuid

from core.api import APIError
from core.backend import Backend, ledger, seed
from core.backend.events import rows
from core.connectors._environment import child_environment
from core.connectors.claude import ConnectorError
from core.connectors.wiring import production_connectors
from core.testing.safe_temp import synthetic_account


class ConnectorWiringTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.bin = root / 'bin'
        self.bin.mkdir()
        self.enterContext(patch.dict(os.environ, {'PATH': str(self.bin)}))
        os.environ.pop('CI', None)
        self.enterContext(patch('core.connectors.wiring.account_home', return_value=root))
        self.install('grok')
        self.install('claude')
        self.store = self.enterContext(ledger(root / 'data'))
        self.store.register_principal('local', 'human', 'mac_signed')
        self.backend = Backend(self.store, root / 'data',
                               production_connectors(self.store, root, [str(self.bin / 'claude')]))
        self.addCleanup(self.backend.close)

    def install(self, name, script='[ "$1" = "--version" ] && printf "fixture-version\\n"'):
        path = self.bin / name
        path.write_text(f'#!/bin/sh\n{script}\n', encoding='utf-8')
        path.chmod(0o700)

    def call(self, op, body=None, headers=None, **params):
        return self.backend.handle(op, params, {}, body,
                                   {'Idempotency-Key': uuid.uuid4().hex, **(headers or {})})[1]

    def assert_conflict(self, op, body, reason, **kwargs):
        with self.assertRaises(APIError) as caught:
            self.call(op, body, **kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.message),
                         (409, 'CONFLICT', reason))

    def install_native_fixture(self, cli, module=None, symbol='FAKE'):
        executable = self.bin / ('kimi' if cli == 'acp' else cli)
        if cli == 'opencode':
            module = module or 'test_acp_opencode.py'
        source = Path(__file__).resolve().parents[1] / 'connectors' / (module or f'test_{cli}.py')
        code = source.read_text(encoding='utf-8')
        if cli != 'codex':
            fixture = next(node.value for node in ast.parse(code).body if isinstance(node, ast.Assign)
                           and any(isinstance(target, ast.Name) and target.id == symbol for target in node.targets))
            code = ast.literal_eval(fixture)
        executable.write_text(f'#!{sys.executable}\nimport sys\n'
                              'if sys.argv[1:] == ["--version"]:\n'
                              '    print("fixture-version")\n    raise SystemExit(0)\n' + code)
        executable.chmod(0o700)
        if not (self.bin / 'ps').exists():
            (self.bin / 'ps').symlink_to('/bin/ps')

    def native_session(self, cli, work):
        executor = {'cli': cli, 'model': 'test-model', 'effort': 'low'}
        bot = self.call('post_bots', {**seed.DEFAULT, 'type': 'worker', 'executors': [executor]})
        return self.call('post_sessions', {'bot_id': bot['id'], 'workdir': work.name})

    def start_native_turn(self, cli, work, text):
        session = self.native_session(cli, work)
        sid = session['id']
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)
        headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        ref = self.call('post_v1_content', {'text': text, 'media_type': 'text/plain'})
        receipt = self.call('post_sessions_id_messages', {
            'mid': uuid.uuid4().hex, 'thread': sid, 'to': session['bot_id'], 'kind': 'question', 'body_ref': ref,
        }, headers=headers, id=sid)
        tid = receipt['turn']['id']
        handle = self.backend.connectors[cli].sessions[sid].turn

        def cleanup():
            (work / 'finish').touch()
            if not handle.drained.wait(2) and handle.process.poll() is None:
                handle.process.kill()
            handle.process.wait(timeout=3)
            handle.drained.wait(3)
            self.wait_for(lambda: self.store.get_turn(tid)['state'] not in ('running', 'cancel_pending'))

        self.addCleanup(cleanup)
        return sid, tid, headers, handle

    def wait_for(self, ready):
        deadline = time.monotonic() + 4
        while not ready() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(ready())

    def check_timing(self, cli, name, source, duration=None, text='{}'):
        work = self.root / name
        work.mkdir()
        _, tid, _, _ = self.start_native_turn(cli, work, text)
        self.wait_for(lambda: self.store.get_turn(tid)['state'] != 'running')
        record = self.store.get_turn(tid)
        self.assertEqual(record['state'], 'succeeded')
        self.assertEqual(record['duration_source'], source)
        if duration is not None:
            self.assertEqual(record['duration_ms'], duration)
        history = rows(self.store, 'SELECT payload FROM turn_events WHERE turn_id=?', tid)
        self.assertNotIn('discard-this-field', repr(history))
        self.assertNotIn('duration_api_ms', repr(history))
        stream = rows(self.store, 'SELECT data FROM stream_events')
        self.assertNotIn('discard-this-field', repr(stream))

    def test_claude_native_and_ambiguous_timing(self):
        script = self.bin / 'claude'
        script.write_text(f'#!{sys.executable}\n' + """
import json, sys
from pathlib import Path
sys.stdin.read()
native = sys.argv[sys.argv.index('--session-id') + 1]
result = dict(type='result', session_id=native, is_error=False, duration_api_ms=2,
              extra='discard-this-field')
if Path.cwd().name != 'api':
    result['duration_ms'] = 7123
print(json.dumps(result))
if Path.cwd().name == 'ambiguous':
    print(json.dumps(dict(result, duration_ms=7000)))
""")
        script.chmod(0o700)
        self.check_timing('claude-code', 'main', 'native', 7123)
        self.check_timing('claude-code', 'ambiguous', 'service')
        self.check_timing('claude-code', 'api', 'service')

    def test_codex_version_and_managed_task_record(self):
        from datetime import datetime
        thread = '01940000-0000-7000-8000-000000000001'
        day = datetime.fromtimestamp((uuid.UUID(thread).int >> 80) / 1000)
        directory = self.root / 'sessions' / day.strftime('%Y/%m/%d')
        directory.mkdir(parents=True)
        path = directory / f'rollout-{day:%Y-%m-%d}T10-00-00-{thread}.jsonl'
        path.write_text(''.join(json.dumps(dict(type='event_msg', payload=payload)) + '\n' for payload in (
            dict(type='user_message', message='discard-this-field'),
            dict(type='task_started', turn_id='current', started_at=1700000000),
            dict(type='task_complete', turn_id='current', duration_ms=7456, last_agent_message='discard-this-field'),
        )))
        with patch.dict(os.environ, {'CODEX_HOME': str(self.root)}):
            for version, source in [('0.177.4', 'native'), ('0.177.5', 'service')]:
                self.install('codex', f"""
if [ "$1" = "--version" ]; then echo "codex-cli {version}"; exit 0; fi
/bin/cat >/dev/null
echo '{{"type":"thread.started","thread_id":"{thread}"}}'
echo '{{"type":"turn.started","turn_id":"current"}}'
echo '{{"type":"turn.completed","turn_id":"current","extra":"discard-this-field"}}'
""")
                self.check_timing('codex', version, source, 7456 if source == 'native' else None)
                if source == 'native':
                    thread = thread[:-1] + '2'
                    path = path.rename(path.with_name(f'rollout-{day:%Y-%m-%d}T10-00-00-{thread}.jsonl'))

    def test_grok_native_wall_time_and_service_fallback(self):
        executable = self.bin / 'grok'
        fixture = """
import json
from pathlib import Path
import sys

args = sys.argv[1:]
scenario = Path.cwd().name
if args == ["--version"]:
    # Both the registry and the adapter probe the same executable.
    print(VERSION)
    sys.exit(0)
native = args[args.index("--session-id") + 1]
prompt = Path(args[args.index("--prompt-file") + 1]).read_text()
assert prompt == "{}"
output_format = args[args.index("--output-format") + 1]
if scenario == "legacy":
    assert output_format == "streaming-json"
    records = [dict(type="text", data="Grok"), dict(type="end", sessionId=native,
                   stopReason="end_turn", duration_ms=9999)]
else:
    assert output_format == "streaming-messages-json"
    result = dict(type="result", subtype="success", is_error=False, session_id=native,
                  stop_reason="end_turn", result="Grok", duration_api_ms=19,
                  extra="discard-this-field")
    if scenario != "no-wall-time":
        result["duration_ms"] = 8123
    records = [dict(type="system", subtype="init", session_id=native), result]
    if scenario == "two-results":
        records.append(dict(result, duration_ms=8124))
for record in records:
    print(json.dumps(record))
"""
        executable.write_text(f'#!{sys.executable}\nVERSION = "grok 2.0.13"\n' + fixture)
        executable.chmod(0o700)
        for name, source, duration in (('wall-time', 'native', 8123),
                                       ('no-wall-time', 'service', None), ('two-results', 'service', None),
                                       ('legacy', 'service', None)):
            with self.subTest(scenario=name):
                if name == 'legacy':
                    executable.write_text(f'#!{sys.executable}\nVERSION = "grok 2.0.14"\n' + fixture)
                self.check_timing('grok', name, source, duration)

    def test_grok_repeated_duration_key_uses_service_clock(self):
        executable = self.bin / 'grok'
        executable.write_text(f'#!{sys.executable}\n' + """
import json
from pathlib import Path
import sys

args = sys.argv[1:]
if args == ["--version"]:
    print("grok 2.0.13")
    sys.exit(0)
native = args[args.index("--session-id") + 1]
Path(args[args.index("--prompt-file") + 1]).read_text()
assert args[args.index("--output-format") + 1] == "streaming-messages-json"

print(json.dumps(dict(type="system", subtype="init", session_id=native)))
result = dict(type="result", subtype="success", is_error=False, session_id=native,
              stop_reason="end_turn", result="Grok", duration_ms=100, duration_api_ms=19)
frame = json.dumps(result)
if Path.cwd().name == "repeated-duration":
    print(frame[:-1] + ', "duration_ms": 200}')
else:
    print(frame[:-1] + ', "extra": {"duration_ms": 150, "duration_ms": 200}}')
""")
        executable.chmod(0o700)
        self.check_timing('grok', 'repeated-duration', 'service')
        self.check_timing('grok', 'nested-duplicate', 'native', 100)

    def test_kimi_and_plain_codex_use_service_clock(self):
        for cli in ('acp', 'codex'):
            self.install_native_fixture(cli)
            self.check_timing(cli, cli, 'service', text='{"usage":{"inputTokens":3,"input_tokens":3}}')

    def test_a21_service_does_not_settle_unsent_cancel_as_interrupted(self):
        for cli in ('acp', 'opencode'):
            with self.subTest(cli=cli):
                self.check_unsent_cancel(cli)

    def check_unsent_cancel(self, cli):
        if cli == 'acp':
            self.install_native_fixture('acp', 'test_lease_write.py', 'ACP_FAKE')
        else:
            self.install_native_fixture('opencode')
        work = self.root / f'{cli}-turn'
        work.mkdir()
        (work / 'behavior').write_text('wait')
        sid, tid, headers, handle = self.start_native_turn(cli, work, 'input')
        self.wait_for(lambda: handle.prompt_sent and (work / 'delivered').exists())
        gate = self.backend.connectors[cli].driver.gate
        write = gate.write
        lost = threading.Event()

        def reject_cancel(*args, **kwargs):
            if b'session/cancel' in args[2]:
                lost.set()
                raise ConnectorError('LEASE_REVOKED')
            return write(*args, **kwargs)

        with patch.object(gate, 'write', side_effect=reject_cancel):
            self.call('post_sessions_id_interrupt', headers=headers, id=sid)
            self.assertTrue(lost.wait(4))
            (work / 'finish').touch()
            self.wait_for(lambda: self.store.get_turn(tid)['state'] not in ('running', 'cancel_pending'))
        self.assertEqual(handle.state, 'succeeded')
        self.assertEqual(self.store.get_turn(tid)['state'], 'unknown')
        self.assertFalse((work / 'cancelled').exists())
        self.assertTrue(any('INTERRUPT_NOT_DISPATCHED' in e['payload'] for e in rows(
            self.store, 'SELECT payload FROM turn_events WHERE turn_id=? AND kind=?', tid, 'error')))
        self.assertEqual(rows(self.store, 'SELECT kind FROM turn_stop_evidence WHERE turn_id=?', tid),
                         [{'kind': 'execution_stopped'}])

    def test_a21_service_settles_acp_cancel_receipt_with_stop_evidence(self):
        for cli in ('acp', 'opencode'):
            with self.subTest(cli=cli):
                self.install_native_fixture(cli)
                work = self.root / f'{cli}-cancel'
                work.mkdir()
                (work / 'behavior').write_text('cancel')
                sid, tid, headers, handle = self.start_native_turn(cli, work, '{"mode":"cancel"}')
                self.wait_for(lambda: handle.prompt_sent and handle.offset > 0)
                self.call('post_sessions_id_interrupt', headers=headers, id=sid)
                self.wait_for(lambda: self.store.get_turn(tid)['state'] == 'interrupted')
                self.assertEqual(rows(self.store, 'SELECT kind FROM turn_stop_evidence WHERE turn_id=?', tid),
                                 [{'kind': 'cancel_receipt'}])

    def test_a22_confirmed_native_id_is_durable_before_first_turn_ends(self):
        for cli in ('acp', 'codex', 'grok', 'opencode'):
            with self.subTest(cli=cli):
                self.install_native_fixture(cli)
                work = self.root / cli
                work.mkdir()
                if cli in ('acp', 'opencode'):
                    (work / 'hold-mode').touch()
                sid, tid, _, handle = self.start_native_turn(cli, work, '{"mode":"native_only"}')
                self.wait_for(lambda: (work / 'native-ready').exists() and not handle.session.fresh
                              and bool(handle.session.native_id))
                self.assertEqual(self.store.get_turn(tid)['state'], 'running')
                self.assertFalse(handle.drained.is_set())
                with ledger(self.root / 'data') as reopened:
                    self.assertEqual(reopened.get_session(sid)['cli_session_id'], handle.session.native_id)
                    self.assertEqual(rows(reopened, '''
                        SELECT r.native_session_id FROM input_resources r
                        JOIN session_input_resources s ON r.id=s.resource_id WHERE s.session_id=?
                    ''', sid)[0]['native_session_id'], handle.session.native_id)

                def id_in_state_events():
                    return [item for item in (
                        json.loads(row['data']) for row in rows(
                            self.store, "SELECT data FROM stream_events WHERE type='session.state' ORDER BY seq")
                    ) if item['id'] == sid and item.get('cli_session_id') == handle.session.native_id]

                self.assertEqual(id_in_state_events(), [])
                (work / 'finish').touch()
                self.wait_for(lambda: self.store.get_turn(tid)['state'] == 'succeeded')
                self.assertEqual([item['state'] for item in id_in_state_events()], ['busy', 'idle'])

    def test_normal_registry_and_external_event_boundary(self):
        items = {item['id']: item for item in self.call('get_connectors')['items']}
        self.assertEqual(set(items), {'acp', 'antigravity', 'claude-code', 'codex', 'grok', 'opencode'})
        work = self.backend.m3.work
        for cli, name in [('acp', 'kimi'), ('codex', 'codex'), ('grok', 'grok'), ('opencode', 'opencode')]:
            with self.subTest(cli=cli):
                self.install(name)
                bot = {'definition': {'executors': [{'cli': cli}]}}
                self.assertEqual(work.isolation(bot), 'none')
                self.assertEqual(work.restriction(bot), '外部会话隔离未就绪，已放入列表')
        with synthetic_account(self.backend.data_dir):
            self.assertEqual(work.isolation({'definition': seed.DEFAULT}), 'tool_policy')
        self.assertTrue(items['grok']['capabilities']['stream_json'])
        self.assertNotIn('unavailable_reason', items['grok'])

    def test_missing_executable_rejects_create_replace_and_dispatch(self):
        worker_def = {**seed.DEFAULT, 'name': 'worker', 'type': 'worker',
                      'executors': [{'cli': 'grok', 'model': 'fixture', 'effort': 'default'}]}
        owner = self.call('post_bots', seed.DEFAULT)
        worker = self.call('post_bots', worker_def)
        sid = self.call('post_sessions', {'bot_id': worker['id'], 'workdir': '.'})['id']
        (self.bin / 'grok').unlink()
        reason = 'grok CLI executable not found or not executable'
        item = next(c for c in self.call('get_connectors')['items'] if c['id'] == 'grok')
        self.assertEqual(item['unavailable_reason'], reason)
        self.assertIsNone(item['capabilities']['stream_json'])
        self.assert_conflict('post_bots', worker_def, reason)
        self.assert_conflict('put_bots_id', worker_def, reason, id=worker['id'],
                             headers={'If-Match': '"1"'})
        self.assertEqual(self.call('get_bots_id', id=worker['id'])['version'], 1)
        self.assert_conflict('post_sessions', {'bot_id': worker['id'], 'workdir': '.'}, reason)
        task = self.call('post_tasks', {'title': 'fixture', 'owner_bot': owner['id'],
                                       'change': False, 'graph_ref': None, 'line_id': None})
        self.assert_conflict('post_runs', {'task_id': task['id'], 'executor': worker['id'],
                                         'model': 'fixture', 'effort': 'default', 'session_id': sid,
                                         'bot_version': worker['version'], 'task_revision': task['revision']}, reason)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(rows(self.store, 'SELECT id FROM session_turns'), [])

    def test_resume_after_executor_change_uses_the_session_bot_version(self):
        self.install('kimi')
        self.backend.proofs = Mock()
        self.backend.proofs.consume_resume.return_value = 'local'
        definition = {**seed.DEFAULT, 'type': 'worker', 'executors': [{'cli': 'acp', 'model': 'original', 'effort': 'low'}]}
        bot = self.call('post_bots', definition)
        sid = self.call('post_sessions', {'bot_id': bot['id'], 'workdir': '.'})['id']
        native = 'acp-native-fixture'
        self.store.bind_native_session(sid, native)
        self.store.transition_session(sid, 'ended')
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)
        request = {key: lease[key] for key in ('lease_id', 'generation')}
        request.update(confirm=True, proof='p' * 32)
        self.call('put_bots_id', {**definition, 'executors': [
            {'cli': 'grok', 'model': 'replacement', 'effort': 'default'}]},
            id=bot['id'], headers={'If-Match': '"1"'})

        (self.bin / 'kimi').unlink()
        with patch('core.connectors.service.time') as clock:
            clock.monotonic.return_value = 0
            self.assert_conflict('post_session_resume', request, 'kimi CLI executable not found or not executable', id=sid)
            request['proof'] = 'q' * 32
            self.install('kimi')
            clock.monotonic.return_value = 60
            status, resumed = self.backend.handle('post_session_resume', {'id': sid}, {}, request,
                                                  {'Idempotency-Key': uuid.uuid4().hex})
        self.assertEqual(status, 201)
        self.assertEqual((resumed['cli'], resumed['bot_version'], resumed['cli_session_id']), ('acp', 1, native))
        prepared = self.backend.connectors['acp'].sessions[resumed['id']]
        self.assertEqual((prepared.native_id, prepared.model, prepared.fresh), (native, 'original', False))
        self.assertEqual(self.store.lease_status(resumed['id'])['resource_id'],
                         self.store.lease_status(sid)['resource_id'])
        new = self.call('post_sessions', {'bot_id': bot['id'], 'workdir': '.'})
        self.assertEqual((new['cli'], new['bot_version']), ('grok', 2))
        self.assertEqual(self.backend.connectors['grok'].sessions[new['id']].model, 'replacement')

    def test_resume_identity_uses_lower_of_locked_and_current_trust(self):
        self.install('kimi')
        self.backend.proofs = Mock()
        self.backend.proofs.consume_resume.return_value = 'local'
        for locked, current in [('external', 'owner'), ('owner', 'external'), ('owner', 'owner')]:
            with self.subTest(locked=locked, current=current):
                definition = {**seed.DEFAULT, 'type': 'worker', 'trust': locked,
                              'executors': [{'cli': 'acp', 'model': 'original', 'effort': 'default'}]}
                bot = self.call('post_bots', definition)
                sid = self.call('post_sessions', {'bot_id': bot['id'], 'workdir': '.'})['id']
                self.store.bind_native_session(sid, 'native-' + sid)
                self.store.transition_session(sid, 'ended')
                lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)
                request = {key: lease[key] for key in ('lease_id', 'generation')}
                request.update(confirm=True, proof='p' * 32)
                self.call('put_bots_id', {**definition, 'trust': current, 'executors': [
                    {'cli': 'grok', 'model': 'replacement', 'effort': 'default'}]},
                    id=bot['id'], headers={'If-Match': '"1"'})

                with patch.object(self.backend.identities, 'issue') as issue:
                    status, resumed = self.backend.handle(
                        'post_session_resume', {'id': sid}, {}, request, {'Idempotency-Key': uuid.uuid4().hex})
                self.assertEqual(status, 201)
                self.assertEqual((resumed['cli'], resumed['bot_version']), ('acp', 1))
                expected = 'owner' if locked == current == 'owner' else 'external'
                issue.assert_called_once_with(resumed['id'], bot['id'], expected)

    def test_discovers_and_starts_kimi_installed_after_service_start(self):
        def availability():
            return next(item for item in self.call('get_connectors')['items'] if item['id'] == 'acp')

        with patch('core.connectors.service.time') as clock:
            clock.monotonic.return_value = 0
            self.assertEqual(availability()['unavailable_reason'], 'kimi CLI executable not found or not executable')
            install_dir = self.root / '.kimi-code' / 'bin'
            install_dir.mkdir(parents=True)
            self.install('kimi')
            installed = self.bin.joinpath('kimi').rename(install_dir / 'kimi')
            clock.monotonic.return_value = 60
            self.assertNotIn('unavailable_reason', availability())
        definition = {**seed.DEFAULT, 'type': 'worker',
                      'executors': [{'cli': 'acp', 'model': 'fixture', 'effort': 'default'}]}
        bot = self.call('post_bots', definition)
        spec = self.call('post_sessions', {'bot_id': bot['id'], 'workdir': '.'})
        adapter = self.backend.connectors['acp']
        turn = Mock(session=spec, handle=('fixture-lease', 1), principal='local')
        adapter.sessions[spec['id']].resource_id = 'fixture-resource'

        with patch.object(adapter.driver, 'send', side_effect=ConnectorError('fixture')) as send:
            adapter.send(turn, 'fixture')
        send.assert_called_once()
        self.assertEqual(adapter.driver.command, (str(installed),))

        # An invalid remembered path is re-resolved using the original search path.
        installed.chmod(0o600)
        other = self.root / 'other'
        other.mkdir()
        self.install('kimi')
        replacement = self.bin / 'kimi'
        unexpected = other / 'kimi'
        unexpected.symlink_to(replacement)
        with patch.dict(os.environ, {'PATH': str(other)}):
            self.assertNotIn('unavailable_reason', availability())
            with patch.object(adapter.driver, 'send', side_effect=ConnectorError('fixture')) as send:
                adapter.send(turn, 'fixture')
            send.assert_called_once()
        self.assertEqual(adapter.driver.command, (str(replacement),))

    def test_relative_path_is_anchored_to_startup_directory_when_launching(self):
        startup = self.root / 'service:startup'
        workdir = self.root / 'session'
        script = ('#!/bin/sh\nif [ "$1" = "--version" ]; then printf "fixture-version\\n";\n'
                  'else printf "%s\\n" "$0" > launched-kimi; fi\n')
        for directory in (startup / 'relative-bin', workdir / 'relative-bin', self.bin):
            directory.mkdir(parents=True, exist_ok=True)
            executable = directory / 'kimi'
            executable.write_text(script, encoding='utf-8')
            executable.chmod(0o700)
        with chdir(startup), patch.dict(os.environ, {'PATH': f'relative-bin{os.pathsep}{self.bin}'}):
            adapter = production_connectors(self.store, self.root, ['claude'])['acp']
        spec = {'id': 'fixture-session', 'origin': 'human', 'workdir': workdir.name}
        adapter.driver.gate.status = Mock(return_value={'resource_id': 'fixture-resource', 'can_write': True})
        turn = Mock(id='fixture-turn', session=spec, handle=('fixture-lease', 1), principal='local',
                    backend=self.backend)
        turn.environment.return_value = {}
        finished = threading.Event()
        turn.finish.side_effect = lambda *_: finished.set()
        with chdir(workdir), patch.dict(os.environ, {'PATH': 'relative-bin'}):
            adapter.start(spec, {'model': 'fixture', 'effort': 'default'})
            with patch('core.connectors.wiring.record_process'):
                adapter.send(turn, 'fixture')
            self.assertTrue(finished.wait(5), 'fake CLI did not exit')
        expected = str(startup.resolve() / 'relative-bin' / 'kimi')
        self.assertEqual((workdir / 'launched-kimi').read_text().strip(), expected)
        self.assertEqual(adapter.driver.command, (expected,))

    def test_skips_non_regular_and_non_executable_cli_candidates(self):
        for kind in ('fifo', 'directory', 'device', 'non-executable', 'valid-link'):
            (self.root / kind).mkdir()
        os.mkfifo(self.root / 'fifo' / 'kimi', 0o700)
        (self.root / 'directory' / 'kimi').mkdir()
        (self.root / 'device' / 'kimi').symlink_to(os.devnull)
        blocked = self.root / 'non-executable' / 'kimi'
        blocked.touch()
        blocked.chmod(0o600)
        self.install('kimi')
        linked = self.root / 'valid-link' / 'kimi'
        linked.symlink_to(self.bin / 'kimi')
        path = os.pathsep.join(str(self.root / kind) for kind in
                               ('fifo', 'directory', 'device', 'non-executable', 'valid-link'))
        with patch.dict(os.environ, {'PATH': path}):
            adapter = production_connectors(self.store, self.root, ['claude'])['acp']
        self.assertEqual(adapter.probe.check(), ((str(linked),), None))

    def test_missing_cli_lookup_is_cached_for_concurrent_requests_until_expiry(self):
        probe = self.backend.connectors['acp'].probe
        candidate = self.bin / 'kimi'
        missing = (None, 'kimi CLI executable not found or not executable')
        stat = os.stat
        visits = []

        def inspect(path, *args, **kwargs):
            if path == str(candidate):
                visits.append(path)
            return stat(path, *args, **kwargs)

        def request_batch():
            barrier = threading.Barrier(8, timeout=5)

            def check(_):
                barrier.wait()
                return probe.check()

            with ThreadPoolExecutor(max_workers=8) as executor:
                return list(executor.map(check, range(8)))

        with patch('core.connectors.service.time') as clock, patch('os.stat', side_effect=inspect):
            clock.monotonic.return_value = 0
            self.assertEqual(request_batch(), [missing] * 8)
            self.assertEqual(len(visits), 1)
            clock.monotonic.return_value = 59
            self.assertEqual(request_batch(), [missing] * 8)
            self.assertEqual(len(visits), 1)
            clock.monotonic.return_value = 60
            self.assertEqual(request_batch(), [missing] * 8)
            self.assertEqual(len(visits), 2)
            self.install('kimi')
            clock.monotonic.return_value = 119
            self.assertEqual(probe.check(), missing)
            clock.monotonic.return_value = 120
            self.assertEqual(probe.check(), ((str(candidate),), None))

    def test_broken_executable_and_probe_cache(self):
        self.install('grok', 'exit 99')
        reason = 'grok CLI --version exited with status 99'
        driver = self.backend.connectors['grok']
        with patch.object(driver.probe, '_probe', wraps=driver.probe._probe) as probe:
            self.assertEqual(driver.unavailable_reason(), reason)
            self.assertEqual(driver.unavailable_reason(), reason)
            probe.assert_called_once()
        item = next(c for c in self.call('get_connectors')['items'] if c['id'] == 'grok')
        self.assertEqual(item['unavailable_reason'], reason)
        self.install('grok', 'exit 0')
        self.assertEqual(driver.unavailable_reason(), 'grok CLI --version produced no version output')
        self.install('grok')
        self.assertIsNone(driver.unavailable_reason())

    def test_version_probe_times_out_with_an_explicit_reason(self):
        driver = self.backend.connectors['grok']
        with patch('core.connectors.service.subprocess.run',
                   side_effect=subprocess.TimeoutExpired(['grok'], 2)) as run:
            self.assertEqual(driver.unavailable_reason(), 'grok CLI --version timed out')
        self.assertEqual(run.call_args.args[0][-1], '--version')
        self.assertEqual(run.call_args.kwargs['timeout'], 2)
        self.assertNotIn('ANPAI_SESSION', run.call_args.kwargs['env'])

    def test_claude_auth_refusal_reaches_service_turn_with_reason(self):
        executor = {'cli': 'claude-code', 'model': 'test-model', 'effort': 'low'}
        bot = self.call('post_bots', {**seed.DEFAULT, 'type': 'worker', 'executors': [executor]})
        for name in ('ANTHROPIC_PROFILE', 'ANTHROPIC_CONFIG_DIR', 'CI'):
            with self.subTest(name=name):
                sid = self.call('post_sessions', {'bot_id': bot['id'], 'workdir': '.'})['id']
                lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)
                headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
                ref = self.call('post_v1_content', {'text': 'input', 'media_type': 'text/plain'})
                environment = {'HOME': str(self.root), 'PATH': str(self.bin), name: 'synthetic-non-default'}
                with patch.dict(os.environ, environment, clear=True), \
                        patch('core.connectors.claude.subprocess.Popen') as spawn:
                    receipt = self.call('post_sessions_id_messages', {
                        'mid': uuid.uuid4().hex, 'thread': sid, 'to': bot['id'], 'kind': 'question', 'body_ref': ref,
                    }, headers=headers, id=sid)
                spawn.assert_not_called()
                tid = receipt['turn']['id']
                self.assertEqual(self.store.get_turn(tid)['state'], 'failed')
                events = rows(self.store, 'SELECT payload FROM turn_events WHERE turn_id=? AND kind=?', tid, 'error')
                self.assertEqual(json.loads(events[-1]['payload']), {
                    'code': 'CLAUDE_NON_DEFAULT_LOGIN',
                    'reason': f'检测到 {name}，Claude 连接器只支持默认登录',
                })

    def test_native_child_environment_only_accepts_fixed_names(self):
        for cli, home in [('acp', 'KIMI_CODE_HOME'), ('codex', 'CODEX_HOME'), ('grok', 'GROK_HOME')]:
            with self.subTest(cli=cli):
                parent = {home: '/config', 'HTTPS_PROXY': 'proxy', 'https_proxy': 'proxy',
                          'SSL_CERT_FILE': '/cert', 'LC_CTYPE': 'C', 'FAKE': 'no', 'SAMPLE_KEY': 'no',
                          'SAMPLE_TOKEN': 'no', 'SAMPLE_SECRET': 'no', 'SAMPLE_PASSWORD': 'no',
                          'LC_SECRET': 'no', 'ANPAI_SESSION': 'wrong-session'}
                callback = {'ANPAI_SESSION': 'test-session', 'ANPAI_SESSION_AUTH': '1',
                            'ANPAI_BASE_URL': 'http://127.0.0.1:8080', 'ANPAI_PYTHON': '/bin/python',
                            'PATH': '/fixture/bin'}
                with patch.dict(os.environ, parent, clear=True):
                    env = child_environment(cli, {**callback, 'ANPAI_TOKEN_FILE': '/fixture/token',
                                                  'SAMPLE_TOKEN': 'no', 'HOME': '/ignored'})
                self.assertEqual(env, {**callback, **{k: parent[k] for k in
                                 (home, 'HTTPS_PROXY', 'https_proxy', 'SSL_CERT_FILE', 'LC_CTYPE')}})

    def test_opencode_probe_and_public_capabilities(self):
        directory = self.root / '.opencode' / 'bin'
        directory.mkdir(parents=True)
        adapter = self.backend.connectors['opencode']
        for banner, expected in (('opencode v2.6.6', '2.6.6'), ('opencode 2.6.7', '2.6.7'),
                                 ('opencode v2.6.6-beta', None), ('kimi, version 2.6.6', None)):
            with self.subTest(banner=banner):
                self.install('opencode', f'[ "$1" = "--version" ] && printf "%s\\n" "{banner}"')
                (self.bin / 'opencode').replace(directory / 'opencode')
                self.assertEqual(adapter.probe.check(), ((str(directory / 'opencode'),), None))
                self.assertEqual(adapter.version, expected)
        public = next(item for item in self.call('get_connectors')['items'] if item['id'] == 'opencode')
        self.assertEqual(public['capabilities'], dict(resume=True, stream_json=True, interrupt=True,
            json_schema=None, sandbox='unknown', native_resume_exclusive=None, plan_mode_read_only=None,
            service_lease_required=True))
        self.assertTrue(adapter.driver.capabilities['usage'])
        self.assertIsNone(adapter.driver.capabilities['tool_policy'])
        self.assertEqual(adapter.driver.model, 'jwipc/deepseek-v4.1-flash')

    def test_opencode_executor_accepts_static_effort_and_refuses_overrides(self):
        self.install('opencode')
        adapter = self.backend.connectors['opencode']
        executor = {'cli': 'opencode', 'model': 'fixture'}
        definition = {**seed.DEFAULT, 'type': 'worker'}
        for effort in ('low', 'medium', 'high', 'default'):
            with self.subTest(effort=effort):
                bot = self.call('post_bots', {**definition, 'executors': [{**executor, 'effort': effort}]})
                sid = self.call('post_sessions', {'bot_id': bot['id'], 'workdir': '.'})['id']
                self.assertEqual(adapter.sessions[sid].effort, effort if effort != 'default' else None)
        for effort in ('xhigh', 'max', '--always-approve'):
            with self.subTest(effort=effort):
                self.assert_conflict('post_bots', {**definition, 'executors': [{**executor, 'effort': effort}]},
                                     'opencode requires a supported reasoning effort')
        self.assert_conflict('post_bots', {**definition, 'executors': [
            {**executor, 'effort': 'low', 'reasoning': {'default': '低', 'min': '低', 'max': '高'}}]},
            'opencode does not support reasoning overrides')

    def test_opencode_environment_keeps_xdg_and_drops_provider_credentials(self):
        allowed = {'XDG_CONFIG_HOME': '/config', 'XDG_DATA_HOME': '/data', 'XDG_CACHE_HOME': '/cache'}
        excluded = {'KIMI_CODE_HOME': '/kimi', 'KIMI_API_KEY': 'fixture', 'OPENCODE_API_KEY': 'fixture',
                    'CODEX_HOME': '/codex', 'GROK_HOME': '/grok', 'ANPAI_SESSION': 'inherited'}
        with patch.dict(os.environ, {**allowed, **excluded}, clear=True):
            self.assertEqual(child_environment('opencode'), allowed)

    def test_opencode_handshake_error_does_not_mark_an_inbox_item_delivered(self):
        self.install_native_fixture('opencode')
        work = self.root / 'inbox-work'
        work.mkdir()
        (work / 'behavior').write_text('rpc-model')
        session = self.native_session('opencode', work)
        inbox = self.backend.inbox
        source = uuid.uuid4().hex
        self.store.create_decision(source, 'fixture question', ['keep', 'skip'], 'keep')
        self.store.answer_decision(source, 'keep', 'local', 'mac_signed')
        inbox.start()
        item_id = inbox.ledger.enqueue('decision_answer', source, inbox.ledger.locate(session['id']))
        inbox.ready.set()

        self.wait_for(lambda: inbox.ledger.find(session['bot_id'], 'decision_answer', source)['state']
                      in ('blocked', 'delivered'))
        item, = self.call('get_inbox_items', bot_id=session['bot_id'])['items']
        self.assertEqual((item['state'], item['blocked_reason'], item['receipt']), ('blocked', 'START_UNCONFIRMED', None))
        tid = inbox.ledger.start_intent(item_id)['turn_id']
        self.assertEqual(self.store.get_turn(tid)['state'], 'failed')
        events = rows(self.store, 'SELECT kind,payload FROM turn_events WHERE turn_id=?', tid)
        self.assertTrue(any(e['kind'] == 'usage' for e in events))
        self.assertTrue(any(json.loads(e['payload']).get('rpc_code') == -32602 for e in events))
        self.assertFalse((work / 'delivered').exists())

    def test_opencode_service_rejects_images_without_verified_support(self):
        from core.backend import images
        from tests.core.backend.test_images import png

        self.install('opencode', '[ "$1" = "--version" ] && printf "opencode v2.6.6\\n"')
        work = self.root / 'image-work'
        work.mkdir()
        session = self.native_session('opencode', work)
        sid = session['id']
        view = self.call('get_session_image_capability', id=sid)
        self.assertEqual((view['state'], view['binding']['version']), ('unverified', '2.6.6'))
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)
        headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        data = png(2, 3)
        upload = self.call('post_session_image_uploads', {'media_type': 'image/png', 'total_bytes': len(data)}, id=sid)
        self.call('put_session_image_chunk', {'data': base64.b64encode(data).decode()},
                  id=sid, upload_id=upload['upload_id'], index='0')
        image = self.call('post_session_image_complete', {'sha256': hashlib.sha256(data).hexdigest()},
                          id=sid, upload_id=upload['upload_id'])['image']
        body = {'mid': uuid.uuid4().hex, 'thread': sid, 'to': session['bot_id'], 'kind': 'question',
                'images': [{key: image[key] for key in ('id', 'sha256')}]}
        driver = self.backend.connectors['opencode'].driver
        with patch.object(driver, 'send', wraps=driver.send) as native_send:
            with self.assertRaises(APIError) as caught:
                self.call('post_sessions_id_messages', body, headers, id=sid)
            self.assertEqual((caught.exception.status, caught.exception.code), (409, 'IMAGE_CAPABILITY_CHANGED'))
            self.assertEqual(rows(self.store, 'SELECT id FROM session_turns WHERE session_id=?', sid), [])

            # Simulate a capability disappearing after admission. The native
            # ImageInput must independently refuse against the real support table.
            capability = images.capability

            def changed(backend, session, *, before_turn=None):
                if before_turn is None:
                    return {**view, 'state': 'available', 'max_images': 1}
                return capability(backend, session, before_turn=before_turn)

            with patch.object(images, 'capability', side_effect=changed):
                receipt = self.call('post_sessions_id_messages', body, headers, id=sid)
            tid = receipt['turn']['id']
            self.assertEqual(self.store.get_turn(tid)['state'], 'failed')
            self.assertEqual(self.store.images.delivery(tid)['state'], 'rejected')
            native_send.assert_not_called()

    def test_grok_effort_cannot_supply_cli_flags(self):
        definition = {**seed.DEFAULT,
                      'executors': [{'cli': 'grok', 'model': 'fixture', 'effort': '--always-approve'}]}
        self.assert_conflict('post_bots', definition, 'grok requires a reasoning effort value')

    def test_bots_reject_trailing_newline_in_allowed_mcps(self):
        owner_def = {**seed.DEFAULT, 'name': 'lead-nl', 'trust': 'owner'}
        with self.assertRaises(APIError) as caught:
            self.call('post_bots', {**owner_def, 'allowed_mcps': ['mail\n']})
        self.assertEqual((caught.exception.status, caught.exception.code), (400, 'INVALID_REQUEST'))

        bot = self.call('post_bots', owner_def)
        with self.assertRaises(APIError) as caught:
            self.call('put_bots_id', {**owner_def, 'allowed_mcps': ['mail\n']},
                      headers={'If-Match': '"1"'}, id=bot['id'])
        self.assertEqual((caught.exception.status, caught.exception.code), (400, 'INVALID_REQUEST'))

    def test_claude_supervisor_wiring_grants_policy_only_to_owner_human_supervisor(self):
        adapter = self.backend.connectors['claude-code']
        executor = {'cli': 'claude-code', 'model': 'sonnet', 'effort': 'high'}

        # Owner supervisor receives configured allowed_mcps and allow_slash_commands.
        owner_sup = self.call('post_bots', {
            **seed.DEFAULT, 'name': 'owner-sup', 'type': 'supervisor', 'trust': 'owner',
            'executors': [executor], 'allowed_mcps': ['mail', 'onepage'], 'allow_slash_commands': True,
        })
        with patch.object(adapter, '_supervisor_launch', return_value=((str(self.bin / 'claude'),), None)):
            sup_session = self.call('post_sessions', {'bot_id': owner_sup['id'], 'workdir': '.'})
            prepared = adapter.sessions[sup_session['id']]
            self.assertTrue(prepared.restricted)
            self.assertFalse(prepared.external)
            self.assertEqual(prepared.allowed_mcps, ('mail', 'onepage'))
            self.assertIs(prepared.allow_slash_commands, True)

            # Worker bot (even with trust='owner' and policy fields) is not a restricted supervisor;
            # its Session never receives supervisor MCP/slash flags.
            owner_worker = self.call('post_bots', {
                **seed.DEFAULT, 'name': 'owner-worker', 'type': 'worker', 'trust': 'owner',
                'executors': [executor], 'allowed_mcps': ['mail'], 'allow_slash_commands': True,
            })
            worker_session = self.call('post_sessions', {'bot_id': owner_worker['id'], 'workdir': '.'})
            worker_prepared = adapter.sessions[worker_session['id']]
            self.assertFalse(worker_prepared.restricted)
            self.assertEqual(worker_prepared.allowed_mcps, ())
            self.assertIs(worker_prepared.allow_slash_commands, False)

            # External-trust supervisor stays strictly isolated.
            ext_sup = self.call('post_bots', {
                **seed.DEFAULT, 'name': 'ext-sup', 'type': 'supervisor', 'trust': 'external',
                'executors': [executor],
            })
            ext_human = self.call('post_sessions', {'bot_id': ext_sup['id'], 'workdir': '.'})
            ext_prepared = adapter.sessions[ext_human['id']]
            self.assertTrue(ext_prepared.restricted)
            self.assertEqual(ext_prepared.allowed_mcps, ())
            self.assertIs(ext_prepared.allow_slash_commands, False)

        # Event-origin session on the owner supervisor is always strictly isolated.
        ext_id = uuid.uuid4().hex
        ext_dir = self.backend.data_dir / 'external' / ext_id
        ext_dir.mkdir(parents=True)
        ext_dir.chmod(0o700)
        info = os.stat(ext_dir)
        adapter.start({
            'id': ext_id, 'bot_id': owner_sup['id'], 'bot_version': owner_sup['version'],
            'origin': 'event', 'workdir': 'external/' + ext_id,
            '_external_dir_identity': (info.st_dev, info.st_ino),
        }, executor)
        event_prepared = adapter.sessions[ext_id]
        self.assertTrue(event_prepared.external)
        self.assertFalse(event_prepared.restricted)
        self.assertEqual(event_prepared.allowed_mcps, ())
        self.assertIs(event_prepared.allow_slash_commands, False)

    def test_opencode_supervisor_wiring_forwards_policy_only_for_owner_supervisor(self):
        self.install('opencode', '[ "$1" = "--version" ] && printf "opencode v2.6.6\\n"')
        adapter = self.backend.connectors['opencode']
        executor = {'cli': 'opencode', 'model': 'fixture', 'effort': 'low'}

        owner_sup = self.call('post_bots', {
            **seed.DEFAULT, 'name': 'oc-owner-sup', 'type': 'supervisor', 'trust': 'owner',
            'executors': [executor], 'allowed_mcps': ['mail'], 'allow_slash_commands': True,
        })
        ext_sup = self.call('post_bots', {
            **seed.DEFAULT, 'name': 'oc-ext-sup', 'type': 'supervisor', 'trust': 'external',
            'executors': [executor],
        })
        worker_bot = self.call('post_bots', {
            **seed.DEFAULT, 'name': 'oc-worker', 'type': 'worker', 'trust': 'owner',
            'executors': [executor], 'allowed_mcps': ['mail'], 'allow_slash_commands': True,
        })

        with patch.object(adapter.supervisor_probe, 'check', return_value=(None, 'probe-stop')) as probe_check:
            # Allow post_sessions to proceed for supervisor bots by mocking supervisor_capabilities.
            with patch.object(type(adapter), 'supervisor_capabilities',
                              new_callable=lambda: property(lambda self: self.supervisor_probe.capabilities)):
                owner_session = self.call('post_sessions', {'bot_id': owner_sup['id'], 'workdir': '.'})
                ext_session = self.call('post_sessions', {'bot_id': ext_sup['id'], 'workdir': '.'})
                worker_session = self.call('post_sessions', {'bot_id': worker_bot['id'], 'workdir': '.'})

            owner_prepared = adapter.sessions[owner_session['id']]
            self.assertTrue(owner_prepared.restricted)
            self.assertEqual(owner_prepared.allowed_mcps, ('mail',))
            self.assertIs(owner_prepared.allow_slash_commands, True)

            ext_prepared = adapter.sessions[ext_session['id']]
            self.assertTrue(ext_prepared.restricted)
            self.assertEqual(ext_prepared.allowed_mcps, ())
            self.assertIs(ext_prepared.allow_slash_commands, False)

            worker_prepared = adapter.sessions[worker_session['id']]
            self.assertFalse(worker_prepared.restricted)
            self.assertEqual(worker_prepared.allowed_mcps, ())
            self.assertIs(worker_prepared.allow_slash_commands, False)

            # NativeCLI.send forwards session.allowed_mcps and session.allow_slash_commands to supervisor_probe.check.
            owner_turn = Mock(session=owner_session, handle=('lease', 1), principal='local')
            adapter.send(owner_turn, 'hi')
            probe_check.assert_called_with(
                (str(self.bin / 'opencode'),), fresh=True,
                allowed_mcps=('mail',), allow_slash_commands=True,
            )

            probe_check.reset_mock()
            ext_turn = Mock(session=ext_session, handle=('lease', 1), principal='local')
            adapter.send(ext_turn, 'hi')
            probe_check.assert_called_with((str(self.bin / 'opencode'),), fresh=True)

            # Event-origin turns are rejected before ever touching supervisor_probe.
            probe_check.reset_mock()
            event_turn = Mock(session={**owner_session, 'origin': 'event'})
            adapter.send(event_turn, 'untrusted')
            probe_check.assert_not_called()
            event_turn.finish.assert_called_once_with('failed', {'code': 'EXTERNAL_ISOLATION_UNAVAILABLE'})
