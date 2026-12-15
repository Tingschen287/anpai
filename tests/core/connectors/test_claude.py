from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from core.connectors import ClaudeConnector, ConnectorError, LeaseGate, Session
from core.connectors._environment import child_environment
from core.connectors.policy import account_home, external_directory_identity


class LeaseStatus:
    """Service lease double: window/terminal share one fenced input resource."""
    def __init__(self):
        self.handle, self.generation, self.valid = "window", 1, True

    def __call__(self, session_id, *, lease_id, generation, principal):
        return dict(resource_id="resource", can_write=self.valid and
                    lease_id == self.handle and generation == self.generation and principal == "owner")


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('CI', None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.authority = LeaseStatus()
        self.gate = LeaseGate(self.authority)
        self.cli = ClaudeConnector(self.gate, command=(sys.executable,
            str(Path(__file__).with_name("fake_cli.py"))), turn_timeout=5, cancel_timeout=.5)
        self.session = self.cli.start("s1", self.tmp.name, **self.lease())
        self.turns = []
        self.addCleanup(self.stop)

    def lease(self):
        return dict(lease_id=self.authority.handle, generation=self.authority.generation, principal="owner")

    def stop(self):
        for turn in self.turns:
            if not turn.drained.is_set() and turn.process:
                self.cli._kill(turn)
                turn.wait(5)

    def send(self, **request):
        turn = self.cli.send(self.session, "t" + str(len(self.turns)),
                             json.dumps(request), **self.lease())
        self.turns.append(turn)
        return turn

    def output(self, turn):
        turn.wait(5)
        events = list(turn.read(timeout=1))
        return events, [e["data"] for e in events if e["type"] == "session.output"]

    def ready(self, turn):
        event = turn.events.get(timeout=3)
        while event["type"] != "session.output":
            event = turn.events.get(timeout=3)
        self.assertEqual(event["type"], "session.output")
        self.assertIn(event["data"]["chunk"], ("就绪", "后台任务已开始。"))

    @staticmethod
    def process_identity(pid):
        # Cleanup only the process created by this fixture, never a reused PID.
        result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart=", "-o", "command="],
                                capture_output=True, text=True, timeout=2)
        return result.stdout.strip() if result.returncode == 0 else None

    def owned_child(self, marker):
        pid = int(Path(self.tmp.name, marker).read_text())
        identity = self.process_identity(pid)
        self.assertTrue(identity)

        def cleanup():
            if self.process_identity(pid) == identity:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.addCleanup(cleanup)
        return pid

    def assert_process_gone(self, pid, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(.01)
        self.fail(f"fixture process {pid} is still present")

    def test_image_input_guard_counts_exact_stream_frame_and_denies_external(self):
        from unittest.mock import Mock
        from tests.core.backend.test_images import png
        import base64

        images = Mock()
        images.blocks.return_value = [
            dict(type="text", text="看图"),
            dict(type="image", source=dict(type="base64", media_type="image/png",
                                           data=base64.b64encode(png(2, 3)).decode())),
        ]
        self.session._rerun_input_guard = guard = Mock()
        self.session.external = True
        with patch("core.connectors.claude.subprocess.Popen") as launch:
            with self.assertRaisesRegex(ConnectorError, "EXTERNAL_ISOLATION_UNAVAILABLE"):
                self.cli.send(self.session, "external", "看图", images=images, **self.lease())
            images.blocks.assert_not_called()
            self.session.external = False
            self.authority.valid = False
            with self.assertRaisesRegex(ConnectorError, "CONFLICT"):
                self.cli.send(self.session, "expired", "看图", images=images, **self.lease())
            images.blocks.assert_not_called()
            self.authority.valid = True
            images.check.side_effect = ConnectorError("IMAGES_NOT_DELIVERED")
            with self.assertRaisesRegex(ConnectorError, "IMAGES_NOT_DELIVERED"):
                self.cli.send(self.session, "stale", "看图", images=images, **self.lease())
            launch.assert_not_called()
        frame = images.check_size.call_args.args[0]
        guard.expect.assert_called_once_with(len(frame))
        self.assertTrue(frame.endswith(b"\n"))
        self.assertEqual(json.loads(frame)["message"]["content"], images.blocks.return_value)
        self.assertEqual(self.session.state, "idle")

    def test_03_utf8_offsets_snapshot_dedup_and_contract_events(self):
        turn = self.send()
        events, outputs = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertEqual(self.session.native_id, "synthetic-native")
        self.assertEqual("".join(o["chunk"] for o in outputs), "就绪中文\n第二行🙂")
        offset = 0
        for out in outputs:
            self.assertEqual(out["offset"], offset)
            self.assertFalse(out["late"])
            offset += len(out["chunk"].encode())
        kinds = [e["data"]["kind"] for e in events if e["type"] == "session.turn_event"]
        self.assertEqual(kinds, ["tool_call", "tool_result", "usage", "done"])
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual(usage, dict(input_tokens=7, output_tokens=3, context_used=None, context_size=None))
        self.assertFalse(events[-1]["data"]["late"])
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            return  # Full schema check also runs with the contract-test PYTHONPATH.
        schema = json.loads(Path("contracts/ws.schema.json").read_text())
        for seq, event in enumerate(events, 1):
            Draft202012Validator(schema).validate(dict(version=1, epoch="test", seq=seq, **event))

    def test_03_two_turns_use_native_resume_and_stdin(self):
        self.session.env = {"ANPAI_SESSION": "service-issued"}
        self.output(self.send(remember="marker-🙂"))
        turn = self.send(recall=True)
        _, output = self.output(turn)
        self.assertIn("marker-🙂", "".join(e["chunk"] for e in output))
        calls = [json.loads(line) for line in Path(self.tmp.name, "fake-calls.jsonl").read_text().splitlines()]
        self.assertNotIn("--resume", calls[0]["args"])
        self.assertIn("--resume", calls[1]["args"])
        self.assertIn("synthetic-native", calls[1]["args"])
        self.assertTrue(all(c["session"] == "service-issued" for c in calls))
        self.assertNotIn("marker-🙂", str(calls))

    def test_human_launch_uses_allowlisted_environment(self):
        parent = {
            'HOME': self.tmp.name, 'PATH': '/parent/bin', 'USER': 'fixture-user',
            'LANG': 'C', 'LC_ALL': 'C', 'HTTPS_PROXY': 'http://proxy.invalid:8080',
            'ANPAI_SESSION': 'stale-parent-session', 'ANPAI_SESSION_AUTH': 'stale-parent-auth',
            'ANPAI_BASE_URL': 'http://parent.invalid:1', 'ANPAI_PYTHON': '/parent/python',
            'ANPAI_TOKEN_FILE': '/parent/token', 'DINGTALK_ACCESS_TOKEN': 'synthetic-token',
            'SAMPLE_PASSWORD': 'synthetic-password',
        }
        callback = {
            'ANPAI_SESSION': 'synthetic-session', 'ANPAI_SESSION_AUTH': '1',
            'ANPAI_BASE_URL': 'http://127.0.0.1:18761', 'ANPAI_PYTHON': sys.executable,
            'PATH': '/callback/bin',
        }
        self.session.env = {**callback, 'ANPAI_TOKEN_FILE': '/fixture/window-token',
                            'SAMPLE_SECRET': 'not-inherited',
                            'CLAUDE_CONFIG_DIR': '/not-inherited',
                            'ANTHROPIC_API_KEY': 'synthetic-key'}
        original, observed = subprocess.Popen, {}

        def launch(argv, **kwargs):
            observed.update(kwargs)
            return original(argv, **kwargs)

        with patch.dict(os.environ, parent, clear=True), \
                patch('core.connectors.claude.subprocess.Popen', side_effect=launch):
            turn = self.send()
            self.output(turn)
        self.assertEqual(turn.state, 'succeeded')
        expected = {key: parent[key] for key in
                    ('HOME', 'USER', 'LANG', 'LC_ALL', 'HTTPS_PROXY')}
        expected.update(callback)
        self.assertEqual(observed['env'], expected)

    def test_human_launch_rejects_non_default_claude_authentication(self):
        names = ('CLAUDE_CONFIG_DIR', 'ANTHROPIC_CONFIG_DIR', 'CI', 'ANTHROPIC_API_KEY',
                 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'ANTHROPIC_CUSTOM_HEADERS',
                 'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY')
        for name in names:
            message = f'检测到 {name}，Claude 连接器只支持默认登录'
            for value in ('synthetic-value', ''):
                with self.subTest(name=name, empty=not value), \
                        patch.dict(os.environ, {'HOME': self.tmp.name, name: value}, clear=True), \
                        patch('core.connectors.claude.subprocess.Popen') as spawn:
                    previous_turns = len(self.turns)
                    try:
                        with self.assertRaises(ValueError) as error:
                            self.send()
                        self.assertEqual(str(error.exception), message)
                        self.assertEqual(error.exception.code, 'CLAUDE_NON_DEFAULT_LOGIN')
                        self.assertEqual(error.exception.reason, message)
                        spawn.assert_not_called()
                    finally:
                        if len(self.turns) > previous_turns:
                            self.output(self.turns[-1])

    def test_claude_authentication_environment_denylist_is_explicit(self):
        names = (
            'CLAUDE_CONFIG_DIR', 'ANTHROPIC_CONFIG_DIR', 'CI',
            'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_SKIP_AUTH_LOGIN',
            'CLAUDE_CODE_SIMPLE', 'CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST',
            'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY',
            'CLAUDE_CODE_USE_ANTHROPIC_AWS', 'CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD',
            'CLAUDE_CODE_USE_MANTLE', 'CLAUDE_CODE_SKIP_BEDROCK_AUTH',
            'CLAUDE_CODE_SKIP_VERTEX_AUTH', 'CLAUDE_CODE_SKIP_FOUNDRY_AUTH',
            'CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH', 'CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH',
            'CLAUDE_CODE_SKIP_MANTLE_AUTH', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN',
            'ANTHROPIC_BASE_URL', 'ANTHROPIC_CUSTOM_HEADERS', 'ANTHROPIC_PROFILE',
            'ANTHROPIC_FEDERATION_RULE_ID', 'ANTHROPIC_ORGANIZATION_ID', 'ANTHROPIC_WORKSPACE_ID',
            'ANTHROPIC_AWS_API_KEY', 'ANTHROPIC_AWS_BASE_URL', 'ANTHROPIC_AWS_WORKSPACE_ID',
            'ANTHROPIC_GOOGLE_CLOUD_BASE_URL', 'ANTHROPIC_GOOGLE_CLOUD_PROJECT',
            'ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID', 'ANTHROPIC_FOUNDRY_API_KEY',
            'ANTHROPIC_FOUNDRY_AUTH_TOKEN', 'ANTHROPIC_FOUNDRY_BASE_URL', 'ANTHROPIC_FOUNDRY_RESOURCE',
            'ANTHROPIC_BEDROCK_BASE_URL', 'ANTHROPIC_BEDROCK_MANTLE_BASE_URL',
            'ANTHROPIC_VERTEX_BASE_URL', 'ANTHROPIC_VERTEX_PROJECT_ID', 'AWS_BEARER_TOKEN_BEDROCK',
        )
        for name in names:
            message = f'检测到 {name}，Claude 连接器只支持默认登录'
            for value in ('synthetic-value', ''):
                with self.subTest(name=name, empty=not value), \
                        patch.dict(os.environ, {'HOME': self.tmp.name, name: value}, clear=True):
                    with self.assertRaises(ValueError) as error:
                        child_environment('claude')
                    self.assertEqual(str(error.exception), message)
                    self.assertEqual(error.exception.code, 'CLAUDE_NON_DEFAULT_LOGIN')
                    self.assertEqual(error.exception.reason, message)

    def test_human_launch_drops_unreplaced_parent_callbacks(self):
        parent = {'HOME': self.tmp.name, 'PATH': '/parent/bin',
                  'ANPAI_SESSION': 'stale-session', 'ANPAI_SESSION_AUTH': 'stale-auth',
                  'ANPAI_BASE_URL': 'http://parent.invalid:1', 'ANPAI_PYTHON': '/parent/python',
                  'ANPAI_TOKEN_FILE': '/parent/token'}
        self.session.env = {'PATH': '/callback/bin'}
        original, observed = subprocess.Popen, {}

        def launch(argv, **kwargs):
            observed.update(kwargs)
            return original(argv, **kwargs)

        with patch.dict(os.environ, parent, clear=True), \
                patch('core.connectors.claude.subprocess.Popen', side_effect=launch):
            turn = self.send()
            self.output(turn)
        self.assertEqual(turn.state, 'succeeded')
        self.assertEqual(observed['env'], {'HOME': self.tmp.name, 'PATH': '/callback/bin'})

    def test_external_launch_ignores_host_credentials_and_command_overrides(self):
        from core.connectors import policy
        policy_fixture = patch.object(policy, 'read_managed_settings', return_value=policy.ManagedSettings())
        policy_fixture.start()
        self.addCleanup(policy_fixture.stop)
        self.cli.command = ('claude', '--dangerously-skip-permissions')
        self.cli.allowed_tools = ('Bash(anpai:*)',)
        self.session.external = True
        self.session.external_dir_identity = external_directory_identity(self.session.workdir)
        self.session.fresh = True
        self.session.native_id = '12345678-1234-4234-8234-123456789abc'
        self.session.env = {'ANPAI_SESSION': 'service-secret', 'PATH': '/unsafe'}
        original, observed = __import__('subprocess').Popen, {}
        fake = Path(__file__).resolve().parents[3] / 'core/testing/external_cli.py'
        capture = self.tmp.name + '-input.json'
        self.addCleanup(lambda: Path(capture).unlink(missing_ok=True))

        def launch(argv, **kwargs):
            observed.update(argv=argv, env=kwargs['env'], cwd=kwargs['cwd'], empty=not any(Path(kwargs['cwd']).iterdir()))
            return original([sys.executable, '-I', '-B', str(fake), self.session.native_id, capture], **kwargs)

        with patch.dict(os.environ, {'DINGTALK_ACCESS_TOKEN': 'secret', 'ANTHROPIC_API_KEY': 'secret',
                                     'ANPAI_SESSION': 'secret', 'CLAUDE_CONFIG_DIR': '/unsafe',
                                     'HOME': '/unsafe', 'PATH': '/unsafe'}), \
                patch('core.connectors.claude.subprocess.Popen', side_effect=launch):
            turn = self.cli.send(self.session, 'external', '{"external": true}', **self.lease())
            self.turns.append(turn)
            self.output(turn)
        self.assertEqual(turn.state, 'succeeded')
        self.assertEqual(Path(observed['cwd']), Path(self.tmp.name).resolve())
        self.assertTrue(observed['empty'])
        self.assertEqual(set(observed['env']), {'HOME', 'PATH'})
        self.assertEqual(observed['env']['PATH'], os.defpath)
        self.assertEqual(observed['env']['HOME'], str(account_home()))
        argv = observed['argv']
        self.assertNotIn('/unsafe', argv[0])
        self.assertEqual(argv[argv.index('--tools') + 1], 'Read,Glob,Grep')
        self.assertEqual(argv[argv.index('--allowedTools') + 1], 'Read,Glob,Grep')
        self.assertFalse(any('dangerously' in x.lower() or 'bypass' in x.lower() or
                             'skip-permission' in x.lower() for x in argv))
        self.assertNotIn('--add-dir', argv)
        with patch('core.connectors.claude.subprocess.Popen') as spawn:
            with self.assertRaises(ConnectorError) as error:
                self.cli.send(self.session, 'second', '{"external": true}', **self.lease())
            self.assertEqual(error.exception.code, 'EXTERNAL_SESSION_SINGLE_TURN')
            spawn.assert_not_called()

    def test_each_external_launch_rechecks_changed_managed_policy(self):
        from core.connectors import policy
        self.session.external, self.session.fresh = True, True
        self.session.external_dir_identity = external_directory_identity(self.session.workdir)
        self.session.native_id = '12345678-1234-4234-8234-123456789abc'
        fake = Path(__file__).resolve().parents[3] / 'core/testing/external_cli.py'
        capture = self.tmp.name + '-policy-input.json'
        self.addCleanup(lambda: Path(capture).unlink(missing_ok=True))
        original = __import__('subprocess').Popen

        def launch(argv, **kwargs):
            return original([sys.executable, '-I', '-B', str(fake), self.session.native_id, capture], **kwargs)

        changed = policy.ManagedSettings(({'hooks': {'SessionStart': [{'hooks': [
            {'type': 'command', 'command': 'touch /tmp/no'}]}]}},))
        with patch.object(policy, 'read_managed_settings', side_effect=[policy.ManagedSettings(), changed]) as read, \
                patch('core.connectors.claude.subprocess.Popen', side_effect=launch) as spawn:
            first = self.cli.send(self.session, 'first', '{}', **self.lease())
            self.turns.append(first)
            self.output(first)
            second_dir = Path(self.tmp.name) / 'second'
            second_dir.mkdir(mode=0o700)
            second = self.cli.start('s2', str(second_dir), **self.lease())
            second.external, second.fresh = True, True
            second.external_dir_identity = external_directory_identity(second.workdir)
            with self.assertRaises(ConnectorError) as error:
                self.cli.send(second, 'second', '{}', **self.lease())
            self.assertEqual(error.exception.code, 'EXTERNAL_MANAGED_POLICY_REJECTED')
            self.assertIn('钩子', error.exception.reason)
            self.assertEqual(read.call_count, 2)
            self.assertEqual(spawn.call_count, 1)

    def test_03_snapshot_fallback(self):
        for mode in ("snapshot", "blocks"):
            _, output = self.output(self.send(mode=mode))
            self.assertEqual("".join(e["chunk"] for e in output), "就绪中文\n第二行🙂", mode)

    def test_first_result_is_provisional_while_cli_continues(self):
        turn = self.send(mode="two_stage_final_error")
        self.ready(turn)
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        self.assertEqual(turn.state, 'running')
        Path(self.tmp.name, 'continue-two-stage').touch()
        events, output = self.output(turn)
        self.assertEqual(turn.state, 'failed')
        self.assertIn('中文', ''.join(e['chunk'] for e in output))
        self.assertFalse(any(e['data']['late'] for e in events))

    def test_first_result_cannot_be_used_as_interrupt_receipt(self):
        turn = self.send(mode="two_stage_no_receipt")
        self.ready(turn)
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertEqual(turn.state, 'unknown')

    def test_background_interrupt_without_receipt_confirms_exit_and_can_continue(self):
        turn = self.send(mode="two_stage_exit_on_interrupt")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        self.cli.interrupt(self.session, **self.lease())
        events, _ = self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
        self.assertEqual(turn.process.returncode, 0)
        self.assertTrue(turn.exited_before_cleanup and turn.stopped)
        self.assertEqual(turn.stop_kind, "execution_stopped")
        self.assertFalse(any(e["data"].get("late") for e in events))
        self.assertEqual(self.output(self.send())[0][-1]["data"]["kind"], "done")

    def test_background_child_holding_pipes_is_cleaned_after_cli_exit(self):
        turn = self.send(mode="two_stage_child_holds_group")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("child-ready")
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertTrue(turn.exited_before_cleanup and turn.stopped)
        self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
        self.assert_process_gone(child)

    def test_detached_descendant_group_is_cleaned_after_interrupt(self):
        turn = self.send(mode="two_stage_detached_child")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("detached-child")
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertIn(child, turn.cancel_groups)
        self.assertTrue(turn.stopped)
        self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
        self.assert_process_gone(child)

    def test_descendant_changing_group_after_signal_is_cleaned_by_identity(self):
        turn = self.send(mode="two_stage_escape_after_interrupt")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("escaping-child")
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertTrue(Path(self.tmp.name, "child-escaped").exists())
        self.assertIn(child, turn.cancel_processes)
        self.assertNotIn(child, turn.cancel_groups)
        self.assertTrue(turn.stopped)
        self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
        self.assert_process_gone(child)

    def test_interrupt_cleans_own_sleep_but_not_unrelated_same_name(self):
        unrelated = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def reap_unrelated():
            if unrelated.poll() is None:
                unrelated.terminate()
            unrelated.wait(timeout=3)
        self.addCleanup(reap_unrelated)
        turn = self.send(mode="two_stage_separate_group")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("separate-group-child")
        self.assertEqual(os.getpgid(child), child)
        self.assertEqual(os.getsid(child), turn.process.pid)
        self.assertNotEqual(os.getsid(unrelated.pid), turn.process.pid)
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
        self.assertTrue(turn.stopped)
        self.assert_process_gone(child)
        self.assertIsNone(unrelated.poll(), "another session's same-name process was killed")
        self.assertEqual(self.output(self.send())[0][-1]["data"]["kind"], "done")

    def test_complex_background_command_with_identified_descendant_is_cleaned(self):
        turn = self.send(mode="two_stage_complex_group")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("separate-group-child")
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertIn(child, turn.cancel_processes)
        self.assertTrue(turn.stopped)
        self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
        self.assert_process_gone(child)

    def test_cleanup_permission_denied_keeps_turn_unknown_and_reports_reason(self):
        turn = self.send(mode="two_stage_separate_group")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("separate-group-child")
        original_kill, original_killpg = os.kill, os.killpg
        denied = []

        def deny_child_signal(original, pid, signum):
            if pid == child and signum in (signal.SIGTERM, signal.SIGKILL):
                denied.append(signum)
                raise PermissionError(errno.EPERM, "synthetic permission denial")
            return original(pid, signum)

        with patch("core.connectors.claude.os.kill", side_effect=lambda p, s: deny_child_signal(original_kill, p, s)), \
             patch("core.connectors.claude.os.killpg", side_effect=lambda p, s: deny_child_signal(original_killpg, p, s)):
            self.cli.interrupt(self.session, **self.lease())
            events, _ = self.output(turn)
        self.assertTrue(denied, "cleanup never attempted to signal the known descendant")
        self.assertFalse(turn.stopped)
        self.assertEqual((turn.state, self.session.state), ("unknown", "unknown"))
        errors = [event["data"]["payload"] for event in events if event["data"].get("kind") == "error"]
        self.assertIn("background_permission_denied", [error.get("code") for error in errors])
        os.kill(child, 0)  # The fixture cleans this child after the assertions.

    def test_cleanup_escalates_term_to_kill_for_stubborn_child(self):
        turn = self.send(mode="two_stage_ignores_term")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("ignored-term-child")
        original_kill, original_killpg = os.kill, os.killpg
        sent = []

        def record_child_signal(original, pid, signum):
            if pid == child and signum in (signal.SIGTERM, signal.SIGKILL):
                sent.append(signum)
            return original(pid, signum)

        with patch("core.connectors.claude.os.kill", side_effect=lambda p, s: record_child_signal(original_kill, p, s)), \
             patch("core.connectors.claude.os.killpg", side_effect=lambda p, s: record_child_signal(original_killpg, p, s)):
            self.cli.interrupt(self.session, **self.lease())
            self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
        self.assertIn(signal.SIGTERM, sent)
        self.assertIn(signal.SIGKILL, sent)
        self.assertLess(sent.index(signal.SIGTERM), sent.index(signal.SIGKILL))
        self.assert_process_gone(child)

    def test_reused_pid_identity_is_never_signalled_and_stays_unknown(self):
        turn = self.send(mode="two_stage_separate_group")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("separate-group-child")
        original_info = self.cli._process_info

        def altered_info(pid):
            info = original_info(pid)
            if pid == child and turn.cancel_at is not None:
                return replace(info, started=(*info.started, 1))
            return info

        with patch.object(self.cli, "_process_info", side_effect=altered_info):
            self.cli.interrupt(self.session, **self.lease())
            events, _ = self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("unknown", "unknown"))
        errors = [event["data"]["payload"].get("code") for event in events if event["data"].get("kind") == "error"]
        self.assertIn("background_identity_changed", errors)
        os.kill(child, 0)  # An identity mismatch must prevent signalling.

    def test_reused_or_reaped_root_never_receives_any_signal(self):
        turn = self.send(mode="two_stage_exit_on_interrupt")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        with self.gate.lock:
            anchor = turn.root_identity
            self.assertIsNotNone(anchor)
            with patch("core.connectors.claude.os.kill") as kill, \
                    patch("core.connectors.claude.os.killpg") as killpg:
                turn.root_identity = replace(anchor, started=(*anchor.started, 1))
                with self.assertRaises(ConnectorError):
                    self.cli.interrupt(self.session, **self.lease())
                # Even a stale/incorrect snapshot cannot bypass the final
                # identity check immediately before the group signal.
                with patch.object(self.cli, "_descendant_groups",
                                  return_value=(frozenset({anchor.group}), frozenset({anchor.pid}))):
                    with self.assertRaises(ConnectorError):
                        self.cli.interrupt(self.session, **self.lease())
                self.cli._kill(turn)
                turn.root_identity = anchor
                with patch.object(turn.process, "poll", return_value=0):
                    with self.assertRaises(ConnectorError):
                        self.cli.interrupt(self.session, **self.lease())
                    self.cli._kill(turn)
                kill.assert_not_called()
                killpg.assert_not_called()
        self.assertIsNone(turn.cancel_at)
        Path(self.tmp.name, "continue-two-stage").touch()
        self.output(turn)
        self.assertEqual(turn.state, "succeeded")

    def test_root_group_and_session_safety_checked_before_timeout_kill(self):
        turn = self.send(mode="two_stage_exit_on_interrupt")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        with self.gate.lock:
            anchor = turn.root_identity
            for group, session in ((0, anchor.session), (1, anchor.session),
                                   (os.getpgrp(), anchor.session), (anchor.group, 0),
                                   (anchor.group, 1), (anchor.group, os.getsid(0))):
                unsafe = replace(anchor, group=group, session=session)
                turn.root_identity = unsafe
                with patch.object(self.cli, "_process_info", return_value=unsafe), \
                        patch("core.connectors.claude.os.killpg") as killpg:
                    with self.assertRaises(PermissionError):
                        self.cli._kill(turn)
                    killpg.assert_not_called()
            turn.root_identity = anchor
        Path(self.tmp.name, "continue-two-stage").touch()
        self.output(turn)

    def test_root_signal_and_reaping_are_serialized(self):
        turn = self.send(mode="two_stage_exit_on_interrupt")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        signalling, release, polling, finished = (threading.Event() for _ in range(4))

        def hold_signal(*args):
            signalling.set()
            self.assertTrue(release.wait(3))

        def poll():
            polling.set()
            self.cli._poll(turn)
            finished.set()

        with patch("core.connectors.claude.os.killpg", side_effect=hold_signal):
            with ThreadPoolExecutor(max_workers=2) as pool:
                signal_future = pool.submit(self.cli._kill, turn)
                self.assertTrue(signalling.wait(3))
                poll_future = pool.submit(poll)
                self.assertTrue(polling.wait(3))
                self.assertFalse(finished.wait(.1))
                release.set()
                signal_future.result(3)
                poll_future.result(3)
        Path(self.tmp.name, "continue-two-stage").touch()
        self.output(turn)

    def test_sampling_keeps_distinct_identities_when_descendant_pid_is_reused(self):
        from core.connectors.claude import _Process, _process_key

        turn = self.send(mode="two_stage_exit_on_interrupt")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        with self.gate.lock:
            root = turn.root_identity
            old = _Process(2147483000, root.pid, root.group, root.session, root.uid,
                           (root.started[0] + 1, *root.started[1:]))
            new = replace(old, started=(root.started[0] + 2, *root.started[1:]))
            table = {root.pid: (root.parent, root.group, root.uid, 'S'),
                     old.pid: (root.pid, root.group, root.uid, 'S')}
            turn.observed_descendants[_process_key(old)] = old
            with patch.object(self.cli, '_process_table', return_value=table), \
                    patch.object(self.cli, '_process_info', side_effect=lambda pid: root if pid == root.pid else new):
                self.assertIsNotNone(self.cli._sample_descendants(turn))
            self.assertIn(_process_key(old), turn.observed_descendants)
            self.assertIn(_process_key(new), turn.observed_descendants)
            turn.cancel_snapshot = dict(turn.observed_descendants)
            with patch.object(self.cli, '_process_table', return_value={old.pid: table[old.pid]}), \
                    patch.object(self.cli, '_process_info', return_value=new), \
                    patch.object(self.cli, '_session_processes', return_value={old.pid}):
                alive, issue = self.cli._inspect_cancelled(turn)
            self.assertEqual(alive, {_process_key(new)})
            self.assertEqual(issue, 'background_identity_changed')
            with patch.object(self.cli, '_inspect_cancelled',
                              side_effect=[(alive, issue), (set(), issue)]), \
                    patch.object(self.cli, '_process_info', return_value=new), \
                    patch('core.connectors.claude.os.kill') as kill:
                self.assertEqual(self.cli._cleanup_descendants(turn), issue)
                kill.assert_called_once_with(new.pid, signal.SIGTERM)
            turn.cancel_snapshot = None
            turn.observed_descendants.clear()
        Path(self.tmp.name, "continue-two-stage").touch()
        self.output(turn)

    def test_missing_process_table_entry_with_unreadable_identity_is_unknown(self):
        from core.connectors.claude import _Process, _process_key

        turn = self.send(mode='two_stage_exit_on_interrupt')
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        with self.gate.lock:
            root = turn.root_identity
            child = _Process(2147483000, root.pid, root.group, root.session, root.uid,
                             (root.started[0] + 1, *root.started[1:]))
            turn.cancel_snapshot = {_process_key(child): child}
            turn.cancel_at = time.monotonic()
            with patch.object(self.cli, '_process_table', return_value={}), \
                    patch.object(self.cli, '_process_info', side_effect=PermissionError(errno.EPERM, 'synthetic')), \
                    patch.object(self.cli, '_session_processes', return_value=set()), \
                    patch.object(self.cli, '_stopped', return_value=True):
                self.assertFalse(self.cli._all_stopped(turn))
            self.assertEqual(turn.cleanup_error, 'background_permission_denied')
            turn.cleanup_error = None
            with patch.object(self.cli, '_process_table', return_value={}), \
                    patch.object(self.cli, '_process_info', side_effect=ProcessLookupError(errno.ESRCH, 'masked')), \
                    patch.object(self.cli, '_session_processes', return_value=set()), \
                    patch.object(self.cli, '_stopped', return_value=True), \
                    patch('core.connectors.claude.os.kill') as probe:
                self.assertFalse(self.cli._all_stopped(turn))
                probe.assert_called_once_with(child.pid, 0)
            self.assertEqual(turn.cleanup_error, 'background_snapshot_unavailable')
            turn.cancel_snapshot = None
            turn.cancel_at = None
            turn.cleanup_error = None
        Path(self.tmp.name, 'continue-two-stage').touch()
        self.output(turn)

    def _cleanup_identity_failure_settles_unknown(self, missing_anchor):
        self.cli.turn_timeout = 1
        turn = self.send(mode='two_stage_exit_on_interrupt')
        deadline = time.monotonic() + .8
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        if missing_anchor:
            turn.root_identity = None
        try:
            with patch.object(self.cli, '_process_info', side_effect=OSError(errno.EIO, 'synthetic')):
                events, _ = self.output(turn)
            self.assertIsNone(turn.process.returncode)
            self.assertEqual((turn.state, self.session.state), ('unknown', 'unknown'))
            self.assertTrue(turn.drained.is_set())
            self.assertFalse(turn.stopped)
            self.assertTrue(all(stream.closed for stream in
                                (turn.process.stdin, turn.process.stdout, turn.process.stderr)))
            self.assertTrue(any(e['data'].get('kind') == 'error' for e in events))
            with self.assertRaises(ConnectorError):
                self.send()
        finally:
            if turn.process.poll() is None:
                turn.process.kill()
            turn.process.wait(timeout=3)

    def test_missing_root_identity_and_wait_timeout_drains_unknown(self):
        self._cleanup_identity_failure_settles_unknown(True)

    def test_cleanup_root_identity_eio_and_wait_timeout_drains_unknown(self):
        self._cleanup_identity_failure_settles_unknown(False)

    def test_unexpected_stop_verification_exception_drains_unknown(self):
        with patch.object(self.cli, '_all_stopped', side_effect=RuntimeError('synthetic')):
            turn = self.send()
            events, _ = self.output(turn)
        self.assertEqual((turn.state, self.session.state), ('unknown', 'unknown'))
        self.assertFalse(turn.stopped)
        self.assertTrue(any(e['data'].get('kind') == 'error' for e in events))

    def test_sampled_foreground_daemon_is_cleaned_before_interrupted(self):
        turn = self.send(mode="two_stage_foreground_daemon")
        deadline = time.monotonic() + 4
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("foreground-daemon")
        self.assertIn(child, {info.pid for info in turn.observed_descendants.values()})
        self.assertNotEqual(self.cli._process_info(child).parent, turn.process.pid)
        writes = Path(self.tmp.name, "daemon-writes")
        self.assertTrue(writes.stat().st_size)
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
        self.assert_process_gone(child)
        size = writes.stat().st_size
        time.sleep(.15)
        self.assertEqual(writes.stat().st_size, size)

    def test_sampled_foreground_daemon_cleanup_failure_blocks_next_turn(self):
        turn = self.send(mode="two_stage_foreground_daemon")
        deadline = time.monotonic() + 4
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("foreground-daemon")
        self.assertIn(child, {info.pid for info in turn.observed_descendants.values()})
        real_kill = os.kill

        def deny_child(pid, signum):
            if pid == child and signum in (signal.SIGTERM, signal.SIGKILL):
                raise PermissionError(errno.EPERM, "synthetic")
            return real_kill(pid, signum)

        with patch("core.connectors.claude.os.kill", side_effect=deny_child):
            self.cli.interrupt(self.session, **self.lease())
            self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("unknown", "unknown"))
        self.assertFalse(turn.stopped)
        with self.assertRaises(ConnectorError) as error:
            self.send()
        self.assertEqual(error.exception.code, "TURN_STOP_UNCONFIRMED")
        os.kill(child, 0)

    def test_periodic_sampling_stops_when_turn_finishes(self):
        with patch.object(self.cli, '_sample_descendants', wraps=self.cli._sample_descendants) as sample:
            turn = self.send(mode='two_stage_exit_on_interrupt')
            deadline = time.monotonic() + 3
            while sample.call_count == 0 and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertGreater(sample.call_count, 0)
            Path(self.tmp.name, 'continue-two-stage').touch()
            self.output(turn)
            count = sample.call_count
            time.sleep(1.1)
            self.assertEqual(sample.call_count, count)
            self.assertEqual(turn.state, 'succeeded')

    def test_normal_completion_does_not_kill_background_sleep(self):
        turn = self.send(mode="two_stage_separate_group", duration=2)
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("separate-group-child")
        Path(self.tmp.name, "continue-two-stage").touch()
        self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("succeeded", "idle"))
        os.kill(child, 0)  # Still running after the CLI's normal exit.
        self.assert_process_gone(child)  # Completes naturally without a signal.

    def test_normal_completion_does_not_kill_same_group_background_sleep(self):
        turn = self.send(mode="two_stage_same_group", duration=2)
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("same-group-child")
        self.assertEqual(os.getpgid(child), turn.process.pid)
        Path(self.tmp.name, "continue-two-stage").touch()
        self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("succeeded", "idle"))
        os.kill(child, 0)
        self.assert_process_gone(child)

    def test_normal_completion_with_inherited_pipes_settles_without_killing_child(self):
        turn = self.send(mode="two_stage_same_group_held_pipe", duration=4)
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("same-group-pipe-child")
        self.assertEqual(os.getpgid(child), turn.process.pid)
        Path(self.tmp.name, "continue-two-stage").touch()
        self.assertTrue(turn.drained.wait(1.5), "normal completion waited for inherited pipes to close")
        self.assertEqual((turn.state, self.session.state), ("succeeded", "idle"))
        os.kill(child, 0)  # CLI exit must not terminate the normal background task.
        self.assert_process_gone(child, timeout=6)

    def test_linux_process_identity_parses_comm_and_start_time(self):
        fields = ["S", "321", "456", "789"] + [str(n) for n in range(100, 115)] + ["123456789"]
        proc_stat = "731 (worker ) child (round)) " + " ".join(fields) + "\n"
        with patch("core.connectors.claude.sys.platform", "linux"), \
             patch("core.connectors.claude.Path.read_text", return_value=proc_stat) as read, \
             patch("core.connectors.claude.os.stat") as stat:
            stat.return_value.st_uid = 4321
            info = self.cli._process_info(731)
        read.assert_called_once_with()
        stat.assert_called_once_with("/proc/731")
        self.assertEqual((info.pid, info.parent, info.group, info.session, info.uid, info.started),
                         (731, 321, 456, 789, 4321, (123456789,)))

    def test_darwin_process_info_without_errno_does_not_claim_process_exited(self):
        with patch('core.connectors.claude.sys.platform', 'darwin'), \
                patch('core.connectors.claude.ctypes.CDLL') as library, \
                patch('core.connectors.claude.ctypes.get_errno', return_value=0):
            library.return_value.proc_pidinfo.return_value = 0
            with self.assertRaises(OSError) as error:
                self.cli._process_info(731)
        self.assertEqual(error.exception.errno, errno.EIO)

    def test_unsent_interrupt_keeps_turn_running_and_background_untouched(self):
        turn = self.send(mode="two_stage_separate_group", duration=2)
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("separate-group-child")
        with patch.object(self.gate, "signal", side_effect=PermissionError(errno.EPERM, "synthetic")):
            with self.assertRaises(ConnectorError) as error:
                self.cli.interrupt(self.session, **self.lease())
        self.assertEqual(error.exception.code, "SIGNAL_FAILED")
        self.assertIsNone(turn.cancel_at)
        self.assertEqual((turn.state, self.session.state), ("running", "busy"))
        os.kill(child, 0)
        Path(self.tmp.name, "continue-two-stage").touch()
        self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("succeeded", "idle"))
        self.assert_process_gone(child)

    def test_known_limit_instant_orphan_with_new_session_is_not_observable(self):
        turn = self.send(mode="two_stage_orphan_before_interrupt")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("early-orphan")
        known = self.owned_child("known-child")
        self.assertNotEqual(os.getsid(child), turn.root_identity.session)
        self.assertNotEqual(self.cli._process_info(child).parent, turn.process.pid)
        # Known limitation: the daemon detached and created a session within
        # one sampling interval, before it could be observed.
        time.sleep(1.2)
        self.assertNotIn(child, {info.pid for info in turn.observed_descendants.values()})
        self.assertIn(known, {info.pid for info in turn.observed_descendants.values()})
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        os.kill(child, 0)
        self.assert_process_gone(known)
        self.assertNotIn(child, turn.cancel_processes)
        self.assertTrue(turn.stopped)
        self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
        writes = Path(self.tmp.name, "early-orphan-writes")
        size = writes.stat().st_size
        time.sleep(.15)
        self.assertGreater(writes.stat().st_size, size)

    def test_reparented_same_session_process_is_cleaned_before_interrupted(self):
        turn = self.send(mode="two_stage_session_orphan")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        child = self.owned_child("session-orphan")
        self.assertEqual(os.getsid(child), turn.process.pid)
        self.assertNotIn(child, {info.pid for info in turn.observed_descendants.values()})
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
        self.assertTrue(turn.stopped)
        self.assertIn(child, turn.cancel_processes)
        self.assert_process_gone(child)

    def test_child_started_after_signal_in_same_session_blocks_stop(self):
        turn = self.send(mode="two_stage_orphan_after_interrupt")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        self.cli.interrupt(self.session, **self.lease())
        events, _ = self.output(turn)
        child = self.owned_child("late-orphan")
        self.assertNotIn(child, turn.cancel_processes)
        self.assertEqual(os.getsid(child), turn.process.pid)
        self.assertFalse(turn.stopped)
        self.assertEqual((turn.state, self.session.state), ("unknown", "unknown"))
        errors = [event["data"]["payload"].get("code") for event in events if event["data"].get("kind") == "error"]
        self.assertIn("background_new_descendant", errors)

    def test_failed_descendant_inspection_does_not_send_interrupt(self):
        from unittest.mock import patch
        turn = self.send(mode="two_stage_exit_on_interrupt")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        with patch.object(self.cli, "_descendant_groups", return_value=None), \
                patch("core.connectors.claude.os.killpg") as killpg:
            with self.assertRaises(ConnectorError) as error:
                self.cli.interrupt(self.session, **self.lease())
            self.assertEqual(error.exception.code, "SIGNAL_FAILED")
            killpg.assert_not_called()
        self.assertIsNone(turn.cancel_at)
        self.assertEqual((turn.state, self.session.state), ("running", "busy"))
        Path(self.tmp.name, "continue-two-stage").touch()
        self.output(turn)
        self.assertEqual(turn.state, "succeeded")

    def test_unconfirmed_process_group_remains_unknown(self):
        from unittest.mock import patch
        turn = self.send(mode="two_stage_exit_on_interrupt")
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        with patch.object(self.cli, "_stopped", return_value=False):
            self.cli.interrupt(self.session, **self.lease())
            self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("unknown", "unknown"))

    def test_sigkill_after_intermediate_result_is_unknown(self):
        self._abnormal_after_intermediate_result('two_stage_kill', -9)

    def test_exit_one_after_intermediate_result_is_unknown(self):
        self._abnormal_after_intermediate_result('two_stage_exit1', 1)

    def _abnormal_after_intermediate_result(self, mode, returncode):
        turn = self.send(mode=mode)
        deadline = time.monotonic() + 3
        while not turn.result_seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(turn.result_seen)
        Path(self.tmp.name, 'continue-two-stage').touch()
        self.output(turn)
        self.assertEqual(turn.process.returncode, returncode)
        self.assertEqual((turn.state, self.session.state), ('unknown', 'unknown'))

    def test_08_interrupt_error_receipt_exit_zero_and_late_events(self):
        turn = self.send(mode="cancel")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        with self.assertRaises(ConnectorError):
            self.send()
        events, output = self.output(turn)
        self.assertEqual(turn.state, "interrupted")
        self.assertEqual(turn.process.returncode, 0)
        self.assertEqual([e["chunk"] for e in output], ["回执前🙂", "回执后"])
        self.assertTrue(all(e["data"]["late"] for e in events))
        self.assertTrue(all(e["data"]["turn_id"] == turn.id for e in events))
        _, next_output = self.output(self.send())
        self.assertNotIn("回执", "".join(e["chunk"] for e in next_output))

    def test_08_success_result_is_not_cancel_receipt(self):
        turn = self.send(mode="cancel_success")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        with self.assertRaises(ConnectorError):
            self.send()

    def test_08_no_cancel_receipt_is_unknown(self):
        turn = self.send(mode="no_receipt")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertEqual(turn.state, "unknown")

    def test_09_exit_zero_message_stop_and_kill_without_result_are_unknown(self):
        for mode in ("missing_result", "die"):
            with self.subTest(mode=mode):
                turn = self.send(mode=mode)
                self.output(turn)
                self.assertEqual(turn.state, "unknown")
                self.assertEqual(self.session.state, "unknown")
                with self.assertRaises(ConnectorError):
                    self.send()
                calls = Path(self.tmp.name, "fake-calls.jsonl").read_text().splitlines()
                self.assertEqual(len(calls), len(self.turns))
                self.session = self.cli.resume(self.session, "next-" + mode, confirmed=True, **self.lease())

    def test_09_timeout_is_unknown_and_process_stopped(self):
        self.cli.turn_timeout = .3
        turn = self.send(mode="stall")
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertTrue(turn.stopped)

    def test_10_explicit_resume_new_incarnation_preserves_unknown(self):
        self.output(self.send(remember="secret-marker"))
        old = self.send(mode="die")
        self.output(old)
        with self.assertRaises(ConnectorError):
            self.cli.resume(self.session, "s2", **self.lease())
        previous = self.session
        self.session = self.cli.resume(previous, "s2", confirmed=True, **self.lease())
        self.assertEqual(previous.state, "unknown")
        self.assertEqual(old.state, "unknown")
        _, output = self.output(self.send(recall=True))
        self.assertIn("secret-marker", "".join(e["chunk"] for e in output))

    def test_10_restart_requires_external_stop_evidence(self):
        previous = Session("prior", self.tmp.name, "resource", "synthetic-native", "unknown")
        with self.assertRaises(ConnectorError):
            self.cli.resume(previous, "new", confirmed=True, **self.lease())
        new = self.cli.resume(previous, "new", confirmed=True, stop_verified=True, **self.lease())
        self.assertIsNone(new.turn)  # Resume never replays a prompt or spawns a process.
        self.assertEqual(previous.state, "unknown")

    def test_11_terminal_lease_stale_fence_expiry_and_concurrent_send(self):
        stale = self.lease()
        self.authority.handle, self.authority.generation = "terminal", 2
        with self.assertRaises(ConnectorError):
            self.cli.send(self.session, "stale", "{}", **stale)
        self.authority.valid = False
        with self.assertRaises(ConnectorError):
            self.send()
        self.authority.valid = True
        def send(_):
            try:
                return self.cli.send(self.session, "race", '{"mode":"stall"}', **self.lease())
            except ConnectorError:
                return None
        with ThreadPoolExecutor(2) as pool:
            turns = [t for t in pool.map(send, range(2)) if t]
        self.turns.extend(turns)
        self.assertEqual(len(turns), 1)
        # Lease turnover cannot remove the active turn's exclusion.
        self.authority.generation += 1
        with self.assertRaises(ConnectorError):
            self.send()

    def test_11_other_connector_instance_cannot_bypass_resource_lock(self):
        other = ClaudeConnector(self.gate, command=self.cli.command)
        session = other.start("s2", self.tmp.name, **self.lease())
        self.send(mode="stall")
        with self.assertRaises(ConnectorError):
            other.send(session, "other", "{}", **self.lease())
        with self.assertRaises(ConnectorError):
            other.resume(self.session, "s3", confirmed=True, **self.lease())

    def test_error_result_exit_zero_is_failure_and_permission_denial_preserved(self):
        turn = self.send(mode="error")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "failed")
        self.assertEqual(turn.process.returncode, 0)
        self.assertEqual(events[-1]["data"]["kind"], "error")
        self.assertEqual(events[-1]["data"]["payload"]["permission_denials"], [{"tool_name": "Bash"}])

    def test_malformed_stream_and_native_id_mismatch_fail_closed(self):
        for mode in ("invalid", "oversize", "mismatch"):
            with self.subTest(mode=mode):
                turn = self.send(mode=mode)
                self.output(turn)
                self.assertEqual(turn.state, "unknown")
                self.session = self.cli.resume(self.session, "next-" + mode, confirmed=True, **self.lease())

    def test_stderr_is_drained_without_exposing_diagnostics(self):
        turn = self.send(mode="stderr")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertNotIn("synthetic-private-diagnostic", str(events))

    def test_20_missing_cli_is_unknown_without_retry(self):
        self.cli.command = (str(Path(self.tmp.name, "does-not-exist")),)
        turn = self.send()
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertTrue(turn.stopped)
        with self.assertRaises(ConnectorError):
            self.send()

    def test_11_store_lease_adapter_rejects_other_holder_and_revoked_handle(self):
        from core.store import Store
        with Store(Path(self.tmp.name, "ledger.db")) as store:
            store.create_bot("b", "Bot", {})
            store.create_session("dbs", "b", "claude", "human", self.tmp.name)
            store.register_input_resource("r", "claude", "synthetic-native")
            store.link_session_resource("dbs", "r")
            store.register_principal("owner", "human", "mac_signed")
            gate = LeaseGate(store.lease_status)
            self.assertIs(gate.lock, store._lock)
            cli = ClaudeConnector(gate, command=self.cli.command)
            terminal = store.acquire_lease("r", "owner", "terminal", "2099-01-01T00:00:00Z")
            with self.assertRaises(ConnectorError):
                cli.start("dbs", self.tmp.name, lease_id="window", generation=1, principal="owner")
            lease = {k: terminal[k] for k in ("lease_id", "generation", "principal")}
            session = cli.start("dbs", self.tmp.name, **lease)
            with gate.lock:
                store.release_lease("r", lease["lease_id"], lease["generation"])
            with self.assertRaises(ConnectorError):
                cli.send(session, "revoked", "{}", **lease)


