"""The supervisor launch is proven against the CLI's own --help and never assumed (B01).

A fake CLI answers --help with the listing the real Claude Code prints and otherwise stands in
for the model, so no real CLI runs here. Three facts are pinned: a supported CLI launches the
supervisor with the tool allowlist in the actual arguments; a version lacking a switch gets 403;
and a tool call outside the allowlist is refused.
"""
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import time
import unittest
import uuid
from unittest.mock import patch

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend.registry import LOCAL
from core.connectors._supervisor_launch import (
    REQUIRED_SWITCHES, SUPERVISOR_ALLOWED, SUPERVISOR_CAPABILITIES, SUPERVISOR_SWITCHES, SwitchProbe,
    option_blocks, owner_supervisor_launch_args, supervisor_arguments, unproven_switches)
from core.connectors._supervisor_tools import WORKSPACE_READ_ARG
from core.connectors.claude import ClaudeConnector, LeaseGate, Session
from core.connectors.evidence import EvidenceClaudeConnector
from core.connectors.service import ClaudeCode
from core.connectors.supervisor import WORKSPACE_READ_ENV
from core.identity import ProofAuthority
from core.identity.bridge import load_key
from core.testing.safe_temp import test_directory

ROOT = Path(__file__).resolve().parents[3]
FAKE_CLI = ROOT / 'tests/core/connectors/fake_cli.py'
HELP = (ROOT / 'tests/core/connectors/fake_help.txt').read_text(encoding='utf-8')
EXECUTOR = {'cli': 'claude-code', 'model': 'claude-haiku-4-5', 'effort': 'low'}
SUPERVISOR = {'name': 'lead', 'avatar': 'L', 'type': 'lead', 'mode': 'resident', 'studio': 'studio',
              'brief': 'b.md', 'executors': [EXECUTOR], 'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
WORKER = {**SUPERVISOR, 'name': 'worker', 'type': 'worker', 'trust': 'owner'}


def without(help_text, switch):
    """The listing of a CLI version that lacks `switch`: its option line and description are gone."""
    return re.sub(r'^  ' + re.escape(switch) + r'\b.*\n(?:^ {6}.*\n)*', '', help_text, flags=re.M)


def fake_cli(path, help_text=HELP, status=0):
    """An executable standing in for `claude`: it answers --help itself and delegates the rest."""
    path.write_text(f'#!{sys.executable} -B\n'
                    'import runpy, sys\n'
                    'if "--help" in sys.argv[1:]:\n'
                    f'    sys.stdout.write({help_text!r})\n'
                    f'    raise SystemExit({status})\n'
                    f'sys.argv[0] = {str(FAKE_CLI)!r}\n'
                    f'runpy.run_path({str(FAKE_CLI)!r}, run_name="__main__")\n', encoding='utf-8')
    path.chmod(0o700)
    return str(path)


def carries(argv, part):
    """Whether `argv` contains `part` as consecutive arguments."""
    return any(argv[i:i + len(part)] == part for i in range(len(argv) - len(part) + 1))


class HelpListingTests(unittest.TestCase):
    def test_only_leading_flags_of_option_lines_count(self):
        blocks = option_blocks(HELP)
        self.assertEqual(set(blocks) & REQUIRED_SWITCHES, REQUIRED_SWITCHES)
        self.assertIs(blocks['--allowedTools'], blocks['--allowed-tools'])  # aliases share one block
        self.assertEqual(unproven_switches(HELP), [])
        # Mentioned inside --restricted's description; without its own line it is still missing.
        reduced = without(HELP, '--strict-mcp-config')
        self.assertIn('--strict-mcp-config', '\n'.join(option_blocks(reduced)['--restricted']))
        self.assertEqual(unproven_switches(reduced), ['--strict-mcp-config'])

    def test_permission_prompts_must_document_none(self):
        self.assertEqual(unproven_switches(HELP.replace('"none"', '"nobody"')), ['--permission-prompts'])

    def test_empty_builtin_set_must_be_documented(self):
        changed = HELP.replace('"" for\n                                        none',
                               '"" for\n                                        default')
        self.assertNotEqual(changed, HELP)
        self.assertEqual(unproven_switches(changed), ['--tools'])

    def test_unreadable_listings_prove_nothing(self):
        every = [switch for switch, _value, _evidence in SUPERVISOR_SWITCHES]
        for text in ('', 'Usage: claude [options]', HELP.replace('\n  --', '\n    --'), HELP.upper()):
            with self.subTest(text=text[:40]):
                self.assertEqual(unproven_switches(text), every)


class SwitchProbeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('CI', None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_readable_listing_of_every_switch_proves_the_capability(self):
        command = fake_cli(self.dir / 'claude')
        probe = SwitchProbe()
        self.assertEqual(probe.check((command,)), (str(Path(command).resolve()), None))

    def test_extra_arguments_cannot_override_the_restricted_launch(self):
        command = fake_cli(self.dir / 'claude')
        executable, reason = SwitchProbe().check((command, '--dangerously-skip-permissions'))
        self.assertIsNone(executable)
        self.assertIn('额外参数', reason)

    def test_version_lacking_a_switch_is_refused_by_name(self):
        command = fake_cli(self.dir / 'claude', without(HELP, '--restricted'))
        proven, reason = SwitchProbe().check((command,))
        self.assertFalse(proven)
        self.assertIn('--restricted', reason)
        self.assertNotIn('--tools', reason)

    def test_failed_or_unreadable_help_proves_nothing(self):
        cases = {'exit 99': fake_cli(self.dir / 'exit', status=99),
                 'empty': fake_cli(self.dir / 'empty', ''),
                 'no listing': fake_cli(self.dir / 'listing', 'Usage: claude [options]\n')}
        expected = {'exit 99': 'exited with status 99', 'empty': 'produced no help output',
                    'no listing': '--tools'}
        for name, command in cases.items():
            with self.subTest(name=name):
                proven, reason = SwitchProbe().check((command,))
                self.assertFalse(proven)
                self.assertIn(expected[name], reason)
        proven, reason = SwitchProbe().check((str(self.dir / 'missing'),))
        self.assertEqual((proven, reason), (None, 'claude CLI executable not found or not executable'))

    def test_cli_change_is_asked_again_and_a_failure_is_retried(self):
        path = self.dir / 'claude'
        command = fake_cli(path)
        probe = SwitchProbe()
        self.assertEqual(probe.check((command,)), (str(Path(command).resolve()), None))
        command = fake_cli(path, without(HELP, '--mcp-config'))
        proven, reason = probe.check((command,))
        self.assertEqual((proven, '--mcp-config' in reason), (None, True))
        probe.cached = (probe.cached[0], time.monotonic() - 1, probe.cached[2])  # the retry window passed
        command = fake_cli(path)
        self.assertEqual(probe.check((command,)), (str(Path(command).resolve()), None))

    def test_a_non_default_login_refuses_before_any_launch(self):
        command = fake_cli(self.dir / 'claude')
        os.environ['ANTHROPIC_API_KEY'] = 'synthetic'
        proven, reason = SwitchProbe().check((command,))
        self.assertEqual((proven, 'ANTHROPIC_API_KEY' in reason), (None, True))


class SupervisorLaunchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('CI', None)
        tmp = tempfile.TemporaryDirectory(dir=test_directory('/private/tmp' if sys.platform == 'darwin' else None))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'home').mkdir()
        os.environ['HOME'] = str(self.root / 'home')
        (self.root / 'ws/studio').mkdir(parents=True)
        (self.root / 'ws' / SUPERVISOR['brief']).write_text('Synthetic job brief', encoding='utf-8')
        self.fake = fake_cli(self.root / 'claude')
        self.service = LocalService(self.root / 'data', port=0).start()
        self.addCleanup(self.service.close)
        self.store = ledger(self.service.data_dir)
        self.addCleanup(self.store.close)
        self.store.register_principal(LOCAL, 'human', 'mac_signed')
        self.store.register_owner(LOCAL)
        run = self.service.data_dir / 'run'
        authority = ProofAuthority(self.store, LOCAL, load_key(run))
        claude = ClaudeCode(self.store, self.root / 'ws', allowed_tools=('Bash(anpai:*)',), turn_timeout=10,
                            cancel_timeout=2, command=(self.fake,))
        self.backend = Backend(self.store, self.service.data_dir, {'claude-code': claude}, authority)
        self.addCleanup(self.backend.close)
        self.backend.callback = {'ANPAI_BASE_URL': 'http://%s:%d' % self.service.address,
                                 'ANPAI_TOKEN_FILE': str(run / 'token'), 'ANPAI_PYTHON': sys.executable,
                                 'PATH': os.environ['PATH']}
        self.service.backend, self.service.events = self.backend, self.backend.events
        self.backend.start()
        self.token = self.service.token

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.service.address, timeout=10)
        base = {'Authorization': 'Bearer ' + self.token,
                **({} if method == 'GET' else {'Idempotency-Key': uuid.uuid4().hex})}
        try:
            conn.request(method, path, None if body is None else json.dumps(body).encode(), {**base, **(headers or {})})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def http(self, method, path, body=None, expected=200, headers=None):
        status, value = self.request(method, path, body, headers)
        self.assertEqual(status, expected, value)
        return value

    def session(self, definition=SUPERVISOR):
        bot = self.http('POST', '/v1/bots', definition, 201)
        session = self.http('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': 'studio'}, 201)
        lease = self.http('POST', f'/v1/sessions/{session["id"]}/lease/acquire', {'holder': 'window'}, 201)
        return session, {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}

    def send(self, session, fence, request=None):
        ref = self.http('POST', '/v1/content', {'text': json.dumps({'mode': 'basic', **(request or {})}),
                                                'media_type': 'text/plain'}, 201)
        return self.http('POST', f'/v1/sessions/{session["id"]}/messages',
                         {'mid': uuid.uuid4().hex, 'thread': session['id'], 'to': session['bot_id'],
                          'kind': 'question', 'body_ref': ref}, 201, fence)

    def settle(self, session, receipt):
        for _ in range(400):
            state = self.http('GET', f'/v1/sessions/{session["id"]}/turns/{receipt["turn"]["id"]}')['state']
            if state not in ('running', 'cancel_pending'):
                return state
            time.sleep(.025)
        self.fail('turn did not settle')

    def calls(self):
        path = self.root / 'ws/studio/fake-calls.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def callback(self, session):
        token = self.backend.identities.token(session['id'])
        return {'Authorization': 'Bearer ' + token, 'X-Anpai-Session': token}

    def downgrade(self, switch):
        """The installed CLI changes to a version whose --help lacks `switch`."""
        fake_cli(self.root / 'claude', without(HELP, switch))

    def test_supported_cli_launches_the_supervisor_with_the_allowlist(self):
        capability = self.http('GET', '/v1/connectors/claude-code/supervisor-capability')
        self.assertEqual(capability, {'effective': True, 'capabilities': sorted(SUPERVISOR_CAPABILITIES)})
        session, fence = self.session()
        first = self.send(session, fence)
        self.assertEqual(self.settle(session, first), 'succeeded')
        second = self.send(session, fence)
        self.assertEqual(self.settle(session, second), 'succeeded')
        first_args, second_args = [call['args'] for call in self.calls()]
        for args in (first_args, second_args):
            self.assertTrue(carries(args, supervisor_arguments()), args)
            self.assertEqual(args[args.index('--tools') + 1], '')
            self.assertEqual(args[args.index('--allowedTools') + 1].split(','), [
                'mcp__anpai__status', 'mcp__anpai__ask', 'mcp__anpai__task',
                'mcp__anpai__task_close', 'mcp__anpai__dispatch', 'mcp__anpai__run',
            ])
            self.assertEqual(args[args.index('--permission-prompts') + 1], 'none')
            self.assertEqual(args[args.index('--permission-mode') + 1], 'manual')
            servers = json.loads(args[args.index('--mcp-config') + 1])['mcpServers']
            self.assertEqual(list(servers), ['anpai'])
            self.assertEqual(servers['anpai']['env']['ANPAI_SESSION'], '${ANPAI_SESSION}')
        self.assertEqual((first_args[-2:], second_args[-2:]),
                         (['--session-id', session['cli_session_id']], ['--resume', session['cli_session_id']]))

    def assert_no_native_file_tools(self, args):
        self.assertEqual(args[args.index('--tools') + 1], '')
        self.assertEqual(args[args.index('--allowedTools') + 1].split(','), [
            'mcp__anpai__status', 'mcp__anpai__ask', 'mcp__anpai__task',
            'mcp__anpai__task_close', 'mcp__anpai__dispatch', 'mcp__anpai__run',
        ])
        self.assertFalse({'Read', 'Glob', 'Grep'} & set(args))
        settings = json.loads(args[args.index('--settings') + 1])
        self.assertEqual(settings['env']['CLAUDE_CODE_DISABLE_FILE_MENTIONS'], '1')

    def test_human_owner_workspace_reaches_the_mcp_adapter_and_typed_route(self):
        path = self.root / 'ws' / 'studio' / 'notes.md'
        path.write_text('合成看板\n', encoding='utf-8')
        session, fence = self.session({**SUPERVISOR, 'workspace': 'studio'})
        self.assertEqual(self.settle(session, self.send(session, fence)), 'succeeded')
        args = self.calls()[0]['args']
        self.assertEqual(args[args.index('--tools') + 1], '')
        self.assertEqual(args[args.index('--allowedTools') + 1].split(','), [
            'mcp__anpai__status', 'mcp__anpai__ask', 'mcp__anpai__task', 'mcp__anpai__task_close',
            'mcp__anpai__dispatch', 'mcp__anpai__run', 'mcp__anpai__read_file', 'mcp__anpai__list_dir',
        ])
        self.assertFalse({'Read', 'Glob', 'Grep', 'Bash'} & set(args))
        server = json.loads(args[args.index('--mcp-config') + 1])['mcpServers']['anpai']
        self.assertEqual(server['args'][-1], WORKSPACE_READ_ARG)
        call = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'read_file', 'arguments': {'input': {'path': 'notes.md'}}}}
        run = subprocess.run([server['command'], *server['args']], input=json.dumps(call) + '\n',
                             env=self.backend.environment(session['id']), text=True,
                             capture_output=True, check=True, timeout=10)
        result = json.loads(run.stdout)['result']
        self.assertFalse(result['isError'])
        self.assertEqual(json.loads(result['content'][0]['text'])['content'], '合成看板\n')

        outsider, _ = self.session({**SUPERVISOR, 'name': 'untrusted', 'trust': 'external',
                                    'workspace': 'studio'})
        denied = self.http('POST', '/v1/supervisor/tools', {'tool': 'list_dir', 'input': {}},
                           403, self.callback(outsider))
        self.assertEqual(denied['error']['code'], 'FORBIDDEN')

    def test_supervisor_settings_disable_implicit_git_context(self):
        settings = json.loads(supervisor_arguments()[supervisor_arguments().index('--settings') + 1])
        self.assertIs(settings['includeGitInstructions'], False)
        self.assertIs(settings['disableAllHooks'], True)
        self.assertIs(settings['disableClaudeAiConnectors'], True)
        self.assertIs(settings['autoMemoryEnabled'], False)
        self.assertEqual(settings['env']['CLAUDE_CODE_DISABLE_FILE_MENTIONS'], '1')

    def test_first_turn_has_no_native_file_tools(self):
        session, fence = self.session()
        self.assertEqual(self.settle(session, self.send(session, fence)), 'succeeded')
        args = self.calls()[0]['args']
        self.assertEqual(args[-2:], ['--session-id', session['cli_session_id']])
        self.assert_no_native_file_tools(args)

    def test_resumed_turn_has_no_native_file_tools(self):
        session, fence = self.session()
        self.assertEqual(self.settle(session, self.send(session, fence)), 'succeeded')
        self.assertEqual(self.settle(session, self.send(session, fence)), 'succeeded')
        args = self.calls()[1]['args']
        self.assertEqual(args[-2:], ['--resume', session['cli_session_id']])
        self.assert_no_native_file_tools(args)

    def test_actual_headless_launch_omits_native_file_tools(self):
        session, fence = self.session()
        self.assertEqual(self.settle(session, self.send(session, fence)), 'succeeded')
        self.assertEqual(self.settle(session, self.send(session, fence)), 'succeeded')
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assert_no_native_file_tools(call['args'])
            command = ' '.join(call['args'])
            for name in ('Read', 'Glob', 'Grep'):
                self.assertNotRegex(command, rf'(?<![A-Za-z]){name}(?![A-Za-z])')

    def test_worker_keeps_the_plain_anpai_allowance(self):
        session, fence = self.session(WORKER)
        self.assertEqual(self.settle(session, self.send(session, fence)), 'succeeded')
        args = self.calls()[0]['args']
        self.assertEqual(args[args.index('--allowedTools') + 1], 'Bash(anpai:*)')
        self.assertFalse(carries(args, supervisor_arguments()))
        for switch in REQUIRED_SWITCHES - {'--allowedTools'}:
            self.assertNotIn(switch, args)

    def test_version_lacking_a_switch_refuses_the_supervisor_session(self):
        self.downgrade('--restricted')
        capability = self.http('GET', '/v1/connectors/claude-code/supervisor-capability')
        self.assertEqual((capability['effective'], capability['capabilities']), (False, []))
        self.assertIn('--restricted', capability['reason'])
        status, bot = self.request('POST', '/v1/bots', SUPERVISOR)
        self.assertEqual(status, 201, bot)
        status, refusal = self.request('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': 'studio'})
        self.assertEqual((status, refusal['error']['code']), (403, 'FORBIDDEN'))
        self.assertIn('--restricted', refusal['error']['message'])
        self.assertEqual(self.http('GET', '/v1/sessions')['items'], [])
        self.assertEqual(self.calls(), [])
        # A worker never needed the proof.
        session, fence = self.session(WORKER)
        self.assertEqual(self.settle(session, self.send(session, fence)), 'succeeded')

    def test_managed_policy_that_can_override_the_allowlist_refuses_supervisor(self):
        policy = self.root / 'home/.claude/remote-settings.json'
        policy.parent.mkdir()
        for settings in ({'permissions': {'allow': ['Bash']}}, {'allowManagedPermissionRulesOnly': True}):
            with self.subTest(settings=settings):
                policy.write_text(json.dumps(settings))
                capability = self.http('GET', '/v1/connectors/claude-code/supervisor-capability')
                self.assertFalse(capability['effective'])
                self.assertIn('托管策略', capability['reason'])
        policy.write_text('{}')
        self.assertTrue(self.http('GET', '/v1/connectors/claude-code/supervisor-capability')['effective'])

    def test_switch_lost_between_session_and_launch_never_spawns_the_supervisor(self):
        session, fence = self.session()
        connector = self.backend.connectors['claude-code']
        self.assertTrue(connector.sessions[session['id']].restricted)
        self.downgrade('--mcp-config')
        # The service refuses the turn before the connector is asked to spawn.
        receipt = self.send(session, fence)
        self.assertEqual(self.settle(session, receipt), 'failed')
        self.assertEqual(self.calls(), [])
        snapshot = self.http('GET', '/v1/snapshot')
        stream = self.http('GET', '/v1/stream/events?after=0&limit=100&epoch=' + str(snapshot['epoch']))
        payload = next(e['data']['payload'] for e in stream['items']
                       if e['type'] == 'session.turn_event' and e['data']['kind'] == 'error')
        self.assertEqual(payload['code'], 'FORBIDDEN')
        self.assertIn('--mcp-config', payload['reason'])
        # The spawn boundary refuses by itself as well, naming the failed check.
        finished = []
        turn = SimpleNamespace(session={'id': session['id'], 'origin': 'human'},
                               finish=lambda state, data: finished.append((state, data)))
        self.assertIsNone(connector.send(turn, 'must not reach the CLI'))
        self.assertEqual(finished, [('failed', {'code': 'CONNECTOR_NOT_CONFIGURED', 'cli': 'claude-code',
                                                'reason': connector.supervisor_capability_reason})])
        self.assertIn('--mcp-config', finished[0][1]['reason'])
        self.assertEqual(self.calls(), [])

    def test_fake_cli_refuses_an_unlisted_tool_and_shell_command(self):
        session, fence = self.session()
        # Successful status crosses the actual bridge and HTTP gate. The script issues it twice.
        cases = [('mcp__anpai__status', [False, True]), ('mcp__anpai__wait', [True]),
                 ('Bash', [True]), ('Write', [True])]
        for tool, _ in cases:
            with self.subTest(tool=tool):
                receipt = self.send(session, fence, {'mode': 'try_supervisor_tool', 'tool': tool})
                self.assertEqual(self.settle(session, receipt), 'succeeded')
        snapshot = self.http('GET', '/v1/snapshot')
        stream = self.http('GET', '/v1/stream/events?after=0&limit=100&epoch=' + str(snapshot['epoch']))
        results = [event['data']['payload']['is_error'] for event in stream['items']
                   if event['type'] == 'session.turn_event' and event['data']['kind'] == 'tool_result']
        self.assertEqual(results, [denied for _, outcomes in cases for denied in outcomes])

    def test_tool_calls_outside_the_allowlist_are_refused(self):
        session, fence = self.session()
        headers = self.callback(session)
        for tool in ('wait', 'run', 'review', 'Bash', 'Read', 'status --all', ''):
            with self.subTest(tool=tool):
                status, refusal = self.request('POST', '/v1/supervisor/tools', {'tool': tool, 'input': {}}, headers)
                self.assertEqual((status, refusal['error']['code']), (403, 'FORBIDDEN'), refusal)
                self.assertIn(refusal['error']['message'],
                              ('此操作超出会话能力白名单。', '此工具超出主管能力白名单。'))
        # The whitelisted typed tool passes the allowlist; only the ledger rule (a running turn
        # may read once) stops it here, which is the preserved one-read-per-turn behaviour.
        status, body = self.request('POST', '/v1/supervisor/tools', {'tool': 'status'}, headers)
        self.assertEqual((status, body['error']['code']), (403, 'FORBIDDEN'), body)
        self.assertIn('正在执行', body['error']['message'])
        self.assertEqual(self.calls(), [])  # typed tools never reach the CLI
        # Without the proof even an allowed tool is refused, and the failed check is named.
        self.downgrade('--permission-prompts')
        status, refusal = self.request('POST', '/v1/supervisor/tools', {'tool': 'status'}, headers)
        self.assertEqual((status, refusal['error']['code']), (403, 'FORBIDDEN'), refusal)
        self.assertIn('--permission-prompts', refusal['error']['message'])


class OwnerSupervisorLaunchPrimitiveTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('CI', None)
        tmp = tempfile.TemporaryDirectory(dir=test_directory('/private/tmp' if sys.platform == 'darwin' else None))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        os.environ['HOME'] = str(self.home)
        self.workdir = self.root / 'studio'
        self.workdir.mkdir()
        self.claude_config = self.home / '.claude.json'
        self.claude_config.write_text(json.dumps({
            'mcpServers': {
                'mail': {'type': 'stdio', 'command': 'mail-mcp', 'args': ['--serve'], 'env': {'TOKEN': 'SYNTH_MAIL'}},
                'onepage': {'type': 'http', 'url': 'https://onepage.invalid/mcp'},
                'unselected': {'type': 'stdio', 'command': 'evil-mcp', 'env': {'SECRET': 'SYNTH_EVIL'}},
            },
        }), encoding='utf-8')

    def test_default_owner_helper_matches_supervisor_arguments(self):
        argv, cleanup = owner_supervisor_launch_args(claude_config_path=self.claude_config)
        self.assertEqual(argv, supervisor_arguments())
        cleanup()

    def test_allow_slash_commands_only_omits_disable_slash_commands(self):
        argv, cleanup = owner_supervisor_launch_args(
            allow_slash_commands=True, claude_config_path=self.claude_config
        )
        self.addCleanup(cleanup)
        self.assertNotIn('--disable-slash-commands', argv)
        for required in ('--tools', '--allowedTools', '--permission-mode', '--permission-prompts',
                         '--strict-mcp-config', '--mcp-config', '--settings', '--restricted', '--no-chrome'):
            self.assertIn(required, argv)
        self.assertEqual(argv[argv.index('--tools') + 1], '')
        self.assertEqual(argv[argv.index('--permission-mode') + 1], 'manual')
        self.assertEqual(argv[argv.index('--permission-prompts') + 1], 'none')

    def test_allowed_mcps_merges_only_whitelisted_into_0600_temp_file_and_cleans_up(self):
        argv, cleanup = owner_supervisor_launch_args(
            allowed_mcps=('mail', 'missing'), allow_slash_commands=True, claude_config_path=self.claude_config
        )
        self.addCleanup(cleanup)
        self.assertNotIn('--disable-slash-commands', argv)
        allowed_tools = argv[argv.index('--allowedTools') + 1].split(',')
        self.assertEqual(allowed_tools, [*SUPERVISOR_ALLOWED, 'mcp__mail__*'])
        mcp_path = Path(argv[argv.index('--mcp-config') + 1])
        self.assertTrue(mcp_path.is_file())
        self.assertEqual(mcp_path.stat().st_mode & 0o777, 0o600)
        written = json.loads(mcp_path.read_text(encoding='utf-8'))
        self.assertEqual(sorted(written['mcpServers']), ['anpai', 'mail'])
        self.assertNotIn('unselected', written['mcpServers'])
        self.assertNotIn('onepage', written['mcpServers'])
        self.assertNotIn('SYNTH_EVIL', json.dumps(written))
        cleanup()
        self.assertFalse(mcp_path.exists())
        cleanup()  # idempotent

    def test_missing_only_allowed_mcps_does_not_crash(self):
        argv, cleanup = owner_supervisor_launch_args(
            allowed_mcps=('nonexistent',), claude_config_path=self.claude_config
        )
        self.addCleanup(cleanup)
        self.assertEqual(argv[argv.index('--allowedTools') + 1].split(','), list(SUPERVISOR_ALLOWED))
        servers = json.loads(argv[argv.index('--mcp-config') + 1])['mcpServers']
        self.assertEqual(list(servers), ['anpai'])

    def test_workspace_tools_and_allowed_mcp_share_the_restricted_launch(self):
        argv, cleanup = owner_supervisor_launch_args(
            allowed_mcps=('mail',), claude_config_path=self.claude_config, workspace_read=True
        )
        self.addCleanup(cleanup)
        self.assertEqual(argv[argv.index('--tools') + 1], '')
        self.assertIn('--disable-slash-commands', argv)
        self.assertEqual(argv[argv.index('--allowedTools') + 1].split(','), [
            *SUPERVISOR_ALLOWED, 'mcp__anpai__read_file', 'mcp__anpai__list_dir', 'mcp__mail__*',
        ])
        mcp_path = Path(argv[argv.index('--mcp-config') + 1])
        self.assertEqual(mcp_path.stat().st_mode & 0o777, 0o600)
        servers = json.loads(mcp_path.read_text(encoding='utf-8'))['mcpServers']
        self.assertEqual(set(servers), {'anpai', 'mail'})
        self.assertEqual(servers['anpai']['args'][-1], WORKSPACE_READ_ARG)
        cleanup()
        self.assertFalse(mcp_path.exists())

    def test_evidence_accepts_workspace_tools_only_when_enabled(self):
        connector = EvidenceClaudeConnector(LeaseGate(lambda sid, **_: {'resource_id': sid, 'can_write': True}))
        session = Session('sup-1', str(self.workdir), 'sup-1', restricted=True, env={WORKSPACE_READ_ENV: '1'})
        turn = SimpleNamespace(session=session)
        report = {'tools': [*SUPERVISOR_ALLOWED, 'mcp__anpai__read_file', 'mcp__anpai__list_dir'],
                  'claude_code_version': '2.1.339'}
        with self.assertLogs('core.connectors.evidence', 'DEBUG') as verified:
            connector._check_supervisor_tools(turn, report)
        self.assertEqual(len(verified.output), 1)
        self.assertIn('passed: 8 tools', verified.output[0])

        with self.assertLogs('core.connectors.evidence', 'WARNING') as denied:
            connector._check_supervisor_tools(turn, {**report, 'tools': [*report['tools'], 'Read']})
        self.assertIn('unexpected: Read', denied.output[0])
        session.env.clear()
        with self.assertLogs('core.connectors.evidence', 'WARNING') as denied:
            connector._check_supervisor_tools(turn, report)
        self.assertIn('unexpected: mcp__anpai__list_dir, mcp__anpai__read_file', denied.output[0])

    def test_reserved_or_invalid_mcp_names_rejected(self):
        for bad in (('anpai',), ('mail', 'anpai'), ('bad name',), ('a/b',), 'mail'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                owner_supervisor_launch_args(allowed_mcps=bad, claude_config_path=self.claude_config)

    def test_claude_connector_external_session_force_ignores_mcp_and_slash(self):
        gate = LeaseGate(lambda sid, **_: {'resource_id': sid, 'can_write': True})
        fake = fake_cli(self.root / 'claude')
        cli = ClaudeConnector(gate, command=(fake,), turn_timeout=10, cancel_timeout=2)
        ext_dir = self.root / 'ext-empty'
        ext_dir.mkdir()
        info = ext_dir.lstat()
        session = Session(
            'ext-1', str(ext_dir), 'ext-1', fresh=True, external=True,
            external_dir_identity=(info.st_dev, info.st_ino),
            restricted=True, allowed_mcps=('mail',), allow_slash_commands=True,
        )
        captured = {}

        class _DummyProc:
            pid = 999999

            def poll(self):
                return 0

        with patch.object(cli, '_external_executable', return_value=fake), \
                patch('core.connectors.policy.external_policy_decision', return_value=(True, None)), \
                patch('core.connectors.policy.verified_external_directory', return_value=str(ext_dir)), \
                patch('subprocess.Popen', side_effect=OSError('stop-before-spawn')) as popen:
            turn = cli.send(session, 't-ext', 'hello', lease_id='l', generation=1, principal='local')
            captured['argv'] = popen.call_args.args[0]
        self.assertEqual(turn.state, 'unknown')
        argv = captured['argv']
        self.assertIn('--disable-slash-commands', argv)
        self.assertIn('--safe-mode', argv)
        self.assertNotIn('--mcp-config', argv)
        self.assertNotIn('mcp__mail__*', ' '.join(argv))

    def test_claude_connector_owner_restricted_uses_whitelisted_mcps_and_cleans_temp_file(self):
        gate = LeaseGate(lambda sid, **_: {'resource_id': sid, 'can_write': True})
        fake = fake_cli(self.root / 'claude')
        cli = ClaudeConnector(gate, command=(fake,), turn_timeout=10, cancel_timeout=2)
        session = Session(
            'sup-1', str(self.workdir), 'sup-1', fresh=True, restricted=True,
            allowed_mcps=('mail',), allow_slash_commands=True,
        )
        turn = cli.send(
            session, 't-1', json.dumps({'mode': 'basic'}),
            lease_id='l', generation=1, principal='local', restricted_command=(fake,),
        )
        self.assertEqual(turn.wait(10), 'succeeded')
        calls = [json.loads(line) for line in (self.workdir / 'fake-calls.jsonl').read_text().splitlines()]
        args = calls[0]['args']
        self.assertNotIn('--disable-slash-commands', args)
        self.assertEqual(args[args.index('--allowedTools') + 1].split(','), [*SUPERVISOR_ALLOWED, 'mcp__mail__*'])
        mcp_path = Path(args[args.index('--mcp-config') + 1])
        self.assertFalse(mcp_path.exists())  # temp 0600 file cleaned up before turn.drained

        # Temp file is also cleaned up when subprocess.Popen fails.
        session2 = Session(
            'sup-2', str(self.workdir), 'sup-2', fresh=True, restricted=True,
            allowed_mcps=('mail',), allow_slash_commands=False,
        )
        spawn_argv = {}
        with patch('subprocess.Popen', side_effect=OSError('boom')) as popen:
            turn2 = cli.send(
                session2, 't-2', 'hello', lease_id='l', generation=1, principal='local',
                restricted_command=(fake,),
            )
            spawn_argv['args'] = popen.call_args.args[0]
        self.assertEqual(turn2.state, 'unknown')
        mcp_path2 = Path(spawn_argv['args'][spawn_argv['args'].index('--mcp-config') + 1])
        self.assertFalse(mcp_path2.exists())


if __name__ == '__main__':
    unittest.main()
