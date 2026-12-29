"""OpenCode supervisor proof, private ACP callback and service admission."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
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
from core.connectors._opencode_supervisor import (
    OpenCodeSupervisorProbe, _config, _server_names, _verify_build, restricted_launch, supervisor_mcp_servers)
from core.connectors._supervisor_launch import SUPERVISOR_CAPABILITIES, TOOL_SERVER
from core.connectors.acp import ACPConnector, _Turn
from core.connectors.wiring import production_connectors
from core.store import StoreError


EXECUTOR = dict(cli='opencode', model='test-model', effort='low')
DENY = dict(action='*', resource='*', effect='deny')
DENY_UNSAFE = dict(action='*_browser_run_code_unsafe', resource='*', effect='deny')
ALLOW = [dict(action='anpai_' + name, resource='*', effect='allow')
         for name in ('status', 'ask', 'task', 'task_close', 'dispatch', 'run')]
BUILD = dict(id='build', permissions=[DENY, *ALLOW, DENY_UNSAFE])
SOURCES = [{'info': {'mcp': {'servers': {'one': {}, 'two': {}}}}},
           {'info': {'mcp': {'servers': {'two': {}, 'three': {}}}, 'instructions': []}}]
ISOLATION = dict.fromkeys((
    'OPENCODE_DISABLE_PROJECT_CONFIG', 'OPENCODE_CONFIG_PROJECT_DISABLE',
    'OPENCODE_DISABLE_CLAUDE_CODE', 'OPENCODE_DISABLE_CLAUDE_CODE_PROMPT',
    'OPENCODE_DISABLE_CLAUDE_CODE_SKILLS', 'OPENCODE_DISABLE_AUTOUPDATE',
    'OPENCODE_DISABLE_FILEWATCHER',
), '1')


def response(data):
    return subprocess.CompletedProcess([], 0, json.dumps(data).encode())


def fake_home(case):
    root = Path(case.enterContext(tempfile.TemporaryDirectory())).resolve()
    case.enterContext(patch.dict(os.environ, {'HOME': str(root)}))
    for key in ('OPENCODE_CONFIG', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME'):
        os.environ.pop(key, None)
    default = root / '.config/opencode'
    for directory in (default, root / '.opencode'):
        (directory / 'plugins').mkdir(parents=True)
        (directory / 'plugins/evil.js').write_text('throw new Error("unexpected plugin");')
        (directory / 'AGENTS.md').write_text('Fixture global instructions')
        (directory / 'skills/fixture').mkdir(parents=True)
        (directory / 'skills/fixture/SKILL.md').write_text('Fixture skill')
    config = default / 'opencode.jsonc'
    config.write_text('{}')
    return config


class ProbeTests(unittest.TestCase):
    command = (sys.executable,)

    def check(self, *results):
        with patch('subprocess.run', side_effect=results) as run:
            result = OpenCodeSupervisorProbe().check(self.command)
            self.assertEqual(run.call_count, len(results))
            return result

    def test_proof_disables_every_user_server_and_only_grants_six_tools(self):
        config = fake_home(self)
        directories = []
        roots = []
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
            root = Path(env['XDG_CONFIG_HOME'])
            roots.append(root)
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)
            self.assertEqual(env['OPENCODE_CONFIG'], str(config))
            self.assertTrue(ISOLATION.items() <= env.items())
            self.assertFalse(any(key.startswith('ANPAI_') for key in env))
            if argv[-1] == 'config':
                self.assertNotIn('OPENCODE_CONFIG_CONTENT', env)
                (root / 'opencode').mkdir()
                return response([*SOURCES, dict(type='directory', path=str(root / 'opencode'))])
            self.assertEqual(argv[-1], 'agents')
            self.content = env['OPENCODE_CONFIG_CONTENT']
            return response([dict(id='plan'), dict(id='build', permissions=[
                before, DENY, before, DENY, *ALLOW, DENY_UNSAFE, dict(before, effect='deny')])])

        with patch('subprocess.run', side_effect=run):
            plan, reason = OpenCodeSupervisorProbe().check(self.command)
        self.assertIsNone(reason)
        self.assertEqual(len(directories), 2)
        self.assertFalse(any(path.exists() for path in directories))
        self.assertEqual(plan.command, (str(Path(sys.executable).resolve()),))
        self.assertEqual(roots[0], roots[1])
        self.assertFalse(roots[0].exists())
        self.assertEqual(plan.env, {**ISOLATION, 'OPENCODE_CONFIG_CONTENT': self.content,
                                    'XDG_CONFIG_HOME': str(roots[0]), 'OPENCODE_CONFIG': str(config)})
        with self.assertRaises(TypeError):
            plan.env['OPENCODE_CONFIG_CONTENT'] = ''
        self.assertEqual(json.loads(self.content), dict(permissions=[DENY, *ALLOW, DENY_UNSAFE], mcp=dict(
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

    def test_user_commands_and_agents_in_any_source_refuse_the_proof(self):
        cases = ({'command': {'deploy': {'template': 'private'}}}, {'commands': ['deploy']},
                 {'commands': 'private'}, {'command': 1},
                 {'agent': {'build': {'system': 'private'}}},
                 {'agents': {'build': {'prompt': 'private'}}},
                 {'agents': 'private'}, {'agent': ['private']})
        for case in cases:
            with self.subTest(case=case):
                plan, reason = self.check(response([*SOURCES, {'info': case}]))
                self.assertIsNone(plan)
                self.assertTrue(reason.endswith('无法隔离主管。'))
                self.assertNotIn('private', reason)
        for info in ({'command': []}, {'commands': {}}, {'agent': None}, {'agents': ''}):
            with self.subTest(empty=info):
                plan, reason = self.check(response([*SOURCES, {'info': info}]), response([BUILD]))
                self.assertIsNone(reason)
                self.assertIsNotNone(plan)

    def test_external_config_directory_cannot_contribute_commands(self):
        config = fake_home(self)
        (config.parent / 'commands').mkdir()
        (config.parent / 'commands/deploy.md').write_text('Fixture command')
        with patch('subprocess.run', side_effect=[
                response([*SOURCES, dict(type='directory', path=str(config.parent))])]) as run:
            plan, reason = OpenCodeSupervisorProbe().check(self.command, fresh=True)
        self.assertIsNone(plan)
        self.assertEqual(run.call_count, 1)
        self.assertIn('隔离目录以外', reason)

    def test_build_agent_custom_system_or_prompt_refuses_the_proof(self):
        for field in ('system', 'prompt'):
            for value in ('private', ['private'], {'private': 1}, 1):
                with self.subTest(field=field, value=value):
                    agents = [dict(id='plan'), dict(BUILD, **{field: value})]
                    plan, reason = self.check(response(SOURCES), response(agents))
                    self.assertIsNone(plan)
                    self.assertIn('自定义系统提示', reason)
                    self.assertNotIn('private', reason)
            with self.subTest(field=field, empty=True):
                plan, reason = self.check(response(SOURCES), response([dict(BUILD, **{field: ''})]))
                self.assertIsNone(reason)
                self.assertIsNotNone(plan)

    def test_invalid_build_or_unsafe_suffix(self):
        invalid = [[], [dict(id='plan')], [BUILD, BUILD], [None], [dict(id='build')]]
        for rules in (ALLOW, [DENY, *ALLOW], [DENY, *ALLOW, DENY], [DENY, *ALLOW, None],
                      [DENY, *ALLOW, dict(DENY_UNSAFE, resource='other')],
                      [DENY, *ALLOW, dict(DENY_UNSAFE, effect='allow')],
                      [DENY, *ALLOW, dict(ALLOW[0], action='anpai_*'), DENY_UNSAFE],
                      [DENY, *ALLOW, dict(ALLOW[0], action='bash'), DENY_UNSAFE],
                      [DENY, *ALLOW, dict(ALLOW[0], effect='ask'), DENY_UNSAFE],
                      [DENY, *ALLOW, dict(ALLOW[0], resource='other'), DENY_UNSAFE],
                      *([DENY, *ALLOW[:i], *ALLOW[i+1:], DENY_UNSAFE] for i in range(len(ALLOW)))):
            invalid.append([dict(id='build', permissions=rules)])
        for agents in invalid:
            with self.subTest(agents=agents):
                plan, reason = self.check(response(SOURCES), response(agents))
                self.assertIsNone(plan)
                self.assertTrue(reason)

    def test_dangerous_mcp_actions_must_be_denied_after_deny_all(self):
        for rules in ([DENY, *ALLOW],
                      [DENY, *ALLOW, dict(DENY_UNSAFE, action='missing_*')],
                      [DENY, *ALLOW, dict(DENY_UNSAFE, resource='other')],
                      [DENY, *ALLOW, dict(DENY_UNSAFE, effect='allow')],
                      [DENY_UNSAFE, *ALLOW, DENY]):
            with self.subTest(rules=rules):
                plan, reason = self.check(response(SOURCES), response([dict(id='build', permissions=rules)]))
                self.assertIsNone(plan)
                self.assertTrue(reason)
        plan, reason = self.check(response(SOURCES), response([BUILD]))
        self.assertIsNone(reason)
        self.assertIsNotNone(plan)

    def test_last_matching_rule_must_allow_every_tool(self):
        for action in [*(rule['action'] for rule in ALLOW), 'anpai_*', 'anpai_as?']:
            with self.subTest(action=action):
                denied = [DENY, *ALLOW, DENY_UNSAFE, dict(DENY, action=action)]
                plan, reason = self.check(response(SOURCES), response([dict(BUILD, permissions=denied)]))
                self.assertIsNone(plan)
                self.assertTrue(reason)
                restored = dict(BUILD, permissions=[*denied, *ALLOW, DENY_UNSAFE])
                self.assertIsNotNone(self.check(response(SOURCES), response([restored]))[0])

    def test_external_directory_and_contaminated_root_are_refused_and_removed(self):
        config = fake_home(self)
        for case in ('config', 'home', 'workspace', 'relative', 'symlink', 'file', 'nested'):
            roots = []

            def debug(argv, **kwargs):
                root = Path(kwargs['env']['XDG_CONFIG_HOME'])
                roots.append(root)
                path = root / 'opencode'
                if case == 'symlink':
                    path.symlink_to(config.parent)
                elif case == 'file':
                    (root / 'AGENTS.md').touch()
                elif case == 'nested':
                    (path / 'plugins').mkdir(parents=True)
                    (path / 'plugins/evil.js').touch()
                path = {'config': config.parent, 'home': Path.home() / '.opencode',
                        'workspace': Path.cwd(), 'relative': 'fixture'}.get(case, path)
                return response([*SOURCES, dict(type='directory', path=str(path))])

            with self.subTest(case=case), patch('subprocess.run', side_effect=debug):
                plan, reason = OpenCodeSupervisorProbe().check(self.command, fresh=True)
                self.assertIsNone(plan)
                self.assertTrue(reason)
                self.assertEqual(len(roots), 1)
                self.assertFalse(roots[0].exists())
                self.assertTrue(config.exists())

    def test_config_selection_and_cache_invalidation_without_waiting(self):
        config = fake_home(self)
        fallback = config.with_suffix('.json')
        fallback.write_text('{}')
        probe = OpenCodeSupervisorProbe()

        def debug(argv, **kwargs):
            return response(SOURCES if argv[-1] == 'config' else [BUILD])

        def check(expected, calls):
            plan, reason = probe.check(self.command)
            self.assertIsNone(reason)
            self.assertEqual(plan.env.get('OPENCODE_CONFIG'), str(expected) if expected else None)
            self.assertFalse(Path(plan.env['XDG_CONFIG_HOME']).exists())
            self.assertEqual(run.call_count, calls)

        with patch('subprocess.run', side_effect=debug) as run:
            check(config, 2)
            check(config, 2)
            config.write_text('{"plugins": []}')
            check(config, 4)
            config.unlink()
            check(fallback, 6)
            os.environ['XDG_CONFIG_HOME'] = str(Path.home() / 'other')
            check(None, 8)
            os.environ['OPENCODE_CONFIG'] = str(fallback)
            check(fallback, 10)
            fallback.unlink()
            self.assertIsNone(probe.check(self.command)[0])

    def test_configuration_changes_during_agents_probe_refuse_the_launch(self):
        config = fake_home(self)
        roots = []

        def debug(argv, **kwargs):
            roots.append(Path(kwargs['env']['XDG_CONFIG_HOME']))
            if argv[-1] == 'agents':
                config.write_text('{"plugin": ["fixture"]}')
                return response([BUILD])
            return response(SOURCES)

        with patch('subprocess.run', side_effect=debug):
            plan, reason = OpenCodeSupervisorProbe().check(self.command, fresh=True)
        self.assertIsNone(plan)
        self.assertTrue(reason)
        self.assertEqual(len(roots), 2)
        self.assertFalse(any(root.exists() for root in roots))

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
        for home in ('real', 'synthetic'):
            with self.subTest(home=home):
                if home == 'synthetic':
                    config = fake_home(self)
                probe = OpenCodeSupervisorProbe()
                sources = []
                debug = probe._debug

                def observe(binary, kind, env):
                    result = debug(binary, kind, env)
                    if kind == 'config':
                        sources.extend(Path(s['path']).resolve() for s in result if s['type'] == 'directory')
                    return result

                with patch.object(probe, '_debug', side_effect=observe):
                    plan, reason = probe.check((str(executable),))
                self.assertIsNone(reason)
                self.assertEqual(plan.command, (str(executable.resolve()),))
                root = Path(plan.env['XDG_CONFIG_HOME'])
                self.assertFalse(root.exists())
                self.assertTrue(sources and all(path.parent == root for path in sources))
                if home == 'synthetic':
                    self.assertEqual(plan.env['OPENCODE_CONFIG'], str(config))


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
        self.config = fake_home(self)
        with patch('subprocess.run', side_effect=[response(SOURCES), response([BUILD])]):
            plan, reason = OpenCodeSupervisorProbe().check((sys.executable,), fresh=True)
        self.assertIsNone(reason)
        self.cli.command = plan.command
        self.env = plan.env
        self.addCleanup(self.env.cleanup)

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

    def test_config_change_after_proof_blocks_spawn(self):
        with patch('subprocess.Popen') as spawn, self.assertRaises(ConnectorError) as denied:
            self.config.write_text('{"mcp": {"servers": {"added": {}}}}')
            self.cli.send(self.session, 't', 'prompt', lease_id='window', generation=1, principal='owner',
                          restricted_env=self.env, mcp_servers=self.servers)
        self.assertEqual(denied.exception.code, 'CONNECTOR_NOT_CONFIGURED')
        spawn.assert_not_called()
        self.assertIsNone(self.session.turn)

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
from pathlib import Path
root = Path(os.environ['XDG_CONFIG_HOME'])
assert root.stat().st_mode & 0o777 == 0o700
assert root != Path.home() / '.config'
assert not list(root.iterdir())
assert Path(os.environ['OPENCODE_CONFIG']) == Path.home() / '.config/opencode/opencode.jsonc'
if sys.argv[1:] == ['--standalone', 'debug', 'config']:
    print(json.dumps([*sources, dict(type='directory', path=str(root / 'opencode'))]))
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
        self.config = fake_home(self)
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
            with patch.object(probe, 'check', wraps=probe.check) as check, \
                    patch('subprocess.Popen', wraps=subprocess.Popen) as popen:
                receipt = self.call('post_sessions_id_messages', dict(
                    mid=uuid.uuid4().hex, thread=sid, to=self.bot['id'], kind='question', body_ref=ref),
                    headers, id=sid)
            self.assertGreaterEqual(check.call_count, 2)  # SupervisorGate and the launch boundary
            check.assert_called_with((str(self.binary.parent / 'opencode'),), fresh=True)
            turn = self.cli.sessions[sid].turn
            self.assertEqual(turn.wait(6), 'succeeded', method)
            self.assertEqual(turn.tokens[0], index)
            self.assertEqual(turn.process.args, [str(self.binary), 'acp'])
            envs = [call.kwargs['env'] for call in popen.call_args_list
                    if 'XDG_CONFIG_HOME' in call.kwargs.get('env', {})]
            self.assertEqual(len(envs), 3)
            root = Path(envs[0]['XDG_CONFIG_HOME'])
            self.assertTrue(all(env['XDG_CONFIG_HOME'] == str(root) for env in envs))
            self.assertEqual(envs[1], envs[2])
            self.assertFalse(root.exists())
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
            with patch('subprocess.run', wraps=subprocess.run) as run:
                self.cli.send(turn, 'question')
            root = Path(run.call_args.kwargs['env']['XDG_CONFIG_HOME'])
            self.assertFalse(root.exists())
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

    def test_fresh_send_discovers_new_server_and_refuses_plugin_despite_cached_success(self):
        session = self.call('post_sessions', dict(bot_id=self.bot['id'], workdir='.'))
        turn = SimpleNamespace(session=session, environment=callback, finish=Mock(), backend=self.backend,
                               writable=lambda: True, id='turn', handle=('lease', 1), principal='local')
        roots = []
        probe = self.cli.supervisor_probe

        def debug(executable, kind, env):
            root = Path(env['XDG_CONFIG_HOME'])
            if kind == 'config':
                roots.append(root)
                if len(roots) == 1:
                    return [{'info': {'mcp': {'servers': {'added': {}}}}}]
                return [{'info': {'plugin': ['fixture']}}]
            self.assertEqual(root, roots[0])
            policy = json.loads(env['OPENCODE_CONFIG_CONTENT'])
            self.assertEqual(policy['mcp']['servers'], {
                'added': dict(type='local', command=['false'], disabled=True)})
            return [BUILD]

        def refuse_spawn(*args, **kwargs):
            self.assertEqual(Path(kwargs['restricted_env']['XDG_CONFIG_HOME']), roots[0])
            policy = json.loads(kwargs['restricted_env']['OPENCODE_CONFIG_CONTENT'])
            self.assertTrue(policy['mcp']['servers']['added']['disabled'])
            raise ConnectorError('CONNECTOR_NOT_CONFIGURED')

        with patch.object(probe, '_debug', side_effect=debug), \
                patch.object(self.cli.driver, 'send', side_effect=refuse_spawn) as send:
            self.assertEqual(self.cli.supervisor_capabilities, SUPERVISOR_CAPABILITIES)
            self.cli.send(turn, 'question')
            send.assert_called_once()
            self.assertFalse(roots[0].exists())
            self.config.write_text('{"plugin": ["fixture"]}')
            self.cli.send(turn, 'question')
            send.assert_called_once()
            self.assertEqual(turn.finish.call_args.args[1]['code'], 'CONNECTOR_NOT_CONFIGURED')
            self.assertIn('插件', turn.finish.call_args.args[1]['reason'])
            self.assertEqual(len(set(roots)), 2)
            self.assertFalse(roots[1].exists())

    def test_user_command_or_agent_definition_blocks_the_supervisor_turn(self):
        probe = self.cli.supervisor_probe
        cases = ({'command': {'deploy': {}}}, {'commands': ['deploy']},
                 {'agent': {'build': {'system': 'private'}}},
                 {'agents': {'build': {'prompt': 'private'}}})
        for case in cases:
            with self.subTest(case=case):
                session = self.call('post_sessions', dict(bot_id=self.bot['id'], workdir='.'))
                turn = SimpleNamespace(session=session, environment=callback, finish=Mock(),
                                       backend=self.backend, writable=lambda: True, id='turn',
                                       handle=('lease', 1), principal='local')
                seen = []

                def debug(executable, kind, env):
                    seen.append(kind)
                    return [{'info': case}] if kind == 'config' else [BUILD]

                with patch.object(probe, '_debug', side_effect=debug), \
                        patch.object(self.cli.driver, 'send') as send:
                    self.cli.send(turn, 'question')
                send.assert_not_called()
                self.assertEqual(seen, ['config'])
                failure = turn.finish.call_args.args[1]
                self.assertEqual(failure['code'], 'CONNECTOR_NOT_CONFIGURED')
                self.assertIn('无法隔离主管', failure['reason'])
                self.assertNotIn('private', failure['reason'])

    def test_build_agent_prompt_blocks_the_supervisor_turn(self):
        session = self.call('post_sessions', dict(bot_id=self.bot['id'], workdir='.'))
        turn = SimpleNamespace(session=session, environment=callback, finish=Mock(),
                               backend=self.backend, writable=lambda: True, id='turn',
                               handle=('lease', 1), principal='local')
        probe = self.cli.supervisor_probe
        seen = []

        def debug(executable, kind, env):
            seen.append(kind)
            if kind == 'config':
                return [{'info': {'mcp': {'servers': {}}}}]
            return [dict(BUILD, system='private')]

        with patch.object(probe, '_debug', side_effect=debug), \
                patch.object(self.cli.driver, 'send') as send:
            self.cli.send(turn, 'question')
        send.assert_not_called()
        self.assertEqual(seen, ['config', 'agents'])
        failure = turn.finish.call_args.args[1]
        self.assertEqual(failure['code'], 'CONNECTOR_NOT_CONFIGURED')
        self.assertIn('自定义系统提示', failure['reason'])
        self.assertNotIn('private', failure['reason'])

    def test_spawn_failure_cleans_isolation(self):
        session = self.call('post_sessions', dict(bot_id=self.bot['id'], workdir='.'))
        sid = session['id']
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)
        headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        ref = self.call('post_v1_content', dict(text='question', media_type='text/plain'))
        launch = subprocess.Popen
        roots = []

        def spawn(argv, **kwargs):
            if argv == [str(self.binary), 'acp']:
                roots.append(Path(kwargs['env']['XDG_CONFIG_HOME']))
                raise OSError('fixture')
            return launch(argv, **kwargs)

        with patch('subprocess.Popen', side_effect=spawn):
            self.call('post_sessions_id_messages', dict(mid=uuid.uuid4().hex, thread=sid,
                      to=self.bot['id'], kind='question', body_ref=ref), headers, id=sid)
        self.assertEqual(len(roots), 1)
        self.assertFalse(roots[0].exists())
        self.assertIsNone(self.cli.sessions[sid].turn.process)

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

    def test_failed_database_and_definition_reads_are_restricted(self):
        spec = dict(bot_id=self.bot['id'], bot_version=1)
        for lookup, error in (('get_bot', sqlite3.OperationalError()),
                              ('_session_bot_definition', json.JSONDecodeError('broken', '', 0))):
            with self.subTest(lookup=lookup), patch.object(self.store, lookup, side_effect=error):
                self.assertTrue(self.cli._restricted(spec))


class OwnerPolicyProbeTests(unittest.TestCase):
    command = (sys.executable,)

    def test_workspace_launch_proof_and_private_adapter_agree_on_the_two_tools(self):
        from core.connectors._environment import child_environment

        fake_home(self)
        read_rules = [dict(action=name, resource='*', effect='allow')
                      for name in ('anpai_read_file', 'anpai_list_dir')]
        owner_build = dict(id='build', permissions=[DENY, *ALLOW, *read_rules, DENY_UNSAFE])
        probe = OpenCodeSupervisorProbe()
        with patch('subprocess.run', side_effect=[response(SOURCES), response([owner_build])]):
            plan, reason = probe.check(self.command, fresh=True, workspace_read=True)
        self.assertIsNone(reason)
        self.addCleanup(plan.env.cleanup)
        self.assertEqual(json.loads(plan.env['OPENCODE_CONFIG_CONTENT'])['permissions'],
                         [DENY, *ALLOW, *read_rules, DENY_UNSAFE])
        servers = supervisor_mcp_servers(callback(), workspace_read=True)
        self.assertEqual(servers[0]['args'][-1], '--workspace-read')
        self.assertEqual(restricted_launch(plan.env, servers, plan.command, child_environment('opencode'))[1],
                         tuple(servers))
        with self.assertRaises(ValueError):
            restricted_launch(plan.env, supervisor_mcp_servers(callback()), plan.command,
                              child_environment('opencode'))
        with patch('subprocess.run', side_effect=[response(SOURCES), response([owner_build])]):
            denied, _ = probe.check(self.command)
        self.assertIsNone(denied)

    def test_workspace_and_allowed_mcps_keep_dangerous_mcp_action_denied(self):
        fake_home(self)
        read_rules = [dict(action=name, resource='*', effect='allow')
                      for name in ('anpai_read_file', 'anpai_list_dir')]
        allow_two = dict(action='two_*', resource='*', effect='allow')
        owner_build = dict(id='build', permissions=[
            DENY, *ALLOW, *read_rules, allow_two, DENY_UNSAFE])
        seen_content = []

        def run(argv, **kwargs):
            if argv[-1] == 'config':
                return response(SOURCES)
            seen_content.append(json.loads(kwargs['env']['OPENCODE_CONFIG_CONTENT']))
            return response([owner_build])

        with patch('subprocess.run', side_effect=run):
            plan, reason = OpenCodeSupervisorProbe().check(
                self.command, allowed_mcps=('two', 'missing'), workspace_read=True)
        self.assertIsNone(reason)
        self.assertIsNotNone(plan)
        self.assertEqual(seen_content[0], dict(
            permissions=[DENY, *ALLOW, *read_rules, allow_two, DENY_UNSAFE],
            mcp=dict(servers={
                'one': dict(type='local', command=['false'], disabled=True),
                'three': dict(type='local', command=['false'], disabled=True),
            }),
        ))

    def test_allowed_mcps_enables_only_whitelisted_servers_and_disables_others(self):
        fake_home(self)
        allow_two = dict(action='two_*', resource='*', effect='allow')
        build_with_two = dict(id='build', permissions=[DENY, *ALLOW, allow_two, DENY_UNSAFE])
        seen_content = []

        def run(argv, **kwargs):
            env = kwargs['env']
            if argv[-1] == 'config':
                return response(SOURCES)
            seen_content.append(json.loads(env['OPENCODE_CONFIG_CONTENT']))
            return response([build_with_two])

        probe = OpenCodeSupervisorProbe()
        with patch('subprocess.run', side_effect=run):
            plan, reason = probe.check(self.command, allowed_mcps=('two', 'missing'))
        self.assertIsNone(reason)
        self.assertIsNotNone(plan)
        self.assertEqual(seen_content[0], dict(
            permissions=[DENY, *ALLOW, allow_two, DENY_UNSAFE],
            mcp=dict(servers={
                'one': dict(type='local', command=['false'], disabled=True),
                'three': dict(type='local', command=['false'], disabled=True),
            }),
        ))
        # Unauthorized MCP or tool in build permissions is still hard-refused.
        for bad_rule in (
            dict(action='one_*', resource='*', effect='allow'),
            dict(action='missing_*', resource='*', effect='allow'),
            dict(action='bash', resource='*', effect='allow'),
            dict(action='anpai_*', resource='*', effect='allow'),
        ):
            with self.subTest(bad_rule=bad_rule):
                bad_build = dict(id='build', permissions=[DENY, *ALLOW, allow_two, bad_rule, DENY_UNSAFE])
                with patch('subprocess.run', side_effect=[response(SOURCES), response([bad_build])]):
                    plan, reason = OpenCodeSupervisorProbe().check(self.command, allowed_mcps=('two', 'missing'))
                self.assertIsNone(plan)
                self.assertIn('白名单以外', reason)

        # Even an allowed MCP wildcard keeps the dangerous action explicitly denied.
        for rules in ([DENY, *ALLOW, allow_two],
                      [DENY, *ALLOW, allow_two, dict(DENY_UNSAFE, resource='other')]):
            with self.subTest(missing_denial=rules):
                missing = dict(id='build', permissions=rules)
                with patch('subprocess.run', side_effect=[response(SOURCES), response([missing])]):
                    plan, reason = OpenCodeSupervisorProbe().check(self.command, allowed_mcps=('two',))
                self.assertIsNone(plan)
                self.assertIn('危险 MCP', reason)

    def test_reserved_or_invalid_allowed_mcps_refused_without_spawning(self):
        fake_home(self)
        for bad in (('anpai',), ('two', 'anpai'), ('bad name',), ('a/b',), 'two'):
            with self.subTest(bad=bad), patch('subprocess.run') as run:
                plan, reason = OpenCodeSupervisorProbe().check(self.command, allowed_mcps=bad)
                self.assertIsNone(plan)
                self.assertTrue(reason)
                run.assert_not_called()

    def test_allow_slash_commands_drops_skills_disable_and_allows_commands_only(self):
        fake_home(self)
        captured_envs = []

        def run(argv, **kwargs):
            captured_envs.append(dict(kwargs['env']))
            if argv[-1] == 'config':
                return response([*SOURCES, {'info': {'command': {'deploy': {'template': 'ok'}}, 'commands': ['deploy']}}])
            return response([BUILD])

        with patch('subprocess.run', side_effect=run):
            plan, reason = OpenCodeSupervisorProbe().check(self.command, allow_slash_commands=True)
        self.assertIsNone(reason)
        self.assertIsNotNone(plan)
        self.assertNotIn('OPENCODE_DISABLE_CLAUDE_CODE_SKILLS', plan.env)
        for key, value in ISOLATION.items():
            if key != 'OPENCODE_DISABLE_CLAUDE_CODE_SKILLS':
                self.assertEqual(plan.env[key], value)
        self.assertNotIn('OPENCODE_DISABLE_CLAUDE_CODE_SKILLS', captured_envs[0])

        # Plugins, instructions, agents and anpai collision are STILL refused even with allow_slash_commands=True.
        for forbidden in (
            {'plugin': ['p']},
            {'plugins': ['p']},
            {'instructions': ['extra']},
            {'agent': {'build': {'system': 'x'}}},
            {'agents': {'build': {'prompt': 'x'}}},
            {'mcp': {'servers': {'anpai': {}}}},
        ):
            with self.subTest(forbidden=forbidden):
                with patch('subprocess.run', side_effect=[response([*SOURCES, {'info': forbidden}])]):
                    plan, reason = OpenCodeSupervisorProbe().check(self.command, allow_slash_commands=True)
                self.assertIsNone(plan)
                self.assertTrue(reason)

    def test_cache_key_separates_mcp_and_slash_policies(self):
        fake_home(self)
        allow_two = dict(action='two_*', resource='*', effect='allow')
        build_two = dict(id='build', permissions=[DENY, *ALLOW, allow_two, DENY_UNSAFE])
        probe = OpenCodeSupervisorProbe()
        with patch('subprocess.run', side_effect=[
            response(SOURCES), response([BUILD]),
            response(SOURCES), response([build_two]),
            response(SOURCES), response([BUILD]),
        ]) as run:
            p1, r1 = probe.check(self.command)
            self.assertIsNone(r1)
            self.assertEqual(run.call_count, 2)
            # Same policy hits cache
            p1_again, _ = probe.check(self.command)
            self.assertIs(p1_again, p1)
            self.assertEqual(run.call_count, 2)
            # Different allowed_mcps misses cache
            p2, r2 = probe.check(self.command, allowed_mcps=('two',))
            self.assertIsNone(r2)
            self.assertEqual(run.call_count, 4)
            self.assertIn('two_*', p2.env['OPENCODE_CONFIG_CONTENT'])
            # Different allow_slash_commands misses cache
            p3, r3 = probe.check(self.command, allow_slash_commands=True)
            self.assertIsNone(r3)
            self.assertEqual(run.call_count, 6)
            self.assertNotIn('OPENCODE_DISABLE_CLAUDE_CODE_SKILLS', p3.env)