@unittest.skipUnless(os.environ.get("ANPAI_REAL_CLAUDE") == "1", "opt in: ANPAI_REAL_CLAUDE=1 (haiku, 2 calls)")
class RealClaudeTests(unittest.TestCase):
    def test_20_real_stream_and_resume(self):
        # Uses only the owner's existing login and HOME; never reads auth/config.
        with tempfile.TemporaryDirectory() as workdir:
            gate = LeaseGate(LeaseStatus())
            cli = ClaudeConnector(gate, model="claude-haiku-4-5", turn_timeout=90)
            lease = dict(lease_id="window", generation=1, principal="owner")
            session = cli.start("real-test", workdir, **lease)
            marker = "anpai-" + os.urandom(8).hex()
            prompts = [f"Remember {marker}. Reply exactly: 中文🙂 {marker}. Do not use tools.",
                       "What marker did I ask you to remember? Reply only the marker. Do not use tools."]
            for index, prompt in enumerate(prompts):
                turn = cli.send(session, f"real-{index}", prompt, **lease)
                self.assertEqual(turn.wait(100), "succeeded")
                events = list(turn.read(timeout=1))
                text = "".join(e["data"]["chunk"] for e in events if e["type"] == "session.output")
                self.assertIn(marker, text)
                self.assertIsNotNone(session.native_id)


