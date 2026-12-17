"""Run explicitly: python3.12 tests/ui/checks.py. Never starts an App."""
import ast
import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import core.testing
import evidence
import fixture
import harness
import milestones
import run
import runtime
from fake_work import ARTIFACT, HANDOFFS, NOTES, TITLES


class HelperSigningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='anpai-helper-signing-', dir='/private/tmp')
        self.addCleanup(tmp.cleanup)
        self.helper = Path(tmp.name) / 'AnpaiAX'
        self.stamp = self.helper.with_suffix('.sha256')
        self.fingerprint = 'A' * 40
        self.identity_output = self.identity_line(self.fingerprint, harness.SIGNING_IDENTITY)
        self.commands = []

    @staticmethod
    def identity_line(fingerprint, name):
        return f'  1) {fingerprint} "{name}"\n     1 valid identities found\n'

    def fake_run(self, command, **kwargs):
        self.commands.append(command)
        if command[0] == '/usr/bin/security':
            return subprocess.CompletedProcess(command, 0, self.identity_output, '')
        if command[0] == '/usr/bin/codesign':
            return subprocess.CompletedProcess(command, 0)
        raise AssertionError(command)

    def compile_fixture(self, path):
        path.write_bytes(b'fixture helper')

    def test_fixed_identity_identifier_and_stable_cache(self):
        with patch.object(harness, 'HELPER', self.helper), \
             patch.object(harness, 'compile_helper', side_effect=self.compile_fixture) as compile_mock, \
             patch.object(harness.subprocess, 'run', side_effect=self.fake_run):
            self.assertEqual(harness.prepare_helper(), self.helper)
            self.assertEqual(harness.prepare_helper(), self.helper)
        compile_mock.assert_called_once()
        self.assertEqual(self.commands, [
            ['/usr/bin/security', 'find-identity', '-v', '-p', 'codesigning'],
            ['/usr/bin/codesign', '--force', '--sign', harness.SIGNING_IDENTITY,
             '--identifier', harness.SIGNING_IDENTIFIER, str(self.helper.with_name('.AnpaiAX-building'))],
            ['/usr/bin/security', 'find-identity', '-v', '-p', 'codesigning'],
        ])
        self.assertEqual(self.stamp.read_text().splitlines()[1:],
                         [harness.SIGNING_IDENTITY, harness.SIGNING_IDENTIFIER, self.fingerprint])

    def test_old_stamp_and_changed_identity_or_certificate_trigger_rebuild(self):
        self.helper.write_bytes(b'old temporary signature')
        self.stamp.write_text('old digest\n')
        with patch.object(harness, 'HELPER', self.helper), \
             patch.object(harness, 'compile_helper', side_effect=self.compile_fixture) as compile_mock, \
             patch.object(harness.subprocess, 'run', side_effect=self.fake_run):
            harness.prepare_helper()
            self.fingerprint = 'B' * 40
            self.identity_output = self.identity_line(self.fingerprint, harness.SIGNING_IDENTITY)
            harness.prepare_helper()
            with patch.object(harness, 'SIGNING_IDENTITY', 'Another UI test identity'):
                self.identity_output = self.identity_line(self.fingerprint, harness.SIGNING_IDENTITY)
                harness.prepare_helper()
                self.assertEqual(self.stamp.read_text().splitlines()[1], harness.SIGNING_IDENTITY)
        self.assertEqual(compile_mock.call_count, 3)
        self.assertEqual(len([command for command in self.commands if command[0] == '/usr/bin/codesign']), 3)

    def test_source_and_redaction_changes_trigger_rebuild(self):
        source_dir = self.helper.parent / 'source'
        source_dir.mkdir()
        source, fields = source_dir / 'AXDriver.swift', source_dir / 'fields.json'
        source.write_text('source one')
        fields.write_text('fields one')
        with patch.object(harness, 'HELPER', self.helper), patch.object(harness, 'HERE', source_dir), \
             patch.object(harness, 'AX_FIELDS', fields), \
             patch.object(harness, 'compile_helper', side_effect=self.compile_fixture) as compile_mock, \
             patch.object(harness.subprocess, 'run', side_effect=self.fake_run):
            harness.prepare_helper()
            source.write_text('source two')
            harness.prepare_helper()
            fields.write_text('fields two')
            harness.prepare_helper()
        self.assertEqual(compile_mock.call_count, 3)

    def test_missing_or_untrusted_identity_refuses_without_fallback(self):
        self.helper.write_bytes(b'existing helper')
        self.stamp.write_text('existing stamp\n')
        for output in ('     0 valid identities found\n',
                       self.identity_line(self.fingerprint, harness.SIGNING_IDENTITY + ' suffix'),
                       self.identity_line(self.fingerprint, harness.SIGNING_IDENTITY).replace('"\n',
                                                                                             '" (untrusted)\n')):
            with self.subTest(output=output):
                self.identity_output = output
                self.commands.clear()
                with patch.object(harness, 'HELPER', self.helper), \
                     patch.object(harness, 'compile_helper') as compile_mock, \
                     patch.object(harness.subprocess, 'run', side_effect=self.fake_run):
                    with self.assertRaisesRegex(RuntimeError, 'tests/ui/make-signing-identity.sh'):
                        harness.prepare_helper()
                compile_mock.assert_not_called()
                self.assertEqual([cmd[0] for cmd in self.commands], ['/usr/bin/security'])
                self.assertEqual(self.helper.read_bytes(), b'existing helper')
                self.assertEqual(self.stamp.read_text(), 'existing stamp\n')

    def test_ambiguous_or_failed_identity_query_refuses(self):
        self.identity_output += self.identity_line('B' * 40, harness.SIGNING_IDENTITY)
        with patch.object(harness, 'HELPER', self.helper), \
             patch.object(harness, 'compile_helper') as compile_mock, \
             patch.object(harness.subprocess, 'run', side_effect=self.fake_run):
            with self.assertRaisesRegex(RuntimeError, '多个同名'):
                harness.prepare_helper()
            compile_mock.assert_not_called()
        with patch.object(harness, 'HELPER', self.helper), \
             patch.object(harness, 'compile_helper') as compile_mock, \
             patch.object(harness.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'security')):
            with self.assertRaisesRegex(RuntimeError, 'tests/ui/make-signing-identity.sh'):
                harness.prepare_helper()
            compile_mock.assert_not_called()

    def test_signing_failure_preserves_previous_helper_and_cleans_temporary_binary(self):
        self.helper.write_bytes(b'previous helper')
        self.stamp.write_text('previous stamp\n')

        def signing_failure(command, **kwargs):
            if command[0] == '/usr/bin/codesign':
                raise subprocess.CalledProcessError(1, command)
            return self.fake_run(command, **kwargs)

        with patch.object(harness, 'HELPER', self.helper), \
             patch.object(harness, 'compile_helper', side_effect=self.compile_fixture), \
             patch.object(harness.subprocess, 'run', side_effect=signing_failure):
            with self.assertRaises(subprocess.CalledProcessError):
                harness.prepare_helper()
        self.assertEqual(self.helper.read_bytes(), b'previous helper')
        self.assertEqual(self.stamp.read_text(), 'previous stamp\n')
        self.assertFalse(self.helper.with_name('.AnpaiAX-building').exists())


class IdentityScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='anpai-identity-script-', dir='/private/tmp')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.temp_dir = self.root / 'temp'
        self.temp_dir.mkdir()
        self.log = self.root / 'calls'
        tool_source = '''import os
from pathlib import Path
import sys

name = Path(sys.argv[0]).name
args = sys.argv[1:]
command = args[0]
with Path(os.environ['FAKE_LOG']).open('a') as log:
    log.write(name + ':' + command + '\\n')
if name == 'security':
    if command == 'login-keychain':
        print('    "fake login.keychain-db"')
    elif command == 'find-identity':
        assert args[1:] == ['-p', 'codesigning', 'fake login.keychain-db']
        if os.environ.get('FAKE_EXISTING'):
            print('1) ' + 'A' * 40 + ' "Anpai UI Test Signing (local)"')
        else:
            print('0 identities found')
    elif command == 'import':
        assert args[args.index('-k') + 1] == 'fake login.keychain-db'
        assert args[args.index('-T') + 1] == '/usr/bin/codesign'
        assert len(args[args.index('-P') + 1]) == 64
        assert Path(args[1]).is_file()
    elif command == 'add-trusted-cert':
        assert args[args.index('-p') + 1] == 'codeSign'
        assert args[args.index('-r') + 1] == 'trustRoot'
        assert args[args.index('-k') + 1] == 'fake login.keychain-db'
        assert Path(args[-1]).is_file()
        if os.environ.get('FAKE_TRUST_FAIL'):
            sys.exit(1)
    else:
        raise AssertionError(args)
elif name == 'openssl':
    if command == 'req':
        assert 'extendedKeyUsage=codeSigning' in args
        for flag in ('-keyout', '-out'):
            Path(args[args.index(flag) + 1]).write_text('fixture')
    elif command == 'rand':
        print('0' * 64)
    elif command == 'pkcs12':
        assert args[args.index('-passout') + 1] == 'env:ANPAI_UI_P12_PASSWORD'
        assert len(os.environ['ANPAI_UI_P12_PASSWORD']) == 64
        Path(args[args.index('-out') + 1]).write_text('fixture')
    else:
        raise AssertionError(args)
else:
    raise AssertionError(name)
'''
        for name in ('security', 'openssl'):
            tool = self.root / name
            tool.write_text('#!' + sys.executable + '\n' + tool_source)
            tool.chmod(0o700)
        script = (harness.HERE / 'make-signing-identity.sh').read_text()
        script = script.replace('/usr/bin/security', str(self.root / 'security'))
        script = script.replace('/usr/bin/openssl', str(self.root / 'openssl'))
        self.script = self.root / 'script.sh'
        self.script.write_text(script)

    def run_script(self, **extra_env):
        env = {'PATH': '/usr/bin:/bin', 'FAKE_LOG': str(self.log), 'TMPDIR': str(self.temp_dir), **extra_env}
        result = subprocess.run(['/bin/bash', str(self.script)], env=env, capture_output=True, text=True)
        self.assertNotIn('0' * 64, result.stdout + result.stderr)
        self.assertEqual(list(self.temp_dir.iterdir()), [])
        return result

    def test_creation_imports_codesign_only_and_trusts_code_signing(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('系统会要求确认', result.stdout)
        self.assertEqual(self.log.read_text().splitlines(), [
            'security:login-keychain', 'security:find-identity', 'openssl:req', 'openssl:rand',
            'openssl:pkcs12', 'security:import', 'security:add-trusted-cert'])

    def test_existing_identity_does_nothing(self):
        result = self.run_script(FAKE_EXISTING='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log.read_text().splitlines(), ['security:login-keychain', 'security:find-identity'])

    def test_failed_trust_reports_partial_import_and_cleans_up(self):
        result = self.run_script(FAKE_TRUST_FAIL='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('身份已导入，但未完成信任', result.stderr)


class ScreenLockStatusTests(unittest.TestCase):
    def assert_plist_status(self, root, expected):
        result = subprocess.CompletedProcess(args=['ioreg'], returncode=0, stdout=plistlib.dumps(root))
        with patch.object(harness.subprocess, 'run', return_value=result) as command:
            self.assertIs(harness.screen_lock_status(), expected)
        self.assertEqual(command.call_args.args[0], ['/usr/sbin/ioreg', '-n', 'Root', '-d1', '-a'])

    def test_locked_unlocked_and_missing_lock_key(self):
        for session, expected in (({'CGSSessionScreenIsLocked': True}, True),
                                  ({'CGSSessionScreenIsLocked': False}, False), ({}, False)):
            with self.subTest(session=session):
                session['kCGSSessionOnConsoleKey'] = True
                for root in ({'IOConsoleUsers': [session]}, [{'IOConsoleUsers': [session]}]):
                    self.assert_plist_status(root, expected)

    def test_only_the_current_console_session_is_used(self):
        background = {'kCGSSessionOnConsoleKey': False, 'CGSSessionScreenIsLocked': True}
        console = {'kCGSSessionOnConsoleKey': True, 'CGSSessionScreenIsLocked': False}
        self.assert_plist_status([{'IOConsoleUsers': [background, console]}], False)
        background['CGSSessionScreenIsLocked'], console['CGSSessionScreenIsLocked'] = False, True
        self.assert_plist_status([{'IOConsoleUsers': [background, console]}], True)
        del console['CGSSessionScreenIsLocked']
        self.assert_plist_status([{'IOConsoleUsers': [background, console]}], False)

    def test_missing_or_ambiguous_console_and_invalid_values_are_unknown(self):
        cases = [[], [{}], [{'IOConsoleUsers': []}],
                 [{'IOConsoleUsers': [{'kCGSSessionOnConsoleKey': False}]}],
                 [{'IOConsoleUsers': [{'kCGSSessionOnConsoleKey': 'yes'}]}],
                 [{'IOConsoleUsers': [{'kCGSSessionOnConsoleKey': True},
                                      {'kCGSSessionOnConsoleKey': 'yes'}]}],
                 [{'IOConsoleUsers': [{'kCGSSessionOnConsoleKey': True},
                                      {'kCGSSessionOnConsoleKey': True}]}],
                 [{'IOConsoleUsers': [{'kCGSSessionOnConsoleKey': True,
                                       'CGSSessionScreenIsLocked': 'false'}]}],
                 [{'IOConsoleUsers': [{'kCGSSessionOnConsoleKey': True,
                                       'CGSSessionScreenIsLocked': 0}]}]]
        for case in cases:
            with self.subTest(case=case):
                self.assert_plist_status(case, None)

    def test_unreadable_plist_and_ioreg_failure_are_unknown(self):
        for payload in (b'not a plist', b'<?xml version="1.0"?><plist><dict>'):
            result = subprocess.CompletedProcess(args=['ioreg'], returncode=0, stdout=payload)
            with patch.object(harness.subprocess, 'run', return_value=result):
                self.assertIsNone(harness.screen_lock_status())
        failures = (OSError('unavailable'), subprocess.TimeoutExpired('ioreg', 1),
                    subprocess.CalledProcessError(1, 'ioreg'))
        for failure in failures:
            with self.subTest(failure=type(failure).__name__), \
                 patch.object(harness.subprocess, 'run', side_effect=failure):
                self.assertIsNone(harness.screen_lock_status())


class GateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir='/private/tmp')
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.local, self.shared = root / 'local', root / 'shared'

    def test_cooldown_uses_completion_time_and_boundary(self):
        with harness.Gate(self.local, self.shared) as gate:
            gate.check(now=1000)
            gate.record('active', now=1000)
            with self.assertRaisesRegex(RuntimeError, '未确认正常退出'):
                gate.check(now=2000)
            gate.record('complete', now=2000)
            with self.assertRaisesRegex(RuntimeError, '10 分钟'):
                gate.check(now=2599)
            gate.check(now=2600)
            with self.assertRaisesRegex(RuntimeError, '10 分钟'):
                gate.check(now=1999)  # clock moved backwards

    def test_shared_gate_applies_across_checkouts(self):
        with harness.Gate(self.local, self.shared) as gate:
            gate.record('complete', now=1000)
        with harness.Gate(self.local.parent / 'other', self.shared) as gate:
            with self.assertRaisesRegex(RuntimeError, '10 分钟'):
                gate.check(now=1200)

    def test_lock_and_corrupt_records_fail_closed(self):
        with harness.Gate(self.local, self.shared) as gate:
            with self.assertRaisesRegex(RuntimeError, '已有一轮'):
                with harness.Gate(self.local.parent / 'other', self.shared):
                    pass
            (self.local / 'last-run.json').write_text('bad')
            with self.assertRaisesRegex(RuntimeError, '损坏'):
                gate.check(now=3000)

    def test_partial_write_stays_active(self):
        with harness.Gate(self.local, self.shared) as gate:
            gate.record('active', now=1000)
            (self.shared / 'last-run.json').unlink()
            with self.assertRaisesRegex(RuntimeError, '未确认正常退出'):
                gate.check(now=5000)


@unittest.skipUnless(harness.HELPER.is_file(), '先用 run.py --check 准备 AnpaiAX')
class AXTests(unittest.TestCase):
    def assert_trusted_reply(self, ax):
        self.addCleanup(ax.close)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            reply = ax.call('trusted')
        self.assertIs(reply.get('ok'), True)
        self.assertIsInstance(reply.get('trusted'), bool)
        return output.getvalue()

    def test_trusted_with_own_identity(self):
        ax = harness.AX()
        output = self.assert_trusted_reply(ax)
        if not ax.uses_own_identity:
            self.skipTest('本机没有独立授权的启动接口')
        self.assertIn('辅助功能授权按这个固定文件检查', output)

    def test_trusted_with_fallback(self):
        with patch.object(harness.ctypes, 'CDLL', return_value=object()):
            ax = harness.AX()
        output = self.assert_trusted_reply(ax)
        self.assertFalse(ax.uses_own_identity)
        self.assertIn('按启动它的终端', output)

    def test_request_cannot_supply_pid_or_echo_text(self):
        ax = harness.AX()
        self.addCleanup(ax.close)
        ax.stdin.write('{"command":"trusted","pid":1,"request":"private body"}\n')
        ax.stdin.flush()
        self.assertEqual(json.loads(ax.stdout.readline()), {'ok': False, 'error': 'INVALID_REQUEST'})


class AXBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix='anpai-ax-checks-', dir='/private/tmp')
        cls.addClassCleanup(tmp.cleanup)
        cls.binary = Path(tmp.name) / 'ax-checks'
        harness.compile_helper(cls.binary, checks=True)

    def check_swift(self, check, *args):
        subprocess.run([str(self.binary), check, *args], check=True, timeout=15)

    def test_foreign_elements_and_raw_ax_fields_are_rejected_in_swift(self):
        self.check_swift('redaction')
        dynamic = f"decision-d-{'a' * 32}-option-1"
        self.assertEqual(evidence.safe_node({'id': dynamic, 'role': 'AXButton'}), {'id': dynamic, 'role': 'AXButton'})
        for allowed in ('workspace-cancel', 'workspace-confirm'):
            self.assertEqual(evidence.safe_node({'id': allowed, 'role': 'AXButton'}), {'id': allowed, 'role': 'AXButton'})
        for identifier in (dynamic + '\n', dynamic + '٣', 'private id', 'workspace-path', 'workspace-studio', 'workspace-brief'):
            self.assertEqual(evidence.safe_node({'id': identifier, 'role': 'AXPrivateRole', 'subrole': 'AXPrivateSubrole'}),
                             {'id': '[已隐去]', 'id_length': len(identifier), 'role': 'other', 'subrole': 'other'})
        self.assertEqual(evidence.safe_node({'id': '[已隐去]', 'id_length': 21}),
                         {'id': '[已隐去]', 'id_length': 21})

    def test_confirmation_reselects_only_marked_new_modals(self):
        self.check_swift('confirmation')

    def test_kernel_start_time_binds_without_launch_date(self):
        with tempfile.TemporaryDirectory(prefix='anpai-ui-', dir='/private/tmp') as tmp:
            self.check_swift('binding-without-launch-date', tmp)

    def test_missing_kernel_start_time_rejects_binding(self):
        with tempfile.TemporaryDirectory(prefix='anpai-ui-', dir='/private/tmp') as tmp:
            self.check_swift('binding-without-kernel-time', tmp)

    def test_bundle_path_and_exited_binding_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix='anpai-ui-', dir='/private/tmp') as tmp:
            self.check_swift('binding', tmp)

    def test_recovery_does_not_press_when_there_is_no_known_cancel(self):
        source = (harness.HERE / 'AXDriver.swift').read_text()
        dismiss = source.split('func dismiss(', 1)[1].split('func error(', 1)[0]
        self.assertIn('["bot-cancel", "work-content-close", "workspace-cancel"]', dismiss)
        self.assertIn('["id": "bot-discard"], action: "press", buttonOnly: true', dismiss)
        milestones_source = (harness.HERE / 'milestones.py').read_text()
        self.assertIn("ui.press('bot-cancel')\n    ui.press('bot-discard')", milestones_source)
        self.assertIn('kAXCancelButtonAttribute', dismiss)
        self.assertNotIn('kAXCancelAction', source)
        self.assertNotIn('dropFirst()', dismiss)
        self.assertNotIn('"title":', dismiss)
        self.assertNotIn('.first', dismiss)

        ax = Mock()
        ax.call.return_value = {'ok': False, 'error': 'MODAL_UNCLOSABLE'}
        ui = runtime.UI(ax, None, {'id': 'supervisor'})
        with self.assertRaisesRegex(runtime.CheckFailed, '缺少已知的取消或关闭控件'):
            ui.recover()
        ax.call.assert_called_once_with('dismiss')

    def test_set_focuses_the_box_leaves_it_and_reads_the_value_back(self):
        # The box is focused before the write and left afterwards, and the reply carries what the
        # box shows once editing ended; runtime.UI.set only counts a write whose read-back holds.
        source = (harness.HERE / 'AXDriver.swift').read_text()
        self.assertIn('_ = scope.focus(node)', source)
        self.assertIn('scope.leave(node, in: tree)', source)
        self.assertIn('reply["read_back"] = scope.string(node, kAXValueAttribute) == value', source)
        leave = source.split('func leave(', 1)[1].split('func describe(', 1)[0]
        # The focus move stays in the box's own sheet or window, never the page behind a sheet.
        self.assertIn('tree.container(box)', leave)
        self.assertIn('tree.chain(index).contains(container)', leave)

    def test_stop_requires_the_current_owned_session_and_turn(self):
        self.check_swift('turn')
        bot = {'id': 'bot'}
        ax, service = Mock(), Mock()
        ui = runtime.UI(ax, service, bot)
        ui.bot = bot
        turn = runtime.Turn('bot', 'a' * 32, 'b' * 32)
        identity = {'session_id': turn.session_id, 'turn_id': turn.id}
        with patch.object(ui, 'latest', return_value={'id': turn.session_id}) as latest, \
             patch.object(ui, 'turn_state', return_value='running') as state:
            self.assertFalse(ui.visible_owned(turn))
            ui.sessions.add(turn.session_id)
            self.assertFalse(ui.visible_owned(turn))
            ui.turns[turn.session_id] = turn
            latest.return_value = {'id': 'other-session'}
            self.assertFalse(ui.visible_owned(turn))
            latest.return_value = {'id': turn.session_id}
            state.return_value = 'succeeded'
            self.assertFalse(ui.visible_owned(turn))
            ax.call.assert_not_called()
            state.return_value = 'running'
            ax.call.return_value = {'ok': False, 'error': 'TURN_IDENTITY_UNVERIFIED'}
            with self.assertRaisesRegex(runtime.CheckFailed, '核对选中会话'):
                ui.stop_turn(turn, timeout=0.01)
            ax.call.assert_called_once_with('check_owned_turn', **identity)
            ax.call.reset_mock()
            ax.call.side_effect = [{'ok': True}, {'ok': False, 'error': 'TURN_IDENTITY_UNVERIFIED'}]
            with self.assertRaisesRegex(runtime.CheckFailed, '打断前无法再核对'):
                ui.stop_turn(turn)
            self.assertEqual(ax.call.call_args_list, [call('check_owned_turn', **identity), call('stop_owned_turn', **identity)])
            ax.call.reset_mock()
            ax.call.side_effect = [{'ok': True}, {'ok': True}]
            ui.stop_turn(turn)
            self.assertEqual(ax.call.call_args_list, [call('check_owned_turn', **identity), call('stop_owned_turn', **identity)])

    def test_ready_waits_for_fake_to_finish_when_stop_identity_is_missing(self):
        bot = {'id': 'bot'}
        turn = runtime.Turn('bot', 'a' * 32, 'b' * 32)
        ax, service = Mock(), Mock()
        ax.call.return_value = {'ok': False, 'error': 'TURN_IDENTITY_UNVERIFIED'}
        service.process.poll.return_value = None
        ui = runtime.UI(ax, service, bot)
        ui.bot = bot
        ui.sessions.add(turn.session_id)
        ui.turns[turn.session_id] = turn

        def probe(action, label, _timeout):
            if label == '既有会话就绪':
                raise runtime.CheckFailed(label)
            return action()

        with patch.object(runtime, 'wait_for', probe), patch.object(ui, 'press'), patch.object(ui, 'lead'), \
             patch.object(ui, 'latest', return_value={'id': turn.session_id}), \
             patch.object(ui, 'turn_state', return_value='running'), \
             patch.object(ui, 'element', side_effect=lambda identifier, **_: identifier == 'conversation-input'):
            ui.ready(bot)
        ax.call.assert_called_once_with('check_owned_turn', session_id=turn.session_id, turn_id=turn.id)
        streams = [script['steps'] for script in fixture.configuration()['fake']['scripts']
                   if script['match'] in ('UI持续', 'UI未知')]
        self.assertEqual(len(streams), 2)
        for stream, result in streams:
            self.assertGreater(stream['count'], 0)
            self.assertEqual(result, {'result': 'success'})

    def test_confirmation_distinguishes_missing_modal_from_missing_button(self):
        def probe(action, label, _timeout):
            if not action():
                raise runtime.CheckFailed(label)

        for modal in (False, True):
            with self.subTest(modal=modal):
                ax = Mock()
                ax.call.side_effect = [{'ok': True}, {'ok': modal}, {'ok': False}]
                ui = runtime.UI(ax, None, {})
                with patch.object(ui, 'press'), patch.object(runtime, 'wait_for', probe):
                    reason = '弹层里找不到按钮' if modal else '提交后没出现弹层'
                    with self.assertRaisesRegex(runtime.CheckFailed, reason):
                        ui.confirm('resume', 'conversation-resume', Mock())
                self.assertEqual([call.args[0] for call in ax.call.call_args_list],
                                 ['arm_confirmation', 'modal', 'confirm'] if modal else ['arm_confirmation', 'modal'])


def probe_now(action, label, timeout=30):
    for _ in range(3):
        if result := action():
            return result
    raise runtime.CheckFailed(label)


class ConfirmationReceiptTests(unittest.TestCase):
    def test_signed_confirmation_uses_matching_receipt_after_ax_error(self):
        # m1-4/m1-7: the card's own button submits the pick, no dialog. An AX error on that
        # press may still have taken effect, so it is pressed once and the receipt decides.
        decision = {'id': 'fixture-decision', 'context': 'UI问题', 'options': ['A', 'B'], 'state': 'open'}
        signed = {**decision, 'state': 'answered', 'answer': 'B', 'answered_via': 'mac_signed', 'answered_by': 'fixture'}
        for changes in ({}, {'id': 'other'}, {'answer': 'A'}, {'answered_via': None}, {'answered_by': None}):
            with self.subTest(receipt_changes=changes):
                ax, service = Mock(), Mock()
                service.get.side_effect = [{'items': [decision]}, {'items': [decision]},
                                           *[{'items': [{**signed, **changes}]}] * 3]
                ui = runtime.UI(ax, service, {})
                presses = []

                def command(cmd, **args):
                    if cmd == 'press' and args.get('id') == 'decision-fixture-decision-submit':
                        presses.append(args['id'])
                        return {'ok': False, 'error': 'AX_-25204'}
                    return {'ok': True, 'matches': [True]}

                ax.call.side_effect = command
                with patch.object(runtime, 'wait_for', probe_now):
                    if changes:
                        with self.assertRaisesRegex(runtime.CheckFailed, '服务未确认'):
                            ui.answer(decision, 1)
                    else:
                        ui.answer(decision, 1)
                self.assertEqual(presses, ['decision-fixture-decision-submit'])
                self.assertNotIn('confirm', [entry.args[0] for entry in ax.call.call_args_list])

    def test_resumed_session_is_registered_before_later_ready_calls(self):
        # m1-8/new-session/m2-20: picker for multiple sessions, no start
        # button, and an empty text area without AXEnabled.
        nodes = [
            {'role': 'AXApplication', 'parent': None},
            {'role': 'AXWindow', 'subrole': 'AXStandardWindow', 'parent': 0},
            {'role': 'AXPopUpButton', 'parent': 1, 'description_length': 2, 'value_length': 13, 'enabled': True},
            {'id': 'conversation-input', 'role': 'AXTextArea', 'parent': 1, 'value_length': 0},
            {'id': 'conversation-send', 'role': 'AXButton', 'parent': 1, 'description_length': 6, 'enabled': False},
        ]
        bot = {'id': 'bot'}
        old = {'id': 'old', 'bot_id': bot['id'], 'state': 'unknown', 'started_at': 1,
               'cli': 'fake', 'cli_session_id': 'native', 'bot_version': 1, 'origin': 'human', 'workdir': 'ui'}
        resumed = {**old, 'id': 'resumed', 'state': 'idle', 'started_at': 2}
        ax, service = Mock(), Mock()
        service.get.return_value = {'items': [old]}
        service.process.poll.return_value = None
        ui = runtime.UI(ax, service, bot)
        ui.bot = bot
        ui.sessions.add(old['id'])
        turn = runtime.Turn(bot['id'], old['id'], 'turn')

        def command(cmd, **args):
            if cmd == 'confirm':
                if resumed in service.get.return_value['items']:
                    return {'ok': False, 'error': 'MODAL_NOT_FOUND'}
                service.get.return_value['items'].append(resumed)
                return {'ok': False, 'error': 'AX_-25204'}
            if cmd == 'wait':
                row = next((node for node in nodes if node.get('id') == args.get('id')), None)
                return {'ok': bool(row), 'node': row}
            return {'ok': True}

        def run_resume(step, action, **_):
            if step == 'm1-8':
                action()

        ax.call.side_effect = command
        # The restart setup is already represented by the old unknown session.
        with patch.object(runtime, 'wait_for', probe_now), patch.object(run, 'wait_for', probe_now), \
             patch.object(run, 'Suite') as suite, patch.object(ui, 'ready'), \
             patch.object(ui, 'send', return_value=turn), patch.object(ui, 'reply'), \
             patch.object(ui, 'wait_text'), patch.object(ui, 'restart_running_turn'):
            suite.return_value.run.side_effect = run_resume
            run.scenarios(ui, bot)
        self.assertEqual(ui.sessions, {old['id'], resumed['id']})
        with patch.object(runtime, 'wait_for', probe_now):
            ui.ready(bot)


