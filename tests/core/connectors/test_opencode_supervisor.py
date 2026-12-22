"""OpenCode supervisor proof, private ACP callback and service admission."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

from core.backend import Backend, ledger, seed
from core.connectors import ConnectorError, LeaseGate, Session
from core.connectors._opencode_supervisor import OpenCodeSupervisorProbe, supervisor_mcp_servers
from core.connectors._supervisor_launch import SUPERVISOR_CAPABILITIES, TOOL_SERVER
from core.connectors.acp import ACPConnector, _Turn
from core.connectors.wiring import production_connectors
from core.store import StoreError


EXECUTOR = dict(cli='opencode', model='test-model', effort='low')
DENY = dict(action='*', resource='*', effect='deny')
ALLOW = [dict(action='anpai_' + name, resource='*', effect='allow')
         for name in ('status', 'ask', 'task', 'dispatch', 'run')]
BUILD = dict(id='build', permissions=[DENY, *ALLOW])
SOURCES = [{'info': {'mcp': {'servers': {'one': {}, 'two': {}}}}},
           {'type': 'directory', 'path': 'fixture'},
           {'info': {'mcp': {'servers': {'two': {}, 'three': {}}}, 'instructions': []}}]
ISOLATION = dict.fromkeys((
    'OPENCODE_DISABLE_PROJECT_CONFIG', 'OPENCODE_CONFIG_PROJECT_DISABLE',
    'OPENCODE_DISABLE_CLAUDE_CODE', 'OPENCODE_DISABLE_CLAUDE_CODE_PROMPT',
    'OPENCODE_DISABLE_CLAUDE_CODE_SKILLS', 'OPENCODE_DISABLE_AUTOUPDATE',
    'OPENCODE_DISABLE_FILEWATCHER',
), '1')


def response(data):
    return subprocess.CompletedProcess([], 0, json.dumps(data).encode())


class ProbeTests(unittest.TestCase):
    command = (sys.executable,)

    def check(self, *results):
        with patch('subprocess.run', side_effect=results) as run:
            result = OpenCodeSupervisorProbe().check(self.command)
            self.assertEqual(run.call_count, len(results))
            return result

    def test_proof_disables_every_user_server_and_only_grants_five_tools(self):
        directories = []
        before = dict(action='bash', resource='*', effect='allow')

        def run(argv, **kwargs):
            cwd = Path(kwargs['cwd'])
            self.assertEqual(list(cwd.iterdir()), [])
            directories.append(cwd)
            self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
            self.assertEqual(kwargs['stderr'], subprocess.DEVNULL)
            self.assertEqual(kwargs['stdout'], subprocess.PIPE)
            self.assertEqual(kwargs['timeout'], 10)
            self.assertEqual(argv[:-1], [str(Path(sys.executable).resolve()), '--standalone', 'debug'])
            env = kwargs['env']
            self.assertTrue(ISOLATION.items() <= env.items())
            self.assertFalse(any(key.startswith('ANPAI_') for key in env))
            if argv[-1] == 'config':
                self.assertNotIn('OPENCODE_CONFIG_CONTENT', env)
                return response(SOURCES)
            self.assertEqual(argv[-1], 'agents')
            self.content = env['OPENCODE_CONFIG_CONTENT']
            return response([dict(id='plan'), dict(id='build', permissions=[
                before, DENY, before, DENY, *ALLOW, dict(before, effect='deny')])])

        with patch('subprocess.run', side_effect=run):
            plan, reason = OpenCodeSupervisorProbe().check(self.command)
        self.assertIsNone(reason)
        self.assertEqual(len(directories), 2)
        self.assertFalse(any(path.exists() for path in directories))
        self.assertEqual(plan.command, (str(Path(sys.executable).resolve()),))
        self.assertEqual(plan.env, {**ISOLATION, 'OPENCODE_CONFIG_CONTENT': self.content})
        with self.assertRaises(TypeError):
            plan.env['OPENCODE_CONFIG_CONTENT'] = ''
        self.assertEqual(json.loads(self.content), dict(permissions=[DENY, *ALLOW], mcp=dict(
            servers={k: dict(type='local', command=['false'], disabled=True) for k in ('one', 'two', 'three')})))

    def test_missing_executable_or_extra_arguments(self):
        for command in ((), ('/missing/opencode',), (*self.command, '--other')):
            with self.subTest(command=command), patch('subprocess.run') as run:
                plan, reason = OpenCodeSupervisorProbe().check(command)
                self.assertIsNone(plan)
                self.assertTrue(reason)
                run.assert_not_called()

    def test_debug_errors_do_not_expose_output(self):
        for error in (subprocess.CompletedProcess([], 9, b'private'), subprocess.TimeoutExpired('private', 10),
                      OSError('private'), subprocess.CompletedProcess([], 0, b'private'),
                      subprocess.CompletedProcess([], 0, b'[{"info": {}, "info": {}}]'), response({})):
            for step in ('config', 'agents'):
                with self.subTest(error=type(error), step=step):
                    plan, reason = self.check(*([response(SOURCES)] if step == 'agents' else []), error)
                    self.assertIsNone(plan)
                    self.assertIn('debug ' + step, reason)
                    self.assertNotIn('private', reason)

    def test_incompatible_config_in_any_source(self):
        for source in (None, {}, {'info': []}, {'info': {'mcp': []}}, {'info': {'mcp': {'servers': []}}},
                       {'info': {'mcp': {'servers': {'anpai': {}}}}},
                       *({'info': {key: ['private']}} for key in ('plugin', 'plugins', 'instructions'))):
            with self.subTest(source=source):
                plan, reason = self.check(response([*SOURCES, source]))
                self.assertIsNone(plan)
                self.assertTrue(reason)
                self.assertNotIn('private', reason)

    def test_invalid_build_or_unsafe_suffix(self):
        invalid = [[], [dict(id='plan')], [BUILD, BUILD], [None], [dict(id='build')]]
        for rules in (ALLOW, [DENY, *ALLOW, DENY], [DENY, *ALLOW, None],
                      [DENY, *ALLOW, dict(ALLOW[0], action='anpai_*')],
                      [DENY, *ALLOW, dict(ALLOW[0], action='bash')],
                      [DENY, *ALLOW, dict(ALLOW[0], effect='ask')],
                      [DENY, *ALLOW, dict(ALLOW[0], resource='other')],
                      *([DENY, *ALLOW[:i], *ALLOW[i+1:]] for i in range(len(ALLOW)))):
            invalid.append([dict(id='build', permissions=rules)])
        for agents in invalid:
            with self.subTest(agents=agents):
                plan, reason = self.check(response(SOURCES), response(agents))
                self.assertIsNone(plan)
                self.assertTrue(reason)

    def test_concurrent_cache_expiry_and_executable_change(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        binary = root / 'opencode'
        binary.write_text('#!/bin/sh\n')
        binary.chmod(0o700)
        command = (str(binary),)
        probe = OpenCodeSupervisorProbe(ttl=5)
        with patch('subprocess.run', side_effect=[response(SOURCES), response([BUILD]), response({}),
                                                  response(SOURCES), response([BUILD])]) as run, \
                patch('time.monotonic', return_value=10) as now:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(probe.check, [command, command]))
            self.assertIsNotNone(results[0][0])
            self.assertIs(results[0], results[1])
            self.assertEqual(run.call_count, 2)
            binary.write_text('#!/bin/sh\nexit 1\n')
            self.assertIsNone(probe.check(command)[0])
            self.assertIsNone(probe.check(command)[0])
            self.assertEqual(run.call_count, 3)
            now.return_value = 16
            self.assertIsNotNone(probe.check(command)[0])
            self.assertEqual(run.call_count, 5)

    @unittest.skipUnless(os.getenv('ANPAI_LIVE_OPENCODE_SUPERVISOR') == '1', 'requires local OpenCode')
    def test_live_supervisor_proof_without_model(self):
        executable = Path.home() / '.opencode/bin/opencode'
        plan, reason = OpenCodeSupervisorProbe().check((str(executable),))
        self.assertIsNone(reason)
        self.assertEqual(plan.command, (str(executable.resolve()),))


def callback():
    return dict(ANPAI_BASE_URL='http://127.0.0.1:1', ANPAI_SESSION=uuid.uuid4().hex,
                ANPAI_SESSION_AUTH=uuid.uuid4().hex)


class RestrictedACPTests(unittest.TestCase):
    def setUp(self):
        self.gate = LeaseGate(lambda sid, **_: dict(resource_id=sid, can_write=True))
        self.cli = ACPConnector(self.gate, model='model', model_mode='config_option',
                                mode_id='build', env_cli='opencode')
        self.session = Session('s', '.', 's', restricted=True, env=callback())
        self.servers = supervisor_mcp_servers(self.session.env)
        self.env = {**ISOLATION, 'OPENCODE_CONFIG_CONTENT': json.dumps(dict(
            permissions=[DENY, *ALLOW], mcp=dict(servers={})))}

    def test_callback_and_repr(self):
        server, = self.servers
        self.assertEqual(server['command'], sys.executable)
        self.assertEqual(server['args'], ['-I', '-B', str(TOOL_SERVER)])
        self.assertEqual(server['name'], 'anpai')
        turn = _Turn('t', self.session, mcp_servers=tuple(self.servers))
        for key, value in self.session.env.items():
            self.assertFalse(value in repr(turn))
            incomplete = dict(self.session.env)
            del incomplete[key]
            for bad in (incomplete, *({**incomplete, key: v} for v in ('', ' ', 1, None, 'a\0b'))):
                with self.assertRaises(ValueError):
                    supervisor_mcp_servers(bad)

    def test_refuse_before_spawn(self):
        def refused(driver, **kwargs):
            with self.assertRaises((ConnectorError, ValueError)), patch('subprocess.Popen') as spawn:
                driver.send(self.session, 't', 'prompt', lease_id='window', generation=1,
                            principal='owner', **kwargs)
            spawn.assert_not_called()
            self.assertIsNone(self.session.turn)

        for env in (None, {}, ISOLATION, {**self.env, 'ANPAI_SESSION_AUTH': 'x'},
                    {**self.env, 'OPENCODE_DISABLE_PROJECT_CONFIG': 1},
                    {**self.env, 'OPENCODE_DISABLE_AUTOUPDATE': '0'},
                    {**self.env, 'OPENCODE_CONFIG_CONTENT': '{}'}):
            refused(self.cli, restricted_env=env, mcp_servers=self.servers)
        for servers in (None, [], [{}], self.servers * 2, [dict(self.servers[0], command='other')]):
            refused(self.cli, restricted_env=self.env, mcp_servers=servers)
        refused(ACPConnector(self.gate, model='model'), restricted_env=self.env, mcp_servers=self.servers)
        self.session.restricted = False
        refused(self.cli, restricted_env=self.env)
        refused(self.cli, mcp_servers=[])

    def test_rpc_error_echo_is_discarded(self):
        turn = _Turn('t', self.session, expected=(2, 'session/new'), mcp_servers=tuple(self.servers))
        self.cli._map(turn, dict(jsonrpc='2.0', id=2, error=dict(
            code=-32602, message=json.dumps(self.servers), data=self.servers)), '', '', '', 1, '')
        self.assertEqual(turn.receipt_payload['code'], 'rpc_error')
        for value in self.session.env.values():
            self.assertFalse(value in repr(turn))


# The peer checks private frames in memory and never writes them to a fixture log.
PEER = r'''
import json, os, sys
assert not any(k.startswith('ANPAI_') for k in os.environ)
if sys.argv[1:] == ['--version']:
    print('opencode v2.6.6')
    sys.exit()
assert all(os.environ[k] == v for k, v in isolation.items())
if sys.argv[1:] == ['--standalone', 'debug', 'config']:
    print(json.dumps(sources))
    sys.exit()
policy = json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])
assert policy['permissions'] == build['permissions']
assert set(policy['mcp']['servers']) == {'one', 'two', 'three'}
assert all(s['disabled'] for s in policy['mcp']['servers'].values())
if sys.argv[1:] == ['--standalone', 'debug', 'agents']:
    print(json.dumps([build]))
    sys.exit()
assert sys.argv[1:] == ['acp']
options = dict(model='initial', effort='default', mode='plan')
for line in sys.stdin:
    req = json.loads(line)
    method, params = req['method'], req['params']
    if method == 'initialize':
        result = dict(protocolVersion=1, agentCapabilities=dict(loadSession=True))
    elif method in ('session/new', 'session/load'):
        server, = params['mcpServers']
        assert server['name'] == 'anpai' and server['command'] == python
        assert server['args'] == ['-I', '-B', tool]
        callback = {item['name']:item['value'] for item in server['env']}
        assert set(callback) == {'ANPAI_BASE_URL', 'ANPAI_SESSION', 'ANPAI_SESSION_AUTH'}
        assert all(callback.values()) and callback['ANPAI_SESSION_AUTH'] == '1'
        assert (method == 'session/load') == (params.get('sessionId') == 'native')
        opened = method
        result = dict(sessionId='native')
    elif method == 'session/set_config_option':
        options[params['configId']] = params['value']
        result = dict(configOptions=[dict(id=k, currentValue=v) for k, v in options.items()])
    elif method == 'session/prompt':
        assert options == dict(model='test-model', effort='low', mode='build')
        result = dict(stopReason='end_turn', usage=dict(inputTokens=1 if opened == 'session/new' else 2))
    else:
        raise AssertionError()
    print(json.dumps(dict(jsonrpc='2.0', id=req['id'], result=result)), flush=True)
'''


class NativeSupervisorTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.binary = root / 'peer'
        self.binary.write_text(f'#!{sys.executable}\nisolation={ISOLATION!r}\nsources={SOURCES!r}\n'
                               f'build={BUILD!r}\npython={sys.executable!r}\ntool={str(TOOL_SERVER)!r}\n' + PEER)
        self.binary.chmod(0o700)
        (root / 'opencode').symlink_to(self.binary)
        (root / 'brief.md').write_text('Fixture supervisor')
        self.enterContext(patch.dict(os.environ, {'PATH': str(root) + os.pathsep + os.defpath}))
        self.store = self.enterContext(ledger(root / 'data'))
        self.store.register_principal('local', 'human', 'mac_signed')
        connectors = production_connectors(self.store, root, ['missing-claude'])
        self.backend = Backend(self.store, root / 'data', connectors)
        self.addCleanup(self.backend.close)
        self.backend.callback = {'ANPAI_BASE_URL': 'http://127.0.0.1:1'}
        self.cli = connectors['opencode']
        self.cli.driver.turn_timeout = 4
        self.bot = self.call('post_bots', {**seed.DEFAULT, 'type': 'supervisor', 'brief': 'brief.md',
                                           'executors': [EXECUTOR]})

    def call(self, op, body, headers=None, **params):
        return self.backend.handle(op, params, {}, body, {
            'Idempotency-Key': uuid.uuid4().hex, **(headers or {})})[1]

    def test_admission_and_two_restricted_turns_use_verified_binary(self):
        self.assertEqual(self.cli.supervisor_capabilities, SUPERVISOR_CAPABILITIES)
        session = self.call('post_sessions', dict(bot_id=self.bot['id'], workdir='.'))
        sid = session['id']
        self.assertTrue(self.cli.sessions[sid].restricted)
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)
        headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        for index, method in enumerate(('session/new', 'session/load'), 1):
            ref = self.call('post_v1_content', dict(text='question', media_type='text/plain'))
            probe = self.cli.supervisor_probe
            with patch.object(probe, 'check', wraps=probe.check) as check:
                receipt = self.call('post_sessions_id_messages', dict(
                    mid=uuid.uuid4().hex, thread=sid, to=self.bot['id'], kind='question', body_ref=ref),
                    headers, id=sid)
            self.assertGreaterEqual(check.call_count, 2)  # SupervisorGate and the launch boundary
            check.assert_called_with((str(self.binary.parent / 'opencode'),))
            turn = self.cli.sessions[sid].turn
            self.assertEqual(turn.wait(6), 'succeeded', method)
            self.assertEqual(turn.tokens[0], index)
            self.assertEqual(turn.process.args, [str(self.binary), 'acp'])
            self.assertEqual(turn.session.env, {})
            deadline = time.monotonic() + 3
            tid = receipt['turn']['id']
            while (state := self.store.get_turn(tid)['state']) == 'running' and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(state, 'succeeded')

    def test_missing_callback_or_lost_proof_never_falls_back(self):
        session = self.call('post_sessions', dict(bot_id=self.bot['id'], workdir='.'))
        turn = SimpleNamespace(session=session, environment=Mock(return_value={}), finish=Mock())
        with patch.object(self.cli.driver, 'send') as send:
            self.cli.send(turn, 'question')
            self.assertEqual(turn.finish.call_args.args[1]['code'], 'CONNECTOR_NOT_CONFIGURED')
            turn.finish.reset_mock()
            turn.environment.return_value = callback()
            self.binary.write_text('#!/bin/sh\n[ "$1" = "--version" ] || exit 99\necho "opencode v2.6.6"\n')
            self.cli.send(turn, 'question')
            self.assertEqual(turn.finish.call_args.args[1]['code'], 'CONNECTOR_NOT_CONFIGURED')
            send.assert_not_called()
        self.assertIsNone(self.cli.supervisor_capabilities)
        self.assertIn('debug config', self.cli.supervisor_capability_reason)
        with self.assertRaises(StoreError) as denied:
            self.backend.supervisor_gate.require_session(self.store.get_bot(self.bot['id']), EXECUTOR)
        self.assertEqual(denied.exception.code, 'FORBIDDEN')

    def test_locked_role_and_unknown_owner(self):
        self.store.update_bot(self.bot['id'], {'type': 'worker'}, 1)
        for owner in ({}, {'bot_id': 'missing'}, {'bot_id': self.bot['id'], 'bot_version': 1},
                      {'bot_id': self.bot['id'], 'bot_version': 999}):
            session = self.cli._session(dict(id='s', workdir='.', **owner), EXECUTOR)
            self.assertTrue(session.restricted)
        self.assertFalse(self.cli._restricted(dict(bot_id=self.bot['id'], bot_version=2)))
        for name in ('acp', 'codex', 'grok'):
            other = self.backend.connectors[name]
            self.assertIsNone(other.supervisor_capabilities)
            self.assertIsNone(other.supervisor_capability_reason)
            self.assertFalse(other._restricted({}))
