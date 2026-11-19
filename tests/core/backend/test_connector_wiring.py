"""Availability, configuration and external-event isolation of the production registry."""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, chdir
from dataclasses import replace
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
from core.backend.sessions import record_process
from core.connectors._environment import child_environment
from core.connectors._process import ProcessLifecycle, _ProcessTable
from core.connectors.claude import ConnectorError
from core.connectors.wiring import production_connectors


class ConnectorWiringTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.bin = root / 'bin'
        self.bin.mkdir()
        self.enterContext(patch.dict(os.environ, {'PATH': str(self.bin)}))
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

    def install_native_fixture(self, cli, module=None, symbol='FAKE', prefix=''):
        executable = self.bin / ('kimi' if cli == 'acp' else cli)
        source = Path(__file__).resolve().parents[1] / 'connectors' / (module or f'test_{cli}.py')
        code = source.read_text(encoding='utf-8')
        if cli != 'codex':
            fixture = next(node.value for node in ast.parse(code).body if isinstance(node, ast.Assign)
                           and any(isinstance(target, ast.Name) and target.id == symbol for target in node.targets))
            code = ast.literal_eval(fixture)
        executable.write_text(f'#!{sys.executable}\nimport sys\n'
                              'if sys.argv[1:] == ["--version"]:\n'
                              '    print("fixture-version")\n    raise SystemExit(0)\n' + prefix + code)
        executable.chmod(0o700)
        if not (self.bin / 'ps').exists():
            (self.bin / 'ps').symlink_to('/bin/ps')

    def start_native_turn(self, cli, work, text, *, settle=True):
        executor = {'cli': cli, 'model': 'test-model', 'effort': 'low'}
        bot = self.call('post_bots', {**seed.DEFAULT, 'executors': [executor]})
        sid = self.call('post_sessions', {'bot_id': bot['id'], 'workdir': work.name})['id']
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)
        headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        ref = self.call('post_v1_content', {'text': text, 'media_type': 'text/plain'})
        receipt = self.call('post_sessions_id_messages', {
            'mid': uuid.uuid4().hex, 'thread': sid, 'to': bot['id'], 'kind': 'question', 'body_ref': ref,
        }, headers=headers, id=sid)
        tid = receipt['turn']['id']
        handle = self.backend.connectors[cli].sessions[sid].turn

        def cleanup():
            (work / 'finish').touch()
            if not handle.drained.wait(2) and handle.process.poll() is None:
                handle.process.kill()
            handle.process.wait(timeout=3)
            handle.drained.wait(3)
            if settle:
                self.wait_for(lambda: self.store.get_turn(tid)['state'] not in ('running', 'cancel_pending'))

        self.addCleanup(cleanup)
        return sid, tid, headers, handle

    def wait_for(self, ready):
        deadline = time.monotonic() + 4
        while not ready() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(ready())

    def test_a21_service_does_not_settle_unsent_cancel_as_interrupted(self):
        self.install_native_fixture('acp', 'test_lease_write.py', 'ACP_FAKE')
        work = self.root / 'acp-turn'
        work.mkdir()
        sid, tid, headers, handle = self.start_native_turn('acp', work, 'input')
        self.wait_for(lambda: handle.prompt_sent and (work / 'delivered').exists())
        gate = self.backend.connectors['acp'].driver.gate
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
        self.install_native_fixture('acp')
        work = self.root / 'acp-cancel'
        work.mkdir()
        sid, tid, headers, handle = self.start_native_turn('acp', work, '{"mode":"cancel"}')
        self.wait_for(lambda: handle.prompt_sent and handle.offset > 0)
        self.call('post_sessions_id_interrupt', headers=headers, id=sid)
        self.wait_for(lambda: self.store.get_turn(tid)['state'] == 'interrupted')
        self.assertEqual(rows(self.store, 'SELECT kind FROM turn_stop_evidence WHERE turn_id=?', tid),
                         [{'kind': 'cancel_receipt'}])

    def test_a22_confirmed_native_id_is_durable_before_first_turn_ends(self):
        for cli in ('acp', 'codex', 'grok'):
            with self.subTest(cli=cli):
                self.install_native_fixture(cli)
                work = self.root / cli
                work.mkdir()
                if cli == 'acp':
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

    def restart_native_fixture(self, cli, *, child_group=None, fault=None):
        case = Path(tempfile.mkdtemp(prefix=cli, dir=self.root))
        work, data = case / 'work', case / 'data'
        work.mkdir()
        if cli == 'acp':
            (work / 'hold-mode').touch()
        prefix = ''
        if child_group is not None:
            # The child stays in this fixture's session. It exits on its own
            # even if the test fails before the cleanup can run.
            self.addCleanup((work / 'stop-child').touch)
            child_code = """
from pathlib import Path
import time

deadline = time.monotonic() + 10
while not Path('stop-child').exists() and time.monotonic() < deadline:
    time.sleep(.01)
Path('child-exited').touch()
"""
            prefix = f"""
import subprocess
from pathlib import Path
child = subprocess.Popen([sys.executable, '-c', {child_code!r}],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
    process_group={child_group!r})
Path('child.pid').write_text(str(child.pid))
"""
        self.install_native_fixture(cli, prefix=prefix)

        def record(backend, turn_id, process, **kwargs):
            if fault in ('pgid', 'session') and 'identity' in kwargs:
                kwargs['identity'].pop(fault)
            return record_process(backend, turn_id, process, **kwargs)

        # Model losing the service before the pump publishes a terminal result.
        # The actual fixture still launches and persists its native session ID.
        with ledger(data) as original:
            original.register_principal('local', 'human', 'mac_signed')
            original.register_owner('local')
            backend = Backend(original, data, production_connectors(original, case, [str(self.bin / 'claude')]))
            try:
                with patch.object(self, 'backend', backend), patch('core.connectors.wiring.ClaudeCode._pump'), \
                     patch('core.connectors.wiring.record_process', side_effect=record):
                    sid, tid, _, handle = self.start_native_turn(cli, work, '{"mode":"native_only"}', settle=False)
                self.wait_for(lambda: (work / 'native-ready').exists() and not handle.session.fresh
                              and bool(handle.session.native_id))
                native = original.get_session(sid)['cli_session_id']
                root = handle.root_identity
                if child_group is not None:
                    child_pid = int((work / 'child.pid').read_text())
                    self.assertEqual(os.getsid(child_pid), root.session)
                    self.assertEqual(os.getpgid(child_pid), child_pid if child_group == 0 else root.group)
                if fault != 'root_alive':
                    handle.process.kill()
                    handle.process.wait(timeout=3)
                    self.assertTrue(handle.drained.wait(4))
                self.assertEqual(original.get_turn(tid)['state'], 'running')
                if fault == 'already_unknown':
                    original.transition_turn(tid, 'unknown')
            finally:
                backend.close()

        with ledger(data) as reopened:
            backend = Backend(reopened, data, production_connectors(reopened, case, [str(self.bin / 'claude')]))
            try:
                with ExitStack() as patches:
                    if fault == 'ps':
                        patches.enter_context(patch('core.connectors._process.Popen', side_effect=OSError('ps failed')))
                    if fault in ('reused', 'ambiguous'):
                        foreign = replace(root, group=root.group + 1, session=root.session + 1,
                                          started=(*root.started[:-1], root.started[-1] + (fault == 'reused')))
                        table = _ProcessTable({root.pid: (foreign.parent, foreign.group, foreign.uid, 'S')})
                        table.sessions = {root.pid: foreign.session}
                        patches.enter_context(patch.object(ProcessLifecycle, '_process_table', return_value=table))
                        patches.enter_context(patch.object(ProcessLifecycle, '_pid_absent', return_value=False))
                        patches.enter_context(patch.object(ProcessLifecycle, '_process_info', return_value=foreign))
                    backend.start()

                self.assertEqual(reopened.get_turn(tid)['state'], 'unknown')
                if child_group is not None:
                    self.assertFalse((work / 'child-exited').exists())
                backend.proofs = Mock()
                backend.proofs.consume_resume.return_value = 'local'
                with patch.object(self, 'backend', backend):
                    lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)
                    body = {key: lease[key] for key in ('lease_id', 'generation')}
                    body.update(confirm=True, proof='p' * 32)
                    evidence = rows(reopened, 'SELECT * FROM turn_stop_evidence WHERE turn_id=?', tid)
                    if child_group is not None or fault not in (None, 'reused'):
                        self.assertEqual(evidence, [])
                        with self.assertRaises(APIError) as caught:
                            self.call('post_session_resume', body, id=sid)
                        self.assertEqual((caught.exception.status, caught.exception.code),
                                         (409, 'TURN_STOP_UNCONFIRMED'))
                    else:
                        self.assertEqual([item['kind'] for item in evidence], ['execution_stopped'])
                        ref = json.loads(evidence[0]['evidence_ref'])
                        saved = json.loads((data / ref['path']).read_text())
                        self.assertEqual(saved['source'], 'restart_verified')
                        self.assertIs(saved['process_group_stopped'], True)
                        anchor, = saved['process_snapshot']
                        self.assertEqual((anchor['pid'], anchor['pgid'], anchor['session'], anchor['started']),
                                         (root.pid, root.group, root.session, list(root.started)))
                        resumed = self.call('post_session_resume', body, id=sid)
                        self.assertEqual(resumed['cli_session_id'], native)
                        (work / 'finish').touch()
                        headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
                        ref = self.call('post_v1_content', {'text': '{}', 'media_type': 'text/plain'})
                        receipt = self.call('post_sessions_id_messages', {
                            'mid': uuid.uuid4().hex, 'thread': resumed['id'], 'to': resumed['bot_id'],
                            'kind': 'question', 'body_ref': ref,
                        }, headers=headers, id=resumed['id'])
                        next_handle = backend.connectors[cli].sessions[resumed['id']].turn
                        try:
                            self.wait_for(lambda: reopened.get_turn(receipt['turn']['id'])['state'] == 'succeeded')
                        finally:
                            if next_handle.process.poll() is None:
                                next_handle.process.kill()
                            next_handle.process.wait(timeout=3)
                            next_handle.drained.wait(4)
            finally:
                backend.close()
                if child_group is not None:
                    (work / 'stop-child').touch()
                    self.wait_for(lambda: (work / 'child-exited').exists())

    def test_restart_verifies_stopped_native_session_and_resumes(self):
        for cli in ('codex', 'grok', 'acp'):
            with self.subTest(cli=cli):
                self.restart_native_fixture(cli)

    def test_restart_blocks_native_session_with_live_child(self):
        for cli in ('codex', 'grok', 'acp'):
            for child_group in (-1, 0):
                with self.subTest(cli=cli, different_group=child_group == 0):
                    self.restart_native_fixture(cli, child_group=child_group)

    def test_restart_blocks_when_audit_or_process_table_is_unavailable(self):
        for fault in ('pgid', 'session', 'ps', 'root_alive', 'already_unknown'):
            with self.subTest(fault=fault):
                self.restart_native_fixture('codex', fault=fault)

    def test_restart_distinguishes_reused_pid_from_ambiguous_identity(self):
        for fault in ('reused', 'ambiguous'):
            with self.subTest(fault=fault):
                self.restart_native_fixture('codex', fault=fault)

    def test_normal_registry_and_external_event_boundary(self):
        items = {item['id']: item for item in self.call('get_connectors')['items']}
        self.assertEqual(set(items), {'acp', 'claude-code', 'codex', 'grok'})
        work = self.backend.m3.work
        for cli, name in [('acp', 'kimi'), ('codex', 'codex'), ('grok', 'grok')]:
            with self.subTest(cli=cli):
                self.install(name)
                bot = {'definition': {'executors': [{'cli': cli}]}}
                self.assertEqual(work.isolation(bot), 'none')
                self.assertEqual(work.restriction(bot), '外部会话隔离未就绪，已放入列表')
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
        definition = {**seed.DEFAULT, 'executors': [{'cli': 'acp', 'model': 'original', 'effort': 'low'}]}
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
                definition = {**seed.DEFAULT, 'trust': locked,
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
        definition = {**seed.DEFAULT,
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
        turn = Mock(id='fixture-turn', session=spec, handle=('fixture-lease', 1), principal='local')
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

    def test_native_child_environment_only_accepts_fixed_names(self):
        for cli, home in [('acp', 'KIMI_CODE_HOME'), ('codex', 'CODEX_HOME'), ('grok', 'GROK_HOME')]:
            with self.subTest(cli=cli):
                parent = {home: '/config', 'HTTPS_PROXY': 'proxy', 'https_proxy': 'proxy',
                          'SSL_CERT_FILE': '/cert', 'LC_CTYPE': 'C', 'FAKE': 'no', 'SAMPLE_KEY': 'no',
                          'SAMPLE_TOKEN': 'no', 'SAMPLE_SECRET': 'no', 'SAMPLE_PASSWORD': 'no',
                          'LC_SECRET': 'no', 'ANPAI_SESSION': 'wrong-session'}
                callback = {'ANPAI_SESSION': 'test-session', 'ANPAI_TOKEN_FILE': '/fixture/token',
                            'ANPAI_BASE_URL': 'http://127.0.0.1:8080', 'ANPAI_PYTHON': '/bin/python',
                            'PATH': '/fixture/bin'}
                with patch.dict(os.environ, parent, clear=True):
                    env = child_environment(cli, {**callback, 'SAMPLE_TOKEN': 'no', 'HOME': '/ignored'})
                self.assertEqual(env, {**callback, **{k: parent[k] for k in
                                 (home, 'HTTPS_PROXY', 'https_proxy', 'SSL_CERT_FILE', 'LC_CTYPE')}})

    def test_grok_effort_cannot_supply_cli_flags(self):
        definition = {**seed.DEFAULT,
                      'executors': [{'cli': 'grok', 'model': 'fixture', 'effort': '--always-approve'}]}
        self.assert_conflict('post_bots', definition, 'grok requires a reasoning effort value')
