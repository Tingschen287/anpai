"""Availability, configuration and external-event isolation of the production registry."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

from core.api import APIError
from core.backend import Backend, ledger, seed
from core.backend.events import rows
from core.connectors._environment import child_environment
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