class RuntimeReadinessTests(unittest.TestCase):
    def test_wait_text_omits_id_from_request(self):
        ax = harness.AX.__new__(harness.AX)
        ax.sequence = 0
        ax.stdin = io.StringIO()
        ax.stdout = io.StringIO('{"request":1,"matches":[true]}\n{"request":2,"matches":[true]}\n')
        ui = runtime.UI(ax, None, {})
        with patch.object(harness.select, 'select', return_value=([ax.stdout], [], [])):
            self.assertTrue(ui.wait_text('员工入口未显示'))
            self.assertTrue(ui.value_is('bot-name', '主管'))
        self.assertEqual([json.loads(line) for line in ax.stdin.getvalue().splitlines()], [
            {'command': 'match', 'request': 1, 'texts': ['员工入口未显示'], 'exact': False},
            {'command': 'match', 'request': 2, 'texts': ['主管'], 'exact': False, 'id': 'bot-name'},
        ])

    def test_ready_opens_session_before_input_probe_without_enabled(self):
        bot = {'id': 'bot'}
        old = {'id': 'old', 'bot_id': bot['id'], 'started_at': 1, 'state': 'unknown'}
        new = {'id': 'new', 'bot_id': bot['id'], 'started_at': 2, 'state': 'idle'}
        ax, service = Mock(), Mock()
        service.process.poll.return_value = None
        service.get.return_value = {'items': [old]}

        def call_ax(command, *, id, **args):
            if command == 'press':
                if id == 'conversation-start':
                    service.get.return_value['items'].append(new)
                return {'ok': True}
            if command == 'wait':
                if id in ('conversation-start', 'conversation-resume'):
                    if new in service.get.return_value['items']:
                        return {'ok': False, 'error': 'ELEMENT_UNAVAILABLE'}
                    return {'ok': True, 'node': {'id': id, 'enabled': True}}
                if id == 'conversation-input':
                    return {'ok': True, 'node': {'id': id, 'role': 'AXTextArea'}}
            self.fail(f'Unexpected AX request: {command} {id}')

        ax.call.side_effect = call_ax
        ui = runtime.UI(ax, service, bot)
        with patch.object(ui, 'open_session', wraps=ui.open_session) as open_session:
            ui.ready(bot)
        open_session.assert_called_once()
        self.assertEqual(ui.sessions, {new['id']})
        self.assertEqual([(item.args[0], item.kwargs['id']) for item in ax.call.call_args_list], [
            ('press', 'section-conversation'), ('press', 'lead-bot'),
            ('wait', 'conversation-start'), ('press', 'conversation-start'),
            ('wait', 'conversation-start'), ('wait', 'conversation-resume'), ('wait', 'conversation-input'),
        ])

    def test_ready_reuses_only_the_writable_session_owned_by_this_run(self):
        bot = {'id': 'bot'}
        session = {'id': 'existing', 'bot_id': bot['id'], 'started_at': 1, 'state': 'idle'}
        for owned, writable in ((True, True), (False, True), (True, False)):
            with self.subTest(owned=owned, writable=writable):
                service = Mock()
                service.process.poll.return_value = None
                service.get.return_value = {'items': [session]}
                ui = runtime.UI(None, service, bot)
                if owned:
                    ui.sessions.add(session['id'])

                def element(identifier, *, action=None):
                    if identifier == 'conversation-input' and action == 'set' and writable:
                        return {'id': identifier, 'role': 'AXTextArea'}
                    return None

                def probe(action, label, _timeout):
                    if result := action():
                        return result
                    raise runtime.CheckFailed(label)

                with patch.object(runtime, 'wait_for', probe), patch.object(ui, 'press'), \
                     patch.object(ui, 'element', side_effect=element), \
                     patch.object(ui, 'open_session') as open_session:
                    if owned and writable:
                        ui.ready(bot)
                    else:
                        with self.assertRaisesRegex(runtime.CheckFailed, '会话可写或可新建'):
                            ui.ready(bot)
                service.get.assert_any_call('/v1/sessions')
                open_session.assert_not_called()

    def test_ready_times_out_for_unknown_or_visible_resume(self):
        bot = {'id': 'bot'}
        for state, resume_visible in (('unknown', False), ('idle', True)):
            with self.subTest(state=state, resume_visible=resume_visible):
                session = {'id': 'existing', 'bot_id': bot['id'], 'started_at': 1, 'state': state}
                service = Mock()
                service.process.poll.return_value = None
                service.get.return_value = {'items': [session]}
                ui = runtime.UI(None, service, bot)
                ui.sessions.add(session['id'])
                clock = [0.0]
                sleeps = []

                def element(identifier, *, action=None):
                    if identifier == 'conversation-start':
                        return None
                    if identifier == 'conversation-resume':
                        return {'id': identifier} if resume_visible else None
                    if identifier == 'conversation-input' and action == 'set':
                        return {'id': identifier, 'role': 'AXTextArea'}
                    self.fail(f'Unexpected element probe: {identifier} {action}')

                def advance(seconds):
                    sleeps.append(seconds)
                    clock[0] += seconds

                with patch.object(ui, 'press') as press, patch.object(ui, 'lead'), \
                     patch.object(ui, 'element', side_effect=element), \
                     patch.object(ui, 'open_session') as open_session, patch.object(ui, 'send') as send, \
                     patch.object(runtime.time, 'monotonic', side_effect=lambda: clock[0]), \
                     patch.object(runtime.time, 'sleep', side_effect=advance):
                    with self.assertRaisesRegex(runtime.CheckFailed, '等待超时：会话可写或可新建'):
                        ui.ready(bot)

                self.assertGreaterEqual(clock[0], 18)
                self.assertGreater(len(sleeps), 1)
                press.assert_called_once_with('section-conversation')
                open_session.assert_not_called()
                send.assert_not_called()


class BoxWriteTests(unittest.TestCase):
    """runtime.UI.set: the text only counts once the box still shows it after the edit ends."""

    def test_set_writes_again_until_the_box_reads_back_after_leaving_it(self):
        replies = [{'ok': True, 'state': 'set', 'read_back': False},
                   {'ok': True, 'state': 'set', 'read_back': True}]
        seen = []

        def call(command, **kwargs):
            seen.append((command, kwargs))
            if command == 'set':
                self.assertEqual(kwargs, {'id': 'bot-studio', 'value': 'ui'})
                return replies.pop(0)
            self.assertEqual((command, kwargs), ('match', {'texts': ['ui'], 'exact': False, 'id': 'bot-studio'}))
            return {'ok': True, 'matches': [True]}

        ui = runtime.UI(Mock(call=Mock(side_effect=call)), None, {})
        ui.set('bot-studio', 'ui')
        self.assertEqual(replies, [])
        self.assertEqual([command for command, _ in seen], ['set', 'set', 'match'])

    def test_set_does_not_count_a_reply_without_a_read_back(self):
        for reply in ({'ok': True, 'state': 'set'},
                      {'ok': True, 'state': 'set', 'read_back': False},
                      {'ok': False, 'error': 'ELEMENT_UNAVAILABLE'}):
            with self.subTest(reply=reply):
                ax = Mock()
                ax.call.return_value = reply
                ui = runtime.UI(ax, None, {})
                with patch.object(runtime, 'wait_for', probe_now):
                    with self.assertRaises(runtime.CheckFailed) as caught:
                        ui.set('bot-studio', 'ui')
                # The label names the box, never the text typed into it.
                self.assertEqual(str(caught.exception), 'bot-studio 可写、离开输入框后回读为本轮输入')


class DecisionAnswerTests(unittest.TestCase):
    """runtime.UI.answer: the settled tab is only read once this decision's submit button is gone."""

    DECISION = {'id': 'd-' + 'a' * 32, 'context': 'UI签名问题：先做 A 还是 B', 'options': ['A', 'B']}

    def answered(self):
        return {**self.DECISION, 'state': 'answered', 'answer': 'B',
                'answered_via': 'mac_signed', 'answered_by': 'human'}

    def fake_ui(self, submit_visits):
        events, left = [], {'submit': submit_visits}

        def element(identifier=None, *, title=None, action=None):
            events.append(('element', identifier))
            if identifier.endswith('-submit'):
                left['submit'] -= 1
                node = {'id': identifier} if left['submit'] > 0 else None
                events.append(('submit_visible', node is not None))
                return node
            return {'id': identifier}

        ui = runtime.UI(Mock(), Mock(), {})
        ui.decision = Mock(return_value=self.answered())
        ui.press = Mock(side_effect=lambda identifier=None, title=None: events.append(('press', identifier)))
        ui.press_once = Mock(return_value={'ok': True})
        ui.element = Mock(side_effect=element)
        ui.wait_text = Mock(side_effect=lambda text, timeout=30, label='界面文本出现': events.append(('text', text)))
        return ui, events

    def test_answer_reads_the_settled_tab_only_after_the_submit_button_leaves(self):
        ui, events = self.fake_ui(submit_visits=3)
        ui.answer(self.DECISION, 1)
        settled = events.index(('press', 'decisions-tab-settled'))
        gone = events.index(('submit_visible', False))
        self.assertLess(gone, settled)
        self.assertIn(('text', '你答：B'), events[settled:])
        self.assertIn(('text', '在 Mac 上确认'), events[settled:])
        self.assertLess(events.index(('text', '你答：B')), events.index(('text', '在 Mac 上确认')))

    def test_answer_stops_before_the_settled_tab_when_the_submit_button_stays(self):
        ui, events = self.fake_ui(submit_visits=10**6)
        with patch.object(runtime, 'wait_for', probe_now):
            with self.assertRaisesRegex(runtime.CheckFailed, '提交键仍留在窗口'):
                ui.answer(self.DECISION, 1)
        self.assertNotIn(('press', 'decisions-tab-settled'), events)


class StaffFormFieldTests(unittest.TestCase):
    """m2-19 fills the boxes in form order and names the one that lost its text."""

    def test_field_names_carry_the_box_and_never_the_text(self):
        self.assertEqual(milestones.staff_field_name('bot-name'), '名称')
        self.assertEqual(milestones.staff_field_name('bot-studio'), '工作目录')
        self.assertEqual(milestones.staff_field_name('bot-brief'), '说明')
        self.assertEqual(milestones.staff_field_name('bot-executor-0-cli'), '执行者 1 的命令行')
        self.assertEqual(milestones.staff_field_name('bot-executor-1-model'), '执行者 2 的模型')
        self.assertEqual(milestones.staff_field_name('bot-unknown'), '未知字段')

    def test_m2_staff_names_the_box_that_lost_its_text_and_does_not_save(self):
        ui = Mock(notes=[])
        ui.service.get.return_value = {'items': []}
        ui.element.return_value = None
        ui.value_is.side_effect = lambda identifier, *values: identifier != 'bot-studio'
        with patch.object(milestones, 'wait_for', probe_now):
            with self.assertRaises(runtime.CheckFailed) as caught:
                milestones.m2_staff(ui)
        self.assertEqual(str(caught.exception), '保存前员工表单字段与本轮输入不一致：工作目录')
        self.assertNotIn('ui/brief.md', str(caught.exception))
        self.assertEqual([item.args[0] for item in ui.set.mock_calls],
                         ['bot-name', 'bot-studio', 'bot-brief', 'bot-executor-0-cli', 'bot-executor-0-model'])
        self.assertNotIn(call('bot-save'), ui.press.mock_calls)