class ClaudeTimingTests(unittest.TestCase):
    def setUp(self):
        from core.connectors import Turn
        self.turn = Turn("turn", Session("session", ".", "resource", "native"))
        self.cli = ClaudeConnector(LeaseGate(None))

    def result(self, **fields):
        self.cli._map(self.turn, {"type": "result", "is_error": False, "duration_api_ms": 24,
                                  "uuid": "main", **fields}, set())

    def test_child_retransmission_and_late_result(self):
        self.result(parent_tool_use_id="subtask", session_id="child", duration_ms=7)
        self.assertFalse(self.turn.result_seen)
        self.result(duration_ms=7210)
        self.result(duration_ms=7210)
        self.turn.state = "succeeded"
        self.result(uuid="late", duration_ms=9000)
        self.assertEqual(self.turn.native_timing.duration_ms, 7210)
        self.assertNotIn("duration", repr(list(self.turn.events.queue)))

    def test_ambiguous_main_receipts_preserve_outcome(self):
        self.result(duration_ms=7100)
        self.result(uuid="second", duration_ms=8100)
        self.assertIsNone(self.turn.native_timing)
        self.assertEqual(self.turn.result_state, "succeeded")

    def test_api_only_failure(self):
        self.result(is_error=True)
        self.assertIsNone(self.turn.native_timing)
        self.assertEqual(self.turn.result_state, "failed")