class PreflightTests(unittest.TestCase):
    def test_locked_or_unknown_milestone_exits_before_helper_and_cooldown(self):
        for status, message in ((True, run.LOCKED_MESSAGE), (None, run.UNKNOWN_LOCK_MESSAGE)):
            for argument in ('--milestone', '--recover-after-crash'):
                with self.subTest(status=status, argument=argument):
                    output = io.StringIO()
                    with patch.object(run, 'screen_lock_status', return_value=status), \
                         patch.object(run, 'prepare_helper') as helper, patch.object(run, 'AX') as ax, \
                         patch.object(run, 'Gate') as gate, patch.object(run.subprocess, 'Popen') as popen, \
                         patch.object(sys, 'argv', ['run.py', argument]), contextlib.redirect_stdout(output):
                        self.assertNotEqual(run.main(), 0)
                    self.assertIn(message, output.getvalue())
                    helper.assert_not_called()
                    ax.assert_not_called()
                    gate.assert_not_called()
                    popen.assert_not_called()

    def test_ioreg_output_reaches_the_preflight_gate(self):
        locked = plistlib.dumps({'IOConsoleUsers': [{'kCGSSessionOnConsoleKey': True,
                                                     'CGSSessionScreenIsLocked': True}]})
        cases = ((subprocess.CompletedProcess(['ioreg'], 0, stdout=locked), run.LOCKED_MESSAGE),
                 (subprocess.CalledProcessError(1, 'ioreg'), run.UNKNOWN_LOCK_MESSAGE))
        for result, message in cases:
            with self.subTest(message=message):
                output = io.StringIO()
                fake_ioreg = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
                with patch.object(harness.subprocess, 'run', **fake_ioreg), \
                     patch.object(run, 'prepare_helper') as helper, patch.object(run, 'Gate') as gate, \
                     patch.object(run, 'AX') as ax, patch.object(sys, 'argv', ['run.py', '--milestone']), \
                     contextlib.redirect_stdout(output):
                    self.assertNotEqual(run.main(), 0)
                self.assertIn(message, output.getvalue())
                helper.assert_not_called()
                gate.assert_not_called()
                ax.assert_not_called()

    def test_check_reports_each_screen_state_and_checks_permission(self):
        for status, fragment in ((True, '锁'), (False, '未锁'), (None, '无法判断')):
            with self.subTest(status=status):
                output = io.StringIO()
                ax = Mock()
                ax.call.return_value = {'ok': True, 'trusted': True}
                with patch.object(run, 'screen_lock_status', return_value=status), \
                     patch.object(run, 'prepare_helper'), patch.object(run, 'AX', return_value=ax), \
                     patch.object(run, 'Gate') as gate, patch.object(run.subprocess, 'Popen') as popen, \
                     patch.object(sys, 'argv', ['run.py', '--check']), contextlib.redirect_stdout(output):
                    self.assertEqual(run.main(), 0 if status is False else 1)
                self.assertIn('屏幕', output.getvalue())
                self.assertIn(fragment, output.getvalue())
                ax.call.assert_called_once_with('trusted')
                ax.close.assert_called_once_with()
                gate.assert_not_called()
                popen.assert_not_called()

    def test_lock_before_launch_closes_service_without_cooldown_or_app(self):
        for status, message in ((True, run.LOCKED_MESSAGE), (None, run.UNKNOWN_LOCK_MESSAGE)):
            with self.subTest(status=status), tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
                ax, service = Mock(), Mock()
                ax.call.side_effect = [{'trusted': True}, {'ok': True, 'running': False},
                                       {'ok': True, 'running': False}]
                output = io.StringIO()
                with patch.object(run, 'screen_lock_status', side_effect=[False, status]) as lock_status, \
                     patch.object(run, 'prepare_helper'), patch.object(run, 'AX', return_value=ax), \
                     patch.object(run, 'Gate') as gate_class, patch.object(run, 'Service', return_value=service), \
                     patch.object(run, 'RESULTS', Path(tmp)), patch.object(run.subprocess, 'run'), \
                     patch.object(run.subprocess, 'Popen') as popen, \
                     patch.dict(os.environ, {'ANPAI_LIANG_PATH': '/fixture'}, clear=True), \
                     patch.object(sys, 'argv', ['run.py', '--milestone']), contextlib.redirect_stdout(output):
                    with self.assertRaisesRegex(RuntimeError, re.escape(message)):
                        run.main()
                self.assertEqual(lock_status.call_count, 2)
                gate = gate_class.return_value.__enter__.return_value
                gate.record.assert_not_called()
                popen.assert_not_called()
                service.start.assert_called_once_with()
                service.close.assert_called_once_with()
                ax.close.assert_called_once_with()
                self.assertEqual(list(Path(tmp).rglob('last-run.json')), [])

    def test_binding_mismatch_only_terminates_the_spawn_handle(self):
        rejected = {'ok': False, 'stage': 'BUNDLE_URL_MISMATCH', 'title': 'SECRET',
                    'facts': {'path_matches': False, 'url_present': 'SECRET', 'path': 'SECRET'}}
        for bind in ({'ok': True, 'bound_pid': 82}, rejected):
            with self.subTest(bind=bind), tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
                results = Path(tmp)
                ax, service, process = Mock(), Mock(), Mock(pid=81, returncode=0)
                ax.call.side_effect = [{'trusted': True}, {'ok': True, 'running': False},
                                       {'ok': True, 'running': False},
                                       {'ok': False, 'stage': 'NOT_ENUMERATED'}, bind]
                process.poll.side_effect = [None, None, 0]

                def probe(action, label, _timeout):
                    if not (action() or action()):
                        raise runtime.CheckFailed(label)

                def spawn(_argv, *, stdout, **_):
                    stdout.write(b'Anpai service ready: existing\nAnpai service error: SECRET\n'
                                 b'Swift/Array.swift:3: Fatal error: SECRET\n'
                                 b'dyld[81]: Library not loaded: SECRET\nSECRET unknown\n')
                    return process

                with patch.object(run, 'screen_lock_status', return_value=False), \
                     patch.object(run, 'prepare_helper'), patch.object(run, 'AX', return_value=ax), \
                     patch.object(run, 'Gate'), patch.object(run, 'Service', return_value=service), \
                     patch.object(run, 'RESULTS', results), patch.object(runtime, 'RESULTS', results), \
                     patch.object(run, 'wait_for', probe), patch.object(run.subprocess, 'run'), \
                     patch.object(run.subprocess, 'Popen', side_effect=spawn), \
                     patch.dict(os.environ, {'ANPAI_LIANG_PATH': '/fixture'}, clear=True), \
                     patch.object(sys, 'argv', ['run.py', '--milestone']), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(runtime.CheckFailed):
                        run.main()
                self.assertEqual([item.args[0] for item in ax.call.call_args_list],
                                 ['trusted', 'running', 'running', 'bind', 'bind'])
                process.terminate.assert_called_once_with()
                process.wait.assert_called_once_with(timeout=20)
                [tree] = results.glob('*-setup-ax.json')
                self.assertEqual(json.loads(tree.read_text())['error'], 'NO_APP')
                report = (results / 'LAST-RUN.md').read_text()
                setup = next(line for line in report.splitlines() if line.startswith('| setup |'))
                self.assertNotIn('SECRET', report)
                details = json.loads(setup.split('；启动诊断 ', 1)[1].split(' | ', 1)[0])
                self.assertEqual(details, {
                    'bind': {'stage': 'BOUND_PID_MISMATCH' if bind['ok'] else bind['stage'],
                             'facts': {} if bind['ok'] else {'path_matches': False}},
                    'poll': None, 'exit_code': 0,
                    'app_log': {'labels': ['CRASH', 'SERVICE_ERROR', 'SERVICE_READY', 'SIGNING_OR_LAUNCH_FAILURE'],
                                'unknown_lines': 1},
                })

    def test_bind_evidence_keeps_kernel_start_time_stages(self):
        for stage in ('PROCESS_START_TIME_UNAVAILABLE', 'PROCESS_START_TIME_MISMATCH'):
            with self.subTest(stage=stage):
                self.assertEqual(evidence.safe_bind({'stage': stage, 'facts': {'multiple_enumerated': False}}),
                                 {'stage': stage, 'facts': {'multiple_enumerated': False}})

    def test_bind_evidence_drops_unknown_stages(self):
        self.assertEqual(evidence.safe_bind({'stage': 'SECRET'}), {'stage': 'UNKNOWN_BIND_STAGE', 'facts': {}})
        self.assertEqual(evidence.safe_bind(None), {'stage': 'NO_BIND_REPLY', 'facts': {}})

    def test_no_permission_exits_before_service_or_app(self):
        class DeniedAX:
            def call(self, command, **_):
                self_command = command
                if self_command != 'trusted':
                    raise AssertionError('unexpected AX call')
                return {'ok': True, 'trusted': False}
            def close(self):
                pass
        out = io.StringIO()
        with patch.object(run, 'screen_lock_status', return_value=False), \
             patch.object(run, 'prepare_helper'), patch.object(run, 'AX', DeniedAX), \
             patch.object(run, 'Gate', side_effect=AssertionError('gate used')), \
             patch.object(run.Service, 'start', side_effect=AssertionError('service started')), \
             patch.object(sys, 'argv', ['run.py']), contextlib.redirect_stdout(out):
            self.assertEqual(run.main(), 2)
        self.assertIn(str(harness.HELPER), out.getvalue())
        self.assertIn('未启动 App', out.getvalue())

    def test_ci_cannot_start_even_with_permission(self):
        class AllowedAX:
            def call(self, command, **_): return {'ok': True, 'trusted': True}
            def close(self): pass
        with patch.object(run, 'screen_lock_status', return_value=False), \
             patch.object(run, 'prepare_helper'), patch.object(run, 'AX', AllowedAX), \
             patch.object(run, 'Gate', side_effect=AssertionError('gate used')), \
             patch.dict(os.environ, {'CI': 'true'}), patch.object(sys, 'argv', ['run.py', '--milestone']):
            with self.assertRaisesRegex(RuntimeError, 'CI 中禁止'):
                run.main()

    def test_environment_strips_ambient_configuration(self):
        with patch.dict(os.environ, {'ANPAI_DATA_DIR': '/sensitive', 'ANPAI_SIGNER_TEAM_ID': 'bad',
                                     'PYTHONPATH': '/bad', 'SAFE_KEY': 'ok'}, clear=True):
            env = harness.clean_env()
        self.assertEqual(env, {'SAFE_KEY': 'ok'})

    def test_fixture_is_accepted_by_e1(self):
        with tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
            config = Path(tmp) / 'config.json'
            config.write_text(json.dumps(fixture.configuration(), ensure_ascii=False))
            parsed = core.testing.load(config)
        self.assertEqual(len(parsed['scripts']), 7)
        self.assertEqual(parsed['fake_supervisor_capabilities'], frozenset(fixture.SUPERVISOR_CAPABILITIES))
        self.assertEqual(fixture.supervisor()['executors'][0]['cli'], 'fake')

    def test_fake_supervisor_profile_rejects_invalid_capabilities(self):
        with tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
            path = Path(tmp) / 'config.json'
            for invalid in ([], ['shell'], ['task', 'task'], ['task', 1], None):
                with self.subTest(invalid=invalid):
                    config = fixture.configuration()
                    config['fake']['supervisor_capabilities'] = invalid
                    path.write_text(json.dumps(config))
                    with self.assertRaises(ValueError):
                        core.testing.load(path)

    def test_handoff_fixture_requires_a_real_verified_reference(self):
        with tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
            service = object.__new__(harness.Service)
            service.root = Path(tmp)
            run = {'id': 'run', 'session_id': 'session', 'status': 'done'}
            service.get = Mock(return_value={'items': []})
            with self.assertRaisesRegex(RuntimeError, '执行尚未完成'):
                service.stage_handoff({**run, 'status': 'running'})
            service.get.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, '唯一的真实交回'):
                service.stage_handoff(run)
            ref = {'path': 'content/00/' + '0' * 64 + '.txt', 'sha256': '0' * 64}
            service.get = Mock(side_effect=[{'items': [{'turn_id': 'run', 'message': {
                'kind': 'handoff', 'body_ref': ref}}]}, {'body_ref': ref, 'text': 'different content'}])
            with self.assertRaisesRegex(RuntimeError, '无法核验'):
                service.stage_handoff(run)
            self.assertFalse((service.root / 'handoff.json').exists())

    def test_first_supervisor_message_selects_the_dispatch_fixture(self):
        config = fixture.configuration('/private/tmp/ui-fixture')
        dispatch = next(item for item in config['fake']['scripts']
                        if any(step.get('run', [None])[-1] == 'dispatch' for step in item['steps']))
        pattern = dispatch['match']
        self.assertIsNotNone(re.search(pattern, 'UI派活'))
        self.assertIsNotNone(re.search(pattern, '合成岗位说明\n\nUI派活'))
        self.assertIsNone(re.search(pattern, '合成岗位说明\n\n其他UI派活'))


class StartupWorkspaceWizardTests(unittest.TestCase):
    @staticmethod
    def _loading_nodes():
        return [
            {'role': 'AXApplication', 'parent': None},
            {'role': 'AXWindow', 'subrole': 'AXStandardWindow', 'parent': 0},
        ]

    @staticmethod
    def _shell_nodes():
        return [
            {'role': 'AXApplication', 'parent': None},
            {'role': 'AXWindow', 'subrole': 'AXStandardWindow', 'parent': 0},
            {'id': 'section-conversation', 'role': 'AXButton', 'parent': 1, 'enabled': True},
        ]

    @classmethod
    def _wizard_nodes(cls):
        return [
            *cls._shell_nodes(),
            {'role': 'AXSheet', 'parent': 1},
            {'role': 'AXGroup', 'parent': 3},
            {'id': 'workspace-cancel', 'role': 'AXButton', 'parent': 4, 'enabled': True},
            {'id': 'workspace-confirm', 'role': 'AXButton', 'parent': 4, 'enabled': True},
        ]

    def _run_main_with_fake_ax(self, snapshots, *, press_reply=None, closes_on_press=True):
        press_reply = {'ok': True} if press_reply is None else press_reply
        with tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
            results = Path(tmp)
            service_root = results / 'svc'
            service_root.mkdir()
            (service_root / 'service.log').write_text('')
            service = Mock(root=service_root)
            service.seed.return_value = {'id': 'lead-bot'}
            process = Mock(pid=81, returncode=0)
            process.poll.side_effect = [None, 0, 0]
            state = {'index': 0, 'closed': False, 'presses': [], 'scenarios_tree': None}

            def current_nodes():
                if state['closed']:
                    return self._shell_nodes()
                idx = min(state['index'], len(snapshots) - 1)
                state['index'] += 1
                return snapshots[idx]

            def ax_call(command, **args):
                if command == 'trusted':
                    return {'ok': True, 'trusted': True}
                if command == 'running':
                    return {'ok': True, 'running': False}
                if command == 'bind':
                    return {'ok': True, 'bound_pid': 81}
                if command in ('snapshot', 'tree'):
                    return {'ok': True, 'nodes': current_nodes()}
                if command == 'focus':
                    return {'ok': False}
                if command == 'press':
                    state['presses'].append(args.get('id'))
                    if closes_on_press and args.get('id') == 'workspace-cancel':
                        state['closed'] = True
                    return press_reply
                if command == 'quit':
                    return {'ok': True}
                raise AssertionError(f'Unexpected AX command: {command} {args}')

            ax = Mock()
            ax.call.side_effect = ax_call

            def fake_scenarios(ui, _bot):
                state['scenarios_tree'] = ui.nodes()
                suite = runtime.Suite(ui, service)
                suite.rows.append(('m1-2', '默认主管', '通过', '假步骤通过', '无', '无'))
                return suite

            original_dismiss = run.dismiss_workspace_wizard

            def fast_dismiss(ui):
                return original_dismiss(ui, shell_timeout=1, settle=0.05, close_timeout=0.5, poll=0.01)

            with patch.object(run, 'screen_lock_status', return_value=False), \
                 patch.object(run, 'prepare_helper'), patch.object(run, 'AX', return_value=ax), \
                 patch.object(run, 'Gate'), patch.object(run, 'Service', return_value=service), \
                 patch.object(run, 'RESULTS', results), patch.object(runtime, 'RESULTS', results), \
                 patch.object(run, 'scenarios', side_effect=fake_scenarios) as scenarios_mock, \
                 patch.object(run, 'dismiss_workspace_wizard', side_effect=fast_dismiss), \
                 patch.object(run.subprocess, 'run'), patch.object(run.subprocess, 'Popen', return_value=process), \
                 patch.dict(os.environ, {'ANPAI_LIANG_PATH': '/fixture'}, clear=True), \
                 patch.object(sys, 'argv', ['run.py', '--milestone']), \
                 contextlib.redirect_stdout(io.StringIO()):
                try:
                    code = run.main()
                    exc = None
                except runtime.CheckFailed as failure:
                    code, exc = None, failure
            report = (results / 'LAST-RUN.md').read_text(encoding='utf-8') if (results / 'LAST-RUN.md').exists() else ''
            return code, exc, state, scenarios_mock, report, list(results.glob('*-setup-ax.json'))

    def test_startup_wizard_is_dismissed_once_before_first_step_and_recorded(self):
        # Covers immediate wizard, loading->shell->wizard transition, and AX error on close.
        cases = (
            ('immediate', [self._wizard_nodes()], {'ok': True}),
            ('after_loading_and_shell',
             [self._loading_nodes(), self._shell_nodes(), self._wizard_nodes()], {'ok': True}),
            ('ax_error_still_closes', [self._wizard_nodes()], {'ok': False, 'error': 'AX_-25204'}),
        )
        for label, snapshots, reply in cases:
            with self.subTest(case=label):
                code, exc, state, scenarios_mock, report, _ = self._run_main_with_fake_ax(
                    snapshots, press_reply=reply, closes_on_press=True)
                self.assertIsNone(exc)
                self.assertEqual(code, 0)
                self.assertEqual(state['presses'], ['workspace-cancel'])
                scenarios_mock.assert_called_once()
                self.assertIsNone(run.workspace_wizard_sheet(state['scenarios_tree']))
                self.assertFalse(any(row.get('role') == 'AXSheet' for row in state['scenarios_tree']))
                self.assertIn('| startup-wizard | 首次工作空间向导 | 已关闭 |', report)
                self.assertIn('暂不设置', report)
                self.assertIn('| m1-2 | 默认主管 | 通过 |', report)
                self.assertLess(report.index('| startup-wizard |'), report.index('| m1-2 |'))

    def test_startup_skips_when_workspace_wizard_is_absent(self):
        code, exc, state, scenarios_mock, report, _ = self._run_main_with_fake_ax(
            [self._loading_nodes(), self._shell_nodes()])
        self.assertIsNone(exc)
        self.assertEqual(code, 0)
        self.assertEqual(state['presses'], [])
        scenarios_mock.assert_called_once()
        self.assertNotIn('startup-wizard', report)
        self.assertIn('| m1-2 | 默认主管 | 通过 |', report)

    def test_startup_ignores_unknown_modal_without_pressing(self):
        unknown_sheet = [
            *self._shell_nodes(),
            {'role': 'AXSheet', 'parent': 1},
            {'id': '[已隐去]', 'role': 'AXButton', 'parent': 3, 'enabled': True},
        ]
        ui = Mock()
        ui.nodes.return_value = unknown_sheet
        self.assertFalse(run.dismiss_workspace_wizard(ui, shell_timeout=0.2, settle=0.02, close_timeout=0.2, poll=0.01))
        ui.press_once.assert_not_called()

    def test_startup_wizard_that_fails_to_close_stops_before_scenarios(self):
        with patch.object(run, 'wait_for', probe_now):
            code, exc, state, scenarios_mock, report, setup_trees = self._run_main_with_fake_ax(
                [self._wizard_nodes()], closes_on_press=False)
        self.assertIsNone(code)
        self.assertIsInstance(exc, runtime.CheckFailed)
        self.assertIn('向导弹层消失', str(exc))
        self.assertEqual(state['presses'], ['workspace-cancel'])
        scenarios_mock.assert_not_called()
        self.assertEqual(len(setup_trees), 1)
        self.assertIn('| setup |', report)
        self.assertNotIn('startup-wizard', report)


class ResultTests(unittest.TestCase):
    def test_step_table_covers_runner_in_order_and_only_depends_on_earlier_steps(self):
        tree = ast.parse(Path(run.__file__).read_text())
        scenarios = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'scenarios')
        steps = [node.args[0].value for node in sorted(ast.walk(scenarios), key=lambda node: getattr(node, 'lineno', 0))
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'run']
        self.assertEqual(steps, list(runtime.STEPS))
        seen = set()
        for name, (_, dependencies) in runtime.STEPS.items():
            self.assertEqual(len(dependencies), len(set(dependencies)))
            self.assertTrue(set(dependencies) <= seen)
            seen.add(name)

    def test_selectors_match_product_identifiers(self):
        swift = '\n'.join(path.read_text() for path in (harness.ROOT / 'mac/Sources').rglob('*.swift'))
        product = set(re.findall(r'\.accessibilityIdentifier\("([^"]+)"\)', swift))
        product = {re.sub(r'\\\([^)]*\)', '*', selector) for selector in product}
        prefixes = ('bot-', 'conversation-', 'decision-', 'lead-', 'section-', 'work-', 'workspace-')
        selectors = {'decisions'}
        helper = (harness.HERE / 'AXDriver.swift').read_text()
        selectors.update(re.findall(r'"((?:bot|work|workspace|conversation|decision)-[a-z][a-z-]+)"', helper))
        for filename in ('runtime.py', 'milestones.py', 'run.py'):
            tree = ast.parse((harness.HERE / filename).read_text())
            parts = {piece for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for piece in node.values}
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr):
                    selector = ''.join(piece.value if isinstance(piece, ast.Constant) else '*' for piece in node.values)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in parts:
                    selector = node.value
                else:
                    continue
                if selector.startswith(prefixes) and re.fullmatch(r'[a-z0-9*-]+', selector):
                    selectors.add(selector + '*' if selector.endswith('-') else selector)
        selectors.remove('conversation-stop')  # AXDriver uses the literal as a prefix.
        selectors.add('conversation-stop-*-*')
        selectors.discard('section-staff')
        for selector in sorted(selectors):
            actual = re.sub(r'(?<=-)\d+(?=-|$)', '*', selector)
            if actual == 'bot-executor-*-*':
                for field in ('cli', 'effort', 'model'):
                    self.assertIn('bot-executor-*-' + field, product)
            else:
                self.assertIn(actual, product, selector)

    def test_left_column_hides_staff_and_uses_the_approved_words(self):
        root = harness.ROOT
        rail = (root / 'mac/Sources/AnpaiShell/RailView.swift').read_text()
        self.assertNotIn('section-staff', rail)
        self.assertNotIn('我的头像', rail)
        views = (root / 'mac/Sources/AnpaiShell/ConversationViews.swift').read_text()
        listing = views[views.index('struct ConversationList'):views.index('struct ConversationView')]
        self.assertLess(listing.index('要你定'), listing.index('ForEach'))
        self.assertIn('连不上本机服务', listing)
        self.assertIn('help: "招人"', listing)
        self.assertIn('field.placeholderString = "搜索员工"', listing)
        self.assertNotIn('搜索 bot', listing)
        self.assertNotIn('添加 bot', listing)
        event = listing[listing.index('title: "事件"'):]
        self.assertNotIn('colors.accent', event)
        self.assertIn('ChatPalette.ink(lit ? .primary : .secondary, dark: dark)', event)
        main = (root / 'mac/Sources/AnpaiShell/MainColumn.swift').read_text()
        self.assertIn('help: "关联项目"', main)
        self.assertNotIn('项目与节点', main)
        self.assertIn('连不上项目数据', main)
        self.assertNotIn('读取服务不可用', main)
        self.assertIn('state.route.section == .staff', main)
        self.assertIn('state.route.section == .staff',
                      (root / 'mac/Sources/AnpaiShell/ListColumn.swift').read_text())
        miles = (harness.HERE / 'milestones.py').read_text()
        self.assertIn('员工入口未显示', miles)
        self.assertNotIn("press('section-staff')", miles)
        self.assertIn("wait_text('修改' + original['name']", miles)

    def test_no_window_tree_stops_without_recovery_or_later_steps(self):
        replies = ({'ok': True, 'nodes': [{'role': 'AXApplication', 'parent': None}]},
                   {'ok': False, 'error': 'WINDOW_NOT_FOUND'})
        for reply in replies:
            with self.subTest(reply=reply), tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
                root = Path(tmp)
                (root / 'service.log').write_text('')
                service = Mock(root=root)
                ui = Mock(run_id='safe', notes=[])
                def ax_call(command, **_):
                    if command == 'tree':
                        return reply
                    raise RuntimeError('focus unavailable')
                ui.ax.call.side_effect = ax_call
                later = Mock(return_value='通过')
                with patch.object(runtime, 'RESULTS', root):
                    suite = runtime.Suite(ui, service)
                    def fail():
                        raise runtime.CheckFailed('等待超时：section-conversation')
                    suite.run('m1-4', fail)
                    suite.run('m1-5', later)
                self.assertEqual(suite.rows[0][2:4], ('失败', '窗口不可见（可能锁屏或熄屏）'))
                self.assertTrue(all(row[2] == '未执行' for row in suite.rows[1:]))
                later.assert_not_called()
                ui.recover.assert_not_called()
                self.assertEqual([c.args[0] for c in ui.ax.call.call_args_list].count('tree'), 1)
                tree = json.loads((root / 'safe-m1-4-ax.json').read_text())
                if reply.get('ok'):
                    self.assertEqual(tree['nodes'], [{'role': 'AXApplication'}])
                else:
                    self.assertEqual(tree['error'], 'WINDOW_NOT_FOUND')

    def test_other_trees_and_ax_errors_keep_original_failure_and_continue(self):
        replies = ({'ok': True, 'nodes': [{'role': 'AXApplication'}, {'role': 'AXWindow'}]},
                   {'ok': True, 'nodes': [{'role': 'AXApplication'}, {'role': 'AXButton'}]},
                   {'ok': True, 'nodes': []}, {'ok': False, 'error': 'ACCESSIBILITY_DENIED'},
                   {'ok': False, 'error': 'INVALID_APP'})
        for reply in replies:
            with self.subTest(reply=reply), tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
                root = Path(tmp)
                (root / 'service.log').write_text('')
                service = Mock(root=root)
                ui = Mock(run_id='safe', notes=[])
                ui.ax.call.side_effect = lambda command, **_: reply if command == 'tree' else {'ok': False}
                later = Mock(return_value='独立执行')
                with patch.object(runtime, 'RESULTS', root):
                    suite = runtime.Suite(ui, service)
                    def fail():
                        raise runtime.CheckFailed('等待超时：section-conversation')
                    suite.run('m1-4', fail)
                    suite.run('m1-5', later)
                self.assertEqual(suite.rows[0][2:4], ('失败', '等待超时：section-conversation'))
                self.assertEqual(suite.rows[1][2], '通过')
                ui.recover.assert_called_once_with()
                later.assert_called_once_with()

    def test_failure_saves_redacted_artifacts_before_recovery_and_runs_independent_steps(self):
        class App:
            run_id = 'safe'

            def __init__(self):
                self.ax = self
                self.recovered = False
                self.notes = []

            def call(self, command, **_):
                assert not self.recovered
                row = {'role': 'AXTextField', 'id': 'conversation-input', 'title': 'SECRET TITLE',
                       'description': 'SECRET DESCRIPTION', 'value': 'SECRET BODY', 'enabled': True,
                       'title_length': 12, 'description_length': 18, 'value_length': 11}
                return {'ok': True, 'nodes': [row], 'node': row}

            def recover(self):
                self.recovered = True

        with tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
            root = Path(tmp)
            (root / 'service.log').write_text('{"host": "127.0.0.1", "port": 12345}\nRuntimeError: SECRET LOG\n')
            app = App()
            service = type('Service', (), {'root': root})()
            with patch.object(runtime, 'RESULTS', root), patch.dict(runtime.STEPS, {
                    'next': ('依赖样例', ('m1-4',)),
            }):
                suite = runtime.Suite(app, service)
                def fail():
                    app.notes.append('AX 已接受点击')
                    runtime.require(False, '固定失败提示')

                suite.run('m1-4', fail)
                suite.run('next', lambda: self.fail('blocked step ran'))
                suite.run('m1-5', lambda: '独立执行' if app.recovered else self.fail('not recovered'))
                suite.report(True)
            report = (root / 'LAST-RUN.md').read_text()
            self.assertIn('| 编号 | 内容 | 结果 | 证据与限制 | 界面证据 | 失败现场 |', report)
            self.assertIn('AX 已接受点击', report)
            self.assertIn('safe-m1-4-ax.json，safe-m1-4-service.log', report)
            self.assertTrue(all(len(line.split('|')) == 8 for line in report.splitlines() if line.startswith('|')))
            self.assertEqual([row[2] for row in suite.rows], ['失败', '未执行', '通过'])
            tree = json.loads((root / 'safe-m1-4-ax.json').read_text())
            self.assertEqual(tree['nodes'][0]['value_length'], len('SECRET BODY'))
            self.assertEqual(tree['focus']['role'], 'AXTextField')
            log = (root / 'safe-m1-4-service.log').read_text()
            self.assertIn('loopback 端口 12345', log)
            self.assertNotIn('SECRET', report + log + json.dumps(tree))


class BundleSigningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='anpai-ui-signing-', dir='/private/tmp')
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.app = root / 'Anpai.app'
        contents = self.app / 'Contents'
        self.resources = contents / 'Resources'
        self.resources.mkdir(parents=True)
        (contents / 'MacOS').mkdir()
        shutil.copyfile(harness.ROOT / 'mac/Resources/Info.plist', contents / 'Info.plist')
        shutil.copyfile(harness.ROOT / 'mac/Resources/service-launch.py', self.resources / 'service-launch.py')
        shutil.copy('/usr/bin/true', contents / 'MacOS/Anpai')
        subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', str(self.app)],
                       check=True, capture_output=True)
        self.service = harness.Service(root, self.app)
        self.addCleanup(self.service.close)

    def test_signing_does_not_write_bytecode_to_bundle(self):
        # The documented checks command disables bytecode; a manual milestone need not.
        with patch.object(sys, 'dont_write_bytecode', False):
            args = self.service.signing()
        self.assertEqual(args[:3], ['--signer-bundle-id', 'app.anpai.mac', '--signer-test-anchor'])
        self.assertRegex(args[3], r'^adhoc:[0-9a-fA-F]{40}$')
        self.assertFalse((self.resources / '__pycache__').exists())
        subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(self.app)], check=True)

    def test_signing_failure_reports_invalid_resource(self):
        unsealed = self.resources / 'added-after-signing.txt'
        unsealed.touch()
        with self.assertRaises(RuntimeError) as failure:
            self.service.signing()
        self.assertIn(str(unsealed), str(failure.exception))


class M2StaffTests(unittest.TestCase):
    def test_m2_staff_reports_sheet_validation_after_accepted_save(self):
        # m2-19: accepted clicks leave an enabled save button and a 28-character
        # static text in the form. The live helper returns only exact-match bits.
        validation = '请填写名称、说明、工作目录和执行者；目录须在服务工作区内'
        rows = [
            {'role': 'AXApplication', 'parent': None},
            {'role': 'AXWindow', 'subrole': 'AXStandardWindow', 'parent': 0},
            {'role': 'AXSheet', 'parent': 1},
            {'role': 'AXGroup', 'parent': 2},
            {'id': 'bot-name', 'role': 'AXTextField', 'parent': 3, 'value_length': 6, 'enabled': True},
            {'id': 'bot-role-lead', 'role': 'AXPopUpButton', 'parent': 3, 'value_length': 2, 'enabled': True},
            {'id': 'bot-studio', 'role': 'AXTextField', 'parent': 3, 'value_length': 2, 'enabled': True},
            {'id': 'bot-brief', 'role': 'AXTextField', 'parent': 3, 'value_length': 11, 'enabled': True},
            {'role': 'AXStaticText', 'parent': 3, 'value_length': 28, 'enabled': True},
            {'id': 'bot-save', 'role': 'AXButton', 'parent': 3, 'description_length': 2, 'enabled': True},
        ]
        for error_parent in (3, 1):
            with self.subTest(error_parent=error_parent):
                ui = Mock(notes=[])
                ui.service.get.return_value = {'items': []}
                ui.press_once.return_value = {'ok': True}
                ui.element.return_value = None
                rows[8]['parent'] = error_parent
                ui.nodes.side_effect = lambda labels: [
                    {**row, 'matches': [label == validation and i == 8 for label in labels]}
                    for i, row in enumerate(rows)
                ]
                message = '表单校验拒绝保存' if error_parent == 3 else 'HTTP 读回新建 bot'
                with patch.object(milestones, 'wait_for', probe_now):
                    with self.assertRaisesRegex(runtime.CheckFailed, message):
                        milestones.m2_staff(ui)
                ui.press_once.assert_called_once_with('bot-save')
                self.assertEqual(ui.notes, ['新建主管第二次保存：AX 已接受点击'])

    def _created_bot_with_rows(self, rows, hint):
        ui = Mock(notes=[])
        ui.service.get.return_value = {'items': []}
        ui.nodes.side_effect = lambda labels: [
            {**row, 'matches': [label == hint and row.get('role') == 'AXStaticText' for label in labels]}
            for row in rows]
        return ui

    def _form(self, hint, after):
        """Sheet with the name, studio and brief boxes; the hint text sits right after box `after`."""
        rows = [
            {'role': 'AXApplication', 'parent': None},
            {'role': 'AXWindow', 'parent': 0},
            {'role': 'AXSheet', 'parent': 1},
            {'id': 'bot-name', 'role': 'AXTextField', 'parent': 2},
            {'id': 'bot-studio', 'role': 'AXTextField', 'parent': 2},
            {'id': 'bot-brief', 'role': 'AXTextField', 'parent': 2},
            {'id': 'bot-save', 'role': 'AXButton', 'parent': 2},
        ]
        position = [row.get('id') for row in rows].index(after) + 1
        rows.insert(position, {'role': 'AXStaticText', 'parent': 2})
        return self._created_bot_with_rows(rows, hint)

    def test_created_bot_reports_a_hint_written_under_its_own_box(self):
        for hint, box in (('起个名字', 'bot-name'), ('选一个工作目录', 'bot-studio'), ('写几句这位员工负责什么', 'bot-brief')):
            with self.subTest(hint=hint):
                with self.assertRaisesRegex(runtime.CheckFailed, '表单校验拒绝保存'):
                    milestones.created_bot(self._form(hint, box), '名字')

    def test_created_bot_ignores_a_hint_that_is_not_under_its_box(self):
        # The same words sitting under another box (or another sheet) are not this field's validation.
        self.assertIsNone(milestones.created_bot(self._form('起个名字', 'bot-brief'), '名字'))
        self.assertIsNone(milestones.created_bot(self._form('写几句这位员工负责什么', 'bot-name'), '名字'))

    @staticmethod
    def _effort_ui(shown_by_row):
        """Snapshot with one read-only step group per row; only the shown name matches (exact)."""
        ui = Mock(notes=[])
        ui.nodes.side_effect = lambda labels: [
            {'id': f'bot-executor-{i}-effort', 'role': 'AXGroup', 'matches': [label == shown for label in labels]}
            for i, shown in enumerate(shown_by_row)]
        return ui

    def test_effort_steps_are_read_from_the_rows_group_and_a_wrong_name_fails(self):
        executors = [{'effort': 'xhigh'}, {'effort': 'low'}]
        milestones.check_effort_steps(self._effort_ui(['更高', '低']), executors)
        for wrong in (['更高', '中'], ['高', '低'], ['xhigh', 'low'], ['更高']):
            with self.subTest(shown=wrong):
                with self.assertRaisesRegex(runtime.CheckFailed, '档位一致'):
                    milestones.check_effort_steps(self._effort_ui(wrong), executors)

    def test_row_hint_is_accepted_only_inside_its_own_row_group(self):
        def form(rows, hint):
            head = [{'role': 'AXApplication', 'parent': None}, {'role': 'AXWindow', 'parent': 0}, {'role': 'AXSheet', 'parent': 1}]
            return self._created_bot_with_rows(head + rows + [{'id': 'bot-save', 'role': 'AXButton', 'parent': 2}], hint)
        group = lambda parent: {'role': 'AXGroup', 'parent': parent}
        text = lambda parent: {'role': 'AXStaticText', 'parent': parent}
        box = lambda kind, n, parent: {'id': f'bot-executor-{n}-{kind}', 'role': 'AXTextField', 'parent': parent}
        # Row 0 is group 3 and holds its model box and the hint.
        inside = [group(2), box('cli', 0, 3), box('model', 0, 3), text(3)]
        with self.assertRaisesRegex(runtime.CheckFailed, '表单校验拒绝保存'):
            milestones.created_bot(form(inside, '填一个模型'), '名字')
        # Review scenario: row 0 has its model box; the hint is in another group that holds no box.
        elsewhere = [group(2), box('cli', 0, 3), box('model', 0, 3), group(2), text(6)]
        self.assertIsNone(milestones.created_bot(form(elsewhere, '填一个模型'), '名字'))
        # The hint is in row 1's group, which has no model box; row 0's box must not vouch for it.
        other_row = [group(2), box('cli', 0, 3), box('model', 0, 3), group(2), box('cli', 1, 6), text(6)]
        self.assertIsNone(milestones.created_bot(form(other_row, '填一个模型'), '名字'))
        # Hint sitting straight in the sheet next to the boxes.
        flat = [group(2), box('cli', 0, 3), box('model', 0, 3), text(2)]
        self.assertIsNone(milestones.created_bot(form(flat, '填一个模型'), '名字'))

    def test_m2_staff_reads_back_supervisor_type_before_and_after_restart(self):
        executor = {'cli': 'fake', 'model': 'fixture', 'effort': 'low'}
        fallback = {**executor, 'model': 'fixture-fallback'}
        supervisor, worker, reviewer = [
            {'id': role, 'type': role, 'name': 'UI新建' + label, 'version': 1,
             'studio': 'ui', 'brief': 'ui/brief.md', 'executors': executors}
            for role, label, executors in (('supervisor', '主管', [executor]),
                                           ('worker', '执行员', [executor, fallback]),
                                           ('reviewer', '验收员', [executor]))
        ]
        edited = {**worker, 'name': 'UI改名执行', 'version': 2,
                  'executors': [{**executor, 'effort': 'medium'}, fallback]}
        ui = Mock(notes=[])
        ui.service.workspace = Path('/fixture')
        ui.send.return_value.session_id = 'old'
        ui.bot_sessions.return_value = [{'id': 'old', 'bot_version': 1, 'cli': 'fake'}]
        ui.turn_state.return_value = 'succeeded'
        ui.element.side_effect = [None] + [False, True] * 3 + [False, True, True, None]
        responses = {'/v1/bots': {'items': [supervisor, worker, reviewer, edited]},
                     '/v1/bots/supervisor': supervisor, '/v1/bots/worker': edited, '/v1/bots/reviewer': reviewer}
        ui.service.get.side_effect = responses.__getitem__
        # Each row's step group shows its real name (edited: 中, 低); a wrong name fails the check.
        ui.nodes.side_effect = lambda labels: [
            {'id': f'bot-executor-{i}-effort', 'role': 'AXGroup', 'matches': [label == shown for label in labels]}
            for i, shown in enumerate(('中', '低'))]

        milestones.m2_staff(ui)

        ui.service.start.assert_called_once_with()
        ui.service.get.assert_any_call('/v1/bots/supervisor')
        self.assertEqual(ui.press.mock_calls[-2:], [call('bot-cancel'), call('bot-discard')])


class M2WorkNavigationTests(unittest.TestCase):
    def test_m2_work_returns_to_board_before_each_card_without_window(self):
        self._exercise_m2_work(first_version=1)

    def test_m2_work_checks_a_changed_version_without_window(self):
        self._exercise_m2_work(first_version=1)

    def test_m2_work_rejects_a_missing_changed_version(self):
        with patch.object(milestones, 'wait_for', probe_now):
            with self.assertRaisesRegex(runtime.CheckFailed, '版本变化后详情显示版本号'):
                self._exercise_m2_work(first_version=1, hide_version=True)

    def test_m2_work_rejects_a_visible_unchanged_version(self):
        history = [{'id': 'r1', 'bot_version': 1}, {'id': 'r2', 'bot_version': 1}]
        ui = Mock()
        ui.element.side_effect = lambda identifier: identifier == 'work-run-version-r2'
        with self.assertRaisesRegex(runtime.CheckFailed, '两次执行版本相同'):
            milestones.check_work_run_versions(ui, history)
        ui.element.side_effect = lambda identifier: False
        milestones.check_work_run_versions(ui, history)

    def _exercise_m2_work(self, first_version, hide_version=False):
        with tempfile.TemporaryDirectory(prefix='aui-m2-navigation-', dir='/private/tmp') as tmp:
            root = Path(tmp)
            workspace = root / 'workspace'
            (workspace / 'change').mkdir(parents=True)
            (workspace / 'change' / ARTIFACT).write_text(HANDOFFS[True])
            lead = {'id': 'lead'}
            crew = {role: {'id': role, 'name': role, 'version': 1}
                    for role in ('quota', 'change', 'read', 'reviewer')}
            refs = {change: {'sha256': ('a' if change else 'b') * 64, 'text': HANDOFFS[change]}
                    for change in (True, False)}
            tasks = {change: {'id': 'change' if change else 'read', 'title': TITLES[change],
                              'change': change, 'owner_bot': lead['id'], 'revision': 1,
                              'state': 'running', 'evidence': [refs[change]] if change else []}
                     for change in (True, False)}
            runs = {change: {'id': 'run-' + task['id'], 'session_id': 'session-' + task['id'],
                             'executor': crew[task['id']]['id'], 'status': 'done', 'model': 'fixture',
                             'effort': 'low', 'bot_version': 2 if change else 1}
                    for change, task in tasks.items()}
            history = {task['id']: [] for task in tasks.values()}
            by_id = {task['id']: task for task in tasks.values()}
            owner = {task['id']: [] for task in tasks.values()}

            def awaiting(task_id):
                return by_id[task_id]['state'] not in ('done', 'dropped') and not owner[task_id]

            class Service:
                def __init__(self):
                    self.root, self.workspace = root, workspace

                def seed_crew(self, bot):
                    return crew

                def request(self, method, path, body, extra_headers):
                    self_outer.assertEqual((method, path, extra_headers),
                                           ('PUT', '/v1/bots/change', {'If-Match': '\"1\"'}))
                    self_outer.assertEqual(body, {'name': 'change'})
                    return 200, {**body, 'id': 'change', 'version': 2}

                def stage_handoff(self, run):
                    self_outer.assertEqual(run['id'], runs[True]['id'])
                    return refs[True]

                def get(self, path):
                    if path == '/v1/tasks':
                        return {'items': list(tasks.values())}
                    for change, task in tasks.items():
                        if path == f"/v1/tasks/{task['id']}/runs":
                            active = {**runs[change], 'status': 'done' if (root / 'release').exists() else 'running'}
                            previous = [{'id': 'previous-change', 'executor': crew['quota']['id'],
                                         'status': 'failed', 'bot_version': first_version}] if change else []
                            return {'items': previous + [active]}
                        if path == f"/v1/tasks/{task['id']}/reviews":
                            return {'items': history[task['id']]}
                        if path == f"/v1/tasks/{task['id']}/owner-reviews":
                            return {'items': owner[task['id']], 'awaiting': awaiting(task['id']),
                                    'run_watermark': 1}
                    raise AssertionError(path)

            class UI:
                def __init__(self):
                    self.service = Service()
                    self.in_work = self.board = False
                    self.selected = self.modal = None
                    self.sheet = self.reason = None
                    self.cards = []
                    self.notes = []

                def ready(self, bot):
                    self.in_work = False

                def send(self, text):
                    if text == 'UI整理交回':
                        for task in tasks.values():
                            task['state'] = 'waiting'
                    elif text in ('UI验收返工', 'UI验收通过'):
                        verdict = 'rework' if text == 'UI验收返工' else 'pass'
                        for change in ((True,) if verdict == 'rework' else (True, False)):
                            task = tasks[change]
                            history[task['id']].append({
                                'id': task['id'] + '-' + verdict, 'verdict': verdict,
                                'reviewer_bot': crew['reviewer']['id'], 'revision': task['revision'],
                                'run_watermark': 1,
                                'notes_ref': {'sha256': 'c' * 64, 'text': NOTES[verdict]},
                            })
                    elif text == 'UI收尾':
                        for task in tasks.values():
                            task['state'] = 'done'
                    else:
                        self_outer.assertEqual(text, 'UI派活')

                def contains(self, text, *, exact=False):
                    if (text, exact) == ('v2', True):
                        return self.in_work and not self.board and first_version != 2 and not hide_version
                    self_outer.assertEqual((text, exact), ('看板', True))
                    return self.in_work and self.board

                def element(self, identifier):
                    if identifier.startswith('work-run-version-'):
                        self_outer.assertIn(identifier, ('work-run-version-previous-change',
                                                         'work-run-version-run-change', 'work-run-version-run-read'))
                        return (identifier == 'work-run-version-run-change' and
                                first_version != 2 and not hide_version)
                    if identifier.startswith('work-task-'):
                        return self.in_work
                    if identifier.startswith('work-card-'):
                        return self.in_work and self.board
                    if identifier.startswith(('work-accept-', 'work-rework-')):
                        task_id = identifier.split('-', 2)[2]
                        visible = (self.in_work and not self.board and self.selected == task_id
                                   and awaiting(task_id))
                        return {'id': identifier} if visible else None  # the real driver answers None
                    raise AssertionError(identifier)

                def set(self, identifier, text):
                    self_outer.assertEqual(identifier, 'work-rework-reason')
                    self_outer.assertEqual(self.sheet, 'rework')
                    self.reason = text

                def nodes(self, labels):
                    if not (self.in_work and self.board):
                        return []
                    rows = [{'x': index * 200, 'matches': [index == n for n in range(len(labels))]}
                            for index in range(len(labels))]
                    for task in tasks.values():
                        index = labels.index(milestones.BOARD_LABELS[task['state']])
                        rows.append({'id': 'work-card-' + task['id'], 'x': index * 200,
                                     'matches': [False] * len(labels)})
                    return rows

                def press(self, identifier):
                    if identifier == 'work-section':
                        self.in_work = True
                    elif identifier == 'work-view-toggle':
                        self_outer.assertTrue(self.in_work)
                        self.board = not self.board
                    elif identifier.startswith('work-card-'):
                        self_outer.assertTrue(self.in_work and self.board,
                                              f'卡片不可见：{identifier}；已打开的验收备注：{self.notes}')
                        self.selected = identifier.removeprefix('work-card-')
                        self.cards.append(self.selected)
                        self.board = False
                    elif identifier == 'work-content-verification':
                        self_outer.assertIsNotNone(self.modal)
                        self.verification_open = True
                    elif identifier == 'work-content-close':
                        self_outer.assertIsNotNone(self.modal)
                        self.modal = None  # Closing content leaves the task detail visible.
                        self.verification_open = False
                    elif identifier.startswith('work-review-'):
                        self_outer.assertFalse(self.board)
                        review = next(r for r in history[self.selected]
                                      if identifier == f"work-review-{r['id']}-notes")
                        self.notes.append((self.selected, review['verdict']))
                        self.modal = identifier
                    elif identifier.startswith(('work-handoff-', 'work-evidence-')):
                        self_outer.assertFalse(self.board)
                        self.modal = identifier
                    elif identifier.startswith(('work-accept-', 'work-rework-')):
                        task_id = identifier.split('-', 2)[2]
                        self_outer.assertFalse(self.board)
                        self_outer.assertEqual(self.selected, task_id)
                        self_outer.assertTrue(awaiting(task_id), '已结案的活不该再有验收入口')
                        self.sheet = 'rework' if identifier.startswith('work-rework-') else 'accept'
                        self.reason = ''
                    elif identifier == 'work-owner-review-cancel':
                        self_outer.assertIsNotNone(self.sheet)
                        self.sheet = None  # 取消不留痕迹
                    elif identifier == 'work-owner-review-confirm':
                        self_outer.assertIsNotNone(self.sheet)
                        if self.sheet == 'rework':
                            self_outer.assertTrue(self.reason and self.reason.strip(), '返工必须带理由')
                        owner[self.selected].append({
                            'id': f"owner-{len(owner[self.selected])}", 'task_id': self.selected,
                            'revision': by_id[self.selected]['revision'], 'verdict': self.sheet,
                            'reason': self.reason if self.sheet == 'rework' else '', 'reviewer': 'owner'})
                        self.sheet = None
                    else:
                        raise AssertionError(identifier)

                def messages(self, session_id):
                    change = next(change for change, run in runs.items() if run['session_id'] == session_id)
                    return [{'turn_id': runs[change]['id'],
                             'message': {'kind': 'handoff', 'body_ref': refs[change]}}]

                def content(self, ref):
                    self.expected_content_hash = ref['sha256'][:12]
                    return ref['text']

                def wait_text(self, text, **kwargs):
                    self_outer.assertTrue(self.in_work and not self.board)
                    if kwargs.get('label') == '弹层详细显示相同内容哈希':
                        self_outer.assertTrue(self.verification_open)
                        self_outer.assertEqual(text, self.expected_content_hash)
                    elif kwargs.get('label') in ('详情显示本人验收记录', '详情显示本人验收结论'):
                        records = owner[self.selected]
                        self_outer.assertTrue(records and records[-1]['reviewer'] == 'owner')
                        if text == '要返工':
                            self_outer.assertEqual(records[-1]['verdict'], 'rework')
                        elif text == '通过':
                            self_outer.assertEqual(records[-1]['verdict'], 'accept')

            self_outer = self
            ui = UI()
            milestones.m2_work(ui, lead)
            self.assertEqual(ui.cards, ['change', 'read', 'change', 'change', 'read',
                                        'change', 'change', 'read'])
            self.assertEqual(ui.notes, [('change', 'rework'), ('change', 'pass'), ('read', 'pass')])
            self.assertEqual([(r['task_id'], r['verdict'], r['reason'], r['reviewer'])
                              for task_id in ('change', 'read') for r in owner[task_id]],
                             [('change', 'rework', '交回缺一份核对记录', 'owner'),
                              ('read', 'accept', '', 'owner')])
            with self.assertRaises(AssertionError):
                ui.contains('未预期的查询')


class E1Tests(unittest.TestCase):
    def test_fake_supervisor_profile_can_narrow_the_capabilities(self):
        with tempfile.TemporaryDirectory(prefix='aui-profile-', dir='/private/tmp') as tmp:
            service = harness.Service(tmp, '/unused/Anpai.app')
            self.addCleanup(service.close)
            config = json.loads(service.config.read_text())
            config['fake']['supervisor_capabilities'] = ['conversation', 'task']
            service.config.write_text(json.dumps(config))
            with patch.object(service, 'signing', return_value=[]):
                service.start()
                self.assertEqual(service.get('/v1/connectors/fake/supervisor-capability'),
                                 {'effective': True, 'capabilities': ['conversation', 'task']})
                bot = service.seed()
                code, _ = service.request('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': 'ui'})
                self.assertEqual(code, 201)

    def test_real_isolated_service_uses_fake_and_survives_restart(self):
        with tempfile.TemporaryDirectory(prefix='aui-', dir='/private/tmp') as tmp:
            service = harness.Service(tmp, '/unused/Anpai.app')
            self.addCleanup(service.close)
            with patch.object(service, 'signing', return_value=[]):
                service.start()
                self.assertTrue(service.test_status()['test_mode'])
                app_env = service.app_env()
                self.assertEqual(app_env['ANPAI_TEST_MODE'], '1')
                self.assertEqual(app_env['ANPAI_DATA_DIR'], str(service.data))
                self.assertEqual(app_env['ANPAI_PACKAGE_TEST_MODE'], '1')
                bot = service.seed()
                self.assertEqual(bot['executors'][0]['cli'], 'fake')
                status, session = service.request('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': 'ui'})
                self.assertEqual(status, 201)
                sid = session['id']
                status, lease = service.request('POST', f'/v1/sessions/{sid}/lease/acquire', {'holder': 'window'})
                self.assertEqual(status, 201)
                status, content = service.request('POST', '/v1/content', {'text': 'UI首轮', 'media_type': 'text/plain'})
                self.assertEqual(status, 201)
                body = {'mid': 'ui-check-message', 'thread': sid, 'to': bot['id'], 'kind': 'question', 'body_ref': content}
                headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
                status, receipt = service.request('POST', f'/v1/sessions/{sid}/messages', body, headers)
                self.assertEqual(status, 201)
                turn = receipt['turn']['id']
                result = run.wait_for(lambda: (s if (s := service.get(f'/v1/sessions/{sid}/turns/{turn}'))['state']
                                               not in ('running', 'cancel_pending') else None), 'fake 完成', 20)
                self.assertEqual(result['state'], 'succeeded')
                audit = (service.data / 'run/test/audit.jsonl').read_text()
                self.assertIn('"event": "start"', audit)
                cursor = service.get('/v1/snapshot')
                status, content = service.request('POST', '/v1/content', {'text': 'UI外来', 'media_type': 'text/plain'})
                self.assertEqual(status, 201)
                body.update(mid='ui-check-tool', body_ref=content)
                status, receipt = service.request('POST', f'/v1/sessions/{sid}/messages', body, headers)
                self.assertEqual(status, 201)
                tool_turn = runtime.Turn(bot['id'], sid, receipt['turn']['id'])
                ui = runtime.UI(None, service, bot)
                ui.tool_receipt(tool_turn, cursor, fixture.FOREIGN)
                run.wait_for(lambda: ui.turn_state(tool_turn) == 'succeeded', '工具回执回合完成', 15)
                status, content = service.request('POST', '/v1/content', {'text': 'UI未知', 'media_type': 'text/plain'})
                self.assertEqual(status, 201)
                body.update(mid='ui-check-running', body_ref=content)
                status, receipt = service.request('POST', f'/v1/sessions/{sid}/messages', body, headers)
                self.assertEqual(status, 201)
                run.wait_for(lambda: (service.data / 'run/test/audit.jsonl').read_text().count('"event": "start"') >= 3,
                             '持续 fake 已启动', 10)
                service.stop()
                service.start()
                self.assertEqual(service.get('/v1/bots')['items'][0]['id'], bot['id'])
                self.assertTrue(service.test_status()['test_mode'])
                recovered = next(s for s in service.get('/v1/sessions')['items'] if s['id'] == sid)
                self.assertEqual(recovered['state'], 'unknown')

    def test_e1_fake_ask_ends_the_turn_and_takes_the_answer_as_a_new_message(self):
        with tempfile.TemporaryDirectory(prefix='aui-ask-', dir='/private/tmp') as tmp:
            service = harness.Service(tmp, '/unused/Anpai.app')
            self.addCleanup(service.close)
            config = json.loads(service.config.read_text())
            # The private MS fixtures are opt-in per service; they only sign synthetic proofs.
            config['ms'] = {'fake_external_only': True}
            service.config.write_text(json.dumps(config))
            with patch.object(service, 'signing', return_value=[]):
                service.start()
                bot = service.seed()
                code, session = service.request('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': 'ui'})
                self.assertEqual(code, 201)
                sid = session['id']
                code, lease = service.request('POST', f'/v1/sessions/{sid}/lease/acquire', {'holder': 'window'})
                self.assertEqual(code, 201)

                def send(prompt):
                    code, ref = service.request('POST', '/v1/content', {'text': prompt, 'media_type': 'text/plain'})
                    self.assertEqual(code, 201)
                    code, receipt = service.request(
                        'POST', f'/v1/sessions/{sid}/messages',
                        {'mid': os.urandom(16).hex(), 'thread': sid, 'to': bot['id'],
                         'kind': 'question', 'body_ref': ref},
                        {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])})
                    self.assertEqual(code, 201)
                    return receipt['turn']['id']

                def state(turn_id):
                    return service.get(f'/v1/sessions/{sid}/turns/{turn_id}')['state']

                def tool_results(turn_id, cursor):
                    epoch, after, found = cursor['epoch'], cursor['high_watermark'], []
                    while True:
                        page = service.get(f'/v1/stream/events?epoch={epoch}&after={after}&limit=100')
                        for event in page['items']:
                            after, data = event['seq'], event['data']
                            if (event['type'] == 'session.turn_event' and data['session_id'] == sid
                                    and data['turn_id'] == turn_id and data['kind'] == 'tool_result'
                                    and not data['late']):
                                found.append(data['payload'])
                        if not page['items']:
                            return found

                cursor = service.get('/v1/snapshot')
                asking = send('UI要你定')
                run.wait_for(lambda: state(asking) not in ('running', 'cancel_pending'), '提问轮结束', 20)
                self.assertEqual(state(asking), 'succeeded')
                record = json.loads((service.root / 'ask-wait.json').read_text())
                self.assertEqual(record['context'], 'UI签名问题：先做 A 还是 B')
                self.assertNotEqual(record['wait']['returncode'], 0)
                self.assertLess(record['wait']['seconds'], 3)
                self.assertTrue(record['wait']['forbidden'] and record['wait']['ends_turn'])
                asked = tool_results(asking, cursor)
                self.assertEqual([result['is_error'] for result in asked], [False])
                self.assertIn('UI提问已发出，按新规则结束本轮', asked[0]['content'])
                decision = next(d for d in service.get('/v1/decisions')['items'] if d['id'] == record['id'])
                self.assertEqual(decision['state'], 'open')

                cursor = service.get('/v1/snapshot')
                proof = service.control({'op': 'ms', 'cmd': 'proof', 'use': 'issue',
                                         'decision_id': decision['id'], 'answer': 'B'})['proof']
                code, answered = service.request('POST', f'/v1/decisions/{decision["id"]}/answer',
                                                 {'answer': 'B', 'proof': proof})
                self.assertEqual(code, 201)
                self.assertEqual((answered['state'], answered['answer'], answered['answered_via']),
                                 ('answered', 'B', 'mac_signed'))

                def delivery():
                    for row in service.get(f'/v1/sessions/{sid}/messages?after=0&limit=100')['items']:
                        if row.get('turn_id') and row['turn_id'] != asking:
                            text = service.get('/v1/content/' + row['message']['body_ref']['sha256'])['text']
                            if '待收答复' in text and '签答：B' in text:
                                return row, text

                row, body = run.wait_for(delivery, '答复作为新消息送达', 20)
                self.assertIn('待收答复\nDecision-ID: ' + decision['id'] + '\n问题：UI签名问题：先做 A 还是 B\n签答：B', body)
                run.wait_for(lambda: state(row['turn_id']) not in ('running', 'cancel_pending'), '回送轮结束', 20)
                self.assertEqual(state(row['turn_id']), 'succeeded')
                delivered = tool_results(row['turn_id'], cursor)
                self.assertEqual([result['is_error'] for result in delivered], [False])
                self.assertIn('UI主管收到：B', delivered[0]['content'])

    def test_m2_fake_tools_dispatch_switch_handoff_and_review_without_window(self):
        with tempfile.TemporaryDirectory(prefix='aui-m2-', dir='/private/tmp') as tmp:
            service = harness.Service(tmp, '/unused/Anpai.app')
            with patch.object(service, 'signing', return_value=[]):
                try:
                    service.start()
                    lead = service.seed()
                    crew = service.seed_crew(lead)
                    milestones.prepare_work_version_fixture(service, crew)

                    def open_session(bot):
                        code, session = service.request('POST', '/v1/sessions',
                                                        {'bot_id': bot['id'], 'workdir': bot['studio']})
                        self.assertEqual(code, 201)
                        return session

                    leases = {}

                    def send(session, prompt):
                        sid = session['id']
                        if sid not in leases:
                            code, lease = service.request('POST', f'/v1/sessions/{sid}/lease/acquire', {'holder': 'window'})
                            self.assertEqual(code, 201)
                            leases[sid] = lease
                        lease = leases[sid]
                        code, ref = service.request('POST', '/v1/content', {'text': prompt, 'media_type': 'text/plain'})
                        self.assertEqual(code, 201)
                        headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation']),
                                   'Idempotency-Key': os.urandom(16).hex()}
                        def submit_after_inbox():
                            code, receipt = service.request('POST', f'/v1/sessions/{sid}/messages',
                                {'mid': prompt, 'thread': sid, 'to': session['bot_id'],
                                 'kind': 'question', 'body_ref': ref}, headers)
                            if code == 409 and receipt.get('error', {}).get('code') == 'TURN_STOP_UNCONFIRMED':
                                return None
                            self.assertEqual(code, 201)
                            return receipt
                        receipt = run.wait_for(submit_after_inbox, 'fake 收件完成后提交消息', 15)
                        turn = receipt['turn']['id']
                        wait_for_turn = lambda: service.get(f'/v1/sessions/{sid}/turns/{turn}')['state'] == 'succeeded'
                        run.wait_for(wait_for_turn, 'fake 主管或验收者工具返回', 15)

                    capability = service.get('/v1/connectors/fake/supervisor-capability')
                    self.assertEqual(capability, {'effective': True,
                                                  'capabilities': sorted(fixture.SUPERVISOR_CAPABILITIES)})
                    first = open_session(lead)
                    send(first, 'UI派活')
                    tasks = service.get('/v1/tasks')['items']
                    self.assertEqual([t['title'] for t in tasks], list(TITLES.values()))
                    changed, checked = tasks
                    send(first, 'UI主管门禁探测')
                    self.assertEqual(json.loads((service.root / 'supervisor-gate.json').read_text()),
                                     {'first_read': 200, 'second_read': 403, 'forbidden': 403,
                                      'missing_session_header': 401})

                    def runs(task):
                        return service.get(f"/v1/tasks/{task['id']}/runs")['items']

                    run.wait_for(lambda: len(runs(changed)) == 2 and runs(changed)[-1]['status'] == 'running'
                                 and runs(checked)[-1]['status'] == 'running', '额度耗尽后两位执行者并行', 15)
                    self.assertEqual([r['bot_version'] for r in runs(changed)], [1, 2])
                    (service.root / 'release').touch()
                    run.wait_for(lambda: all(runs(t)[-1]['status'] == 'done' for t in tasks), '两次 fake 交回', 15)
                    self.assertIn(HANDOFFS[True], (service.workspace / 'change' / ARTIFACT).read_text())
                    handoff = service.stage_handoff(runs(changed)[-1])
                    send(first, 'UI整理交回')
                    tool_log = service.root / 'fake-tools.log'
                    changed, checked = [service.get(f"/v1/tasks/{t['id']}") for t in tasks]
                    self.assertEqual([t['state'] for t in (changed, checked)], ['waiting', 'waiting'],
                                     tool_log.read_text() if tool_log.exists() else '')
                    self.assertEqual(changed['evidence'], [handoff])
                    self.assertIn(HANDOFFS[True], service.get('/v1/content/' + handoff['sha256'])['text'])

                    def reviews(task):
                        return service.get(f"/v1/tasks/{task['id']}/reviews")['items']

                    self.assertEqual([reviews(t) for t in (changed, checked)], [[], []])
                    reviewer = open_session(crew['reviewer'])
                    send(reviewer, 'UI验收返工')
                    self.assertEqual([r['verdict'] for r in reviews(changed)], ['rework'])
                    self.assertEqual(reviews(checked), [])
                    send(reviewer, 'UI验收通过')
                    for task, verdicts in ((changed, ['rework', 'pass']), (checked, ['pass'])):
                        history = reviews(task)
                        self.assertEqual([r['verdict'] for r in history], verdicts)
                        passed = history[-1]
                        self.assertEqual((passed['task_id'], passed['revision'], passed['reviewer_bot']),
                                         (task['id'], task['revision'], crew['reviewer']['id']))
                        self.assertNotEqual(passed['reviewer_bot'], task['owner_bot'])
                        self.assertNotIn(passed['reviewer_bot'], [r['executor'] for r in runs(task)])
                        self.assertGreater(passed['run_watermark'], 0)
                        self.assertEqual(service.get(f"/v1/tasks/{task['id']}")['state'], 'waiting')
                    send(first, 'UI收尾')
                    self.assertEqual([service.get(f"/v1/tasks/{t['id']}")['state'] for t in tasks],
                                     ['done', 'done'], tool_log.read_text() if tool_log.exists() else '')
                finally:
                    service.close()


class ChatPageContractTests(unittest.TestCase):
    """Source-reading checks for the redone chat page. They start nothing and need no window.

    Each pins one contract the window run leans on, so a later edit that breaks it fails here first."""
    SOURCES = harness.ROOT / 'mac/Sources/AnpaiShell'
    # Whole strings the driver waits for that the product no longer draws. Fixed by the owner-approved
    # proposal in the night review; the set may only shrink.
    KNOWN_STALE = set()

    def swift(self, name):
        return (self.SOURCES / name).read_text(encoding='utf-8')

    @staticmethod
    def between(text, start, end):
        begin = text.index(start)
        return text[begin:text.index(end, begin)]

    def test_driver_text_literals_are_whole_product_strings(self):
        """A label the driver waits for must be a whole string the product draws, or fixture text.

        A bare substring is not enough: 「已打断」 survived inside 「还没确认已停止」 after the label itself
        became 「已停止」."""
        product = '\n'.join(path.read_text(encoding='utf-8') for path in self.SOURCES.rglob('*.swift'))
        sources = [harness.HERE / name for name in ('fixture.py', 'fake_work.py', 'fake_ask_wait.py')]
        sources += list((harness.ROOT / 'core').rglob('*.py'))
        fixtures = '\n'.join(path.read_text(encoding='utf-8') for path in sources)
        asked = {}
        for filename in ('run.py', 'runtime.py', 'milestones.py'):
            tree = ast.parse((harness.HERE / filename).read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in ('wait_text', 'contains', 'matches', 'value_is')):
                    continue
                for arg in node.args:
                    if (isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                            and re.search('[\u4e00-\u9fff<]', arg.value)):
                        asked.setdefault(arg.value, []).append(f'{filename}:{node.lineno}')
        self.assertGreaterEqual(len(asked), 12, '没读到驱动等待的文字，检查本身失效')
        missing = {text for text in asked if f'"{text}"' not in product and text not in fixtures}
        self.assertLessEqual(missing, self.KNOWN_STALE,
                             {text: asked[text] for text in missing - self.KNOWN_STALE})

    def test_decision_card_preselection_and_submission_contract(self):
        model = self.swift('ConversationModel.swift')
        self.assertIn('private var decisionChoices: [String: String] = [:]', model)
        # Only an explicit pick (choose) or a submitted answer writes a choice; the prune only filters.
        self.assertEqual(len(re.findall(r'decisionChoices\[[^\]]+\]\s*=[^=]', model)), 2)
        pick = self.between(model, 'func choice(for decisionID', '\n    }\n')
        self.assertIn('decisionChoices[decisionID]', pick)
        self.assertIn('DecisionRow.defaultChoice(for: decision)', pick)
        views = self.swift('ConversationViews.swift')
        default_rule = self.between(views, 'static func defaultChoice(', '\n    }\n')
        self.assertIn('outlinesRecommend(decision.recommend, in: decision)', default_rule)
        controls = self.between(views, 'private var controls: some View', 'private func submitButton')
        self.assertIn('let choice = model.choice(for: decision.id)', controls)
        self.assertIn('chosen: option == choice', controls)
        rule = self.between(views, 'static func submission(', 'static func nextOption')
        self.assertIn('submitTitle(decision, choice: option)', rule)
        self.assertIn('action: option.map(Submission.Action.confirm)', rule)
        button = self.between(views, 'private func submitButton', 'private func optionRow')
        self.assertIn('let enabled = submission.action != nil', button)
        self.assertIn('.disabled(!enabled)', button)

    def test_stop_and_send_are_separate_controls(self):
        views = self.swift('ConversationViews.swift')
        composer = self.between(views, 'private func composer(', 'private func decisionDrawer(')
        self.assertRegex(composer, r'let stopTurn = model\.activeTurn\.flatMap \{ '
                         r'\["running", "cancel_pending"\]\.contains\(\$0\.state\) \? \$0 : nil \}')
        self.assertIn('actions(presentation, stopTurn: stopTurn)', composer)
        self.assertIn('.task(id: stopTurn?.key)', composer)
        actions = self.between(views, '@ViewBuilder private func actions(', 'private func inputAction')
        self.assertLess(actions.index('conversation-stop-'), actions.index('"conversation-send"'))
        self.assertNotRegex(actions, r'\}\s*else')
        stop = re.search(r'^( *)if let turn = stopTurn \{', actions, re.M)
        send = re.search(r'^( *)let enabled = inputAction\(\) == \.send', actions, re.M)
        self.assertTrue(stop and send)
        self.assertEqual(stop.group(1), send.group(1), '发送键不能收进停止键的 if 里或它的 else 里')
        self.assertLess(stop.start(), send.start())
        self.assertIn('Label(stopping ? ChatTurnPhase.stopping : "停止"', actions)
        self.assertIn('.disabled(stopping ||', actions)

    def test_rich_code_blocks_scroll_sideways_and_html_is_never_parsed(self):
        views = self.swift('ConversationViews.swift')
        code_case = self.between(views, 'case .code(let value):', 'case .table')
        self.assertIn('RichCodeBlock(', code_case)
        code = self.between(views, 'private struct RichCodeBlock', 'struct ChatRoster')
        self.assertIn('ScrollView(.horizontal)', code)
        self.assertIn('.fixedSize()', code)
        self.assertIn('复制代码', code)
        table = views[views.index('case .table(let rows):'):]
        self.assertIn('ScrollView(.horizontal)', table[:table.index('private struct') if 'private struct' in table else 900])
        rich = self.swift('ChatRichText.swift')
        self.assertRegex(rich, r'first == "<"[^\n]*\n\s*throw Failure\.unsupported')
        self.assertIn('There are no HTML, attachment, command or remote resource nodes', rich)

    def test_unwired_window_steps_use_product_identifiers(self):
        """chat_window.py is written but not wired in. Its selectors still have to exist."""
        views = '\n'.join(path.read_text(encoding='utf-8') for path in self.SOURCES.rglob('*.swift'))
        product = set(re.findall(r'\.accessibilityIdentifier\("([^"]+)"\)', views))
        product |= set(re.findall(r'id: "([^"]+)"', views))
        product = {re.sub(r'\\\([^)]*\)', '*', selector) for selector in product}
        tree = ast.parse((harness.HERE / 'chat_window.py').read_text(encoding='utf-8'))
        selectors = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                selector = ''.join(piece.value if isinstance(piece, ast.Constant) else '*' for piece in node.values)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                selector = node.value
            else:
                continue
            if re.fullmatch(r'(?:decision|decisions|conversation)(?:-[a-z*]+)+|decisions', selector):
                selectors.add(selector)
        self.assertTrue({'conversation-send', 'decisions', 'decisions-tab-settled'} <= selectors)
        for selector in sorted(selectors):
            self.assertIn(re.sub(r'(?<=-)\d+(?=-|$)', '*', selector), product, selector)
        steps = (harness.HERE / 'run.py').read_text(encoding='utf-8') + (harness.HERE / 'runtime.py').read_text(encoding='utf-8')
        self.assertNotIn('chat_window', steps, '窗口步骤接入前须先由主会话过目')


if __name__ == '__main__':
    unittest.main(verbosity=2)
