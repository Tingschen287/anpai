"""Opt-in real CLI interrupt probe; use one private call ledger for every run.

ANPAI_M1_REAL_CLAUDE=1 ANPAI_M1_PROBE_PHASE=final \
ANPAI_M1_PROBE_CALLS=/private/tmp/<private-ledger> python3.12 \
    tests/acceptance/m1/test_real_claude_interrupt.py

At most eighteen Claude launches in the same ledger, including all earlier runs,
retries and the post-fix continuation. Model defaults to Haiku.
"""
import fcntl
import json
import os
from pathlib import Path
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from core.backend.redact import redact
from core.connectors.claude import ClaudeConnector, LeaseGate

REAL = os.getenv('ANPAI_M1_REAL_CLAUDE') == '1'
EVIDENCE = Path(__file__).parent / 'evidence'
PRIVATE_KEYS = {'email', 'username', 'account', 'organization', 'apiKeySource', 'cwd', 'home',
                'original_cwd', 'memory_paths', 'messaging_socket_path', 'mcp_servers', 'plugins',
                'agents', 'skills', 'slash_commands', 'terminal_slash_commands', 'signature',
                'thinking', 'credential_expires_at', 'rate_limit_info', 'unifiedWindows'}


def clean(value):
    if isinstance(value, dict):
        return {key: '[filtered]' if key in PRIVATE_KEYS or key.lower() in
                {'authorization', 'password', 'passwd', 'secret', 'token', 'access_token', 'refresh_token', 'api_key'}
                else clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean(item) for item in value]
    if isinstance(value, str):
        value = redact(value)
        value = re.sub(r'/(?:Users|private/tmp|var/folders)/[^\s"\'`<>]*', '[local-path]', value)
        return re.sub(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', '[filtered-email]', value)
    return value


def background_result_ready(records):
    calls = set()
    returned = set()
    for item in records:
        event = item['event']
        blocks = event.get('message', {}).get('content', [])
        blocks = [block for block in blocks if isinstance(block, dict)] if isinstance(blocks, list) else []
        if event.get('type') == 'assistant':
            calls.update(block['id'] for block in blocks if block.get('type') == 'tool_use'
                         and block.get('name') == 'Bash' and block.get('id')
                         and block.get('input', {}).get('run_in_background') is True)
        elif event.get('type') == 'user':
            returned.update(block.get('tool_use_id') for block in blocks
                            if block.get('type') == 'tool_result' and block.get('tool_use_id') in calls)
        elif event.get('type') == 'result' and returned:
            return True
    return False



def processes():
    output = subprocess.check_output(['ps', '-axo', 'pid=,ppid=,pgid=,lstart=,comm='],
                                     text=True, env={**os.environ, 'LC_ALL': 'C'})
    found = {}
    for line in output.splitlines():
        fields = line.strip().split(None, 8)
        if len(fields) != 9:
            continue
        try:
            pid, parent, group = map(int, fields[:3])
        except ValueError:
            continue
        executable = Path(fields[8]).name
        if executable not in ('claude', 'node', 'bash', 'sh', 'zsh', 'sleep'):
            executable = 'other'
        found[pid] = {'pid': pid, 'ppid': parent, 'pgid': group,
                      'started': ' '.join(fields[3:8]), 'executable': executable}
    return found


def descendants(pid):
    table = processes()
    selected = {pid}
    while True:
        expanded = selected | {key for key, item in table.items() if item['ppid'] in selected}
        if expanded == selected:
            break
        selected = expanded
    return [table[key] for key in sorted(selected) if key in table]


def reserve(phase, scenario):
    name = os.environ.get('ANPAI_M1_PROBE_CALLS')
    if not name or not Path(name).is_absolute() or Path(name).resolve().is_relative_to(ROOT.resolve()):
        raise RuntimeError('set ANPAI_M1_PROBE_CALLS to one absolute private ledger outside the repo')
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise RuntimeError('call ledger must be an owner-only regular file')
    with os.fdopen(fd, 'a+', encoding='utf-8') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        count = sum(json.loads(line)['event'] == 'start' for line in stream if line.strip())
        if count >= 18:
            raise RuntimeError('real Claude call budget exhausted (18)')
        call = count + 1
        stream.write(json.dumps({'event': 'start', 'call': call, 'phase': phase, 'scenario': scenario}) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    return call


def record_exit(call, code):
    fd = os.open(os.environ['ANPAI_M1_PROBE_CALLS'], os.O_WRONLY | os.O_APPEND)
    with os.fdopen(fd, 'a', encoding='utf-8') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps({'event': 'exit', 'call': call, 'returncode': code}) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


class ObservedClaude(ClaudeConnector):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raw = []
        self.cleanup_actions = []

    def _map(self, turn, raw, streamed):
        self.raw.append({'monotonic': time.monotonic(), 'event': clean(raw)})
        super()._map(turn, raw, streamed)

    def _kill(self, turn):
        self.cleanup_actions.append('kill_root_group')
        return super()._kill(turn)

    def _cleanup_descendants(self, turn):
        self.cleanup_actions.append('cleanup_descendants')
        return super()._cleanup_descendants(turn)


class ProbeBudgetTests(unittest.TestCase):
    def test_private_ledger_refuses_nineteenth_start(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'calls.jsonl'
            with patch.dict(os.environ, {'ANPAI_M1_PROBE_CALLS': str(path)}):
                self.assertEqual([reserve('before', 'background') for _ in range(18)], list(range(1, 19)))
                with self.assertRaises(RuntimeError):
                    reserve('before', 'background')
            self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_evidence_filters_credentials_and_personal_fields(self):
        self.assertEqual(clean({'password': 'secret-value', 'cwd': '/Users/example/work',
                                'detail': 'token=secret-value'}),
                         {'password': '[filtered]', 'cwd': '[filtered]',
                          'detail': 'token=[REDACTED]'})

    def test_continuation_ignores_result_before_its_background_command(self):
        records = [
            {'monotonic': 1, 'event': {'type': 'result'}},
            {'monotonic': 2, 'event': {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 'new-call', 'name': 'Bash', 'input': {'run_in_background': True}}]}}},
            {'monotonic': 3, 'event': {'type': 'result'}},
        ]
        self.assertFalse(background_result_ready(records))
        records.append({'monotonic': 4, 'event': {'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': 'new-call'}]}}})
        records.append({'monotonic': 5, 'event': {'type': 'result'}})
        self.assertTrue(background_result_ready(records))


@unittest.skipUnless(REAL, 'real Claude disabled; set ANPAI_M1_REAL_CLAUDE=1')
class RealClaudeInterruptProbe(unittest.TestCase):
    def probe(self, scenario):
        phase = os.environ.get('ANPAI_M1_PROBE_PHASE')
        if phase not in ('before', 'before2', 'after', 'final', 'final2', 'final3', 'final4'):
            self.fail('unknown ANPAI_M1_PROBE_PHASE')
        path = EVIDENCE / f'claude-interrupt-{phase}-{scenario}.json'
        if path.exists():
            self.fail('evidence file exists; do not overwrite a previous observation')
        exe = shutil.which('claude')
        self.assertTrue(exe, 'Claude CLI unavailable')
        auth = dict(lease_id='probe-lease', generation=1, principal='probe')
        gate = LeaseGate(lambda session_id, **kwargs: {'resource_id': 'probe-resource', 'can_write': True})
        model = os.getenv('ANPAI_M1_PROBE_MODEL', 'haiku')
        cli = ObservedClaude(gate, command=(exe,), model=model, allowed_tools=('Bash',),
                             turn_timeout=150, cancel_timeout=15)
        with tempfile.TemporaryDirectory(prefix='anpai-y-probe-') as tmp:
            session = cli.start('probe', tmp, **auth)
            session.effort = 'low'
            prompt = {'background': 'Run `sleep 60` in the background and reply immediately.',
                      'foreground': 'Run in foreground: `for i in {1..600}; do echo $i; sleep 0.1; done`',
                      'natural': 'Run `sleep 20` in the background and reply immediately.'}[scenario]
            call = reserve(phase, scenario)
            started_at = time.monotonic()
            turn = cli.send(session, f'probe-{call}', prompt, **auth)
            signal_at = None
            trigger_at = None
            before_processes = []
            problem = None
            try:
                deadline = time.monotonic() + 110
                while time.monotonic() < deadline and not turn.drained.is_set():
                    ready = background_result_ready(cli.raw) if scenario in ('background', 'natural') else any(
                        item['event'].get('type') == 'assistant' and any(
                            block.get('type') == 'tool_use' and block.get('name') == 'Bash'
                            for block in item['event'].get('message', {}).get('content', []))
                        for item in cli.raw)
                    if ready:
                        trigger_at = time.monotonic()
                        break
                    time.sleep(.02)
                else:
                    problem = 'CLI ended or timed out before the trigger'
                if not problem and scenario != 'natural':
                    time.sleep(10 if scenario == 'background' else 2)
                if not problem:
                    before_processes = descendants(turn.process.pid)
                    if scenario != 'natural':
                        cli.interrupt(session, **auth)
                        signal_at = turn.cancel_at
                turn.wait(45 if scenario == 'natural' else 25)
            except Exception as exc:
                problem = type(exc).__name__
            finally:
                if not turn.drained.is_set():
                    cli._kill(turn)
                    turn.wait(10)
                record_exit(call, turn.process.returncode if turn.process else None)
            remaining_table = processes()
            remaining = [p for p in before_processes if p['pid'] in remaining_table
                         and remaining_table[p['pid']]['started'] == p['started']]
            events = [{'seconds_from_interrupt': round(item['monotonic'] - signal_at, 4) if signal_at else None,
                       'seconds_from_start': round(item['monotonic'] - started_at, 4),
                       'event': item['event']} for item in cli.raw]
            emitted = []
            while True:
                try:
                    event = turn.events.get_nowait()
                except queue.Empty:
                    break
                if event is not None:
                    emitted.append(clean(event))
            sleeps = [p for p in before_processes if p['executable'] == 'sleep']
            background_calls = [item['monotonic'] for item in cli.raw
                                if item['event'].get('type') == 'assistant'
                                and any(block.get('type') == 'tool_use' and block.get('name') == 'Bash'
                                        and block.get('input', {}).get('run_in_background') is True
                                        for block in item['event'].get('message', {}).get('content', []))]
            evidence = {'phase': phase, 'scenario': scenario, 'call': call, 'model': model,
                        'prompt': prompt, 'signal': 'SIGINT' if signal_at else None,
                        'returncode': turn.process.returncode, 'process_group_stopped': turn.stopped,
                        'seconds_to_drained': round(time.monotonic() - signal_at, 4) if signal_at else None,
                        'seconds_from_start_to_drained': round(time.monotonic() - started_at, 4),
                        'seconds_from_result_to_drained': round(time.monotonic() - trigger_at, 4) if trigger_at else None,
                        'seconds_from_background_call_to_drained': (
                            round(time.monotonic() - background_calls[0], 4) if background_calls else None),
                        'connector_turn_state': turn.state, 'connector_session_state': session.state,
                        'cleanup_actions': list(cli.cleanup_actions),
                        'problem': problem, 'processes_before_interrupt': before_processes,
                        'observed_sleep_processes': sleeps, 'observed_processes_remaining': remaining,
                        'events': events, 'connector_events': emitted}
            EVIDENCE.mkdir(exist_ok=True)
            path.write_text(json.dumps(clean(evidence), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            self.assertIsNone(problem, evidence)
            if scenario in ('background', 'natural'):
                tools = [item['event'] for item in events if item['event'].get('type') == 'assistant']
                self.assertTrue(any(block.get('type') == 'tool_use' and block.get('name') == 'Bash'
                                    and block.get('input', {}).get('run_in_background') is True
                                    for item in tools for block in item.get('message', {}).get('content', [])),
                                'probe did not produce a background Bash call')
                self.assertTrue(sleeps, 'no live background sleep observed before trigger')
            self.assertTrue(turn.stopped, 'process group not confirmed stopped')
            self.assertFalse(remaining, 'a process observed under the CLI is still alive')
            if (phase == 'after' or phase.startswith('final')) and scenario != 'natural':
                self.assertEqual((turn.state, session.state), ('interrupted', 'idle'))
                if scenario == 'foreground':
                    self.assertTrue(any(item['seconds_from_interrupt'] is not None
                                        and item['seconds_from_interrupt'] >= 0
                                        and item['event'].get('type') == 'result'
                                        and item['event'].get('is_error') is True
                                        and item['event'].get('subtype') == 'error_during_execution'
                                        for item in events), 'CLI did not issue a cancellation receipt')
                if scenario == 'background':
                    call2 = reserve(phase, 'continuation')
                    combined = os.getenv('ANPAI_M1_PROBE_COMBINE_NATURAL') == '1'
                    natural_prompt = 'Run `sleep 20` in the background and reply immediately.'
                    next_started = time.monotonic()
                    raw_start, action_start = len(cli.raw), len(cli.cleanup_actions)
                    next_turn = cli.send(session, f'probe-{call2}', natural_prompt if combined else 'Reply OK.', **auth)
                    natural_processes = []
                    try:
                        if combined:
                            deadline = time.monotonic() + 75
                            natural_ready = False
                            while not next_turn.drained.is_set() and time.monotonic() < deadline:
                                natural_ready = background_result_ready(cli.raw[raw_start:])
                                if natural_ready:
                                    break
                                time.sleep(.02)
                            if natural_ready:
                                natural_processes = descendants(next_turn.process.pid)
                        next_turn.wait(90)
                    finally:
                        if not next_turn.drained.is_set():
                            cli._kill(next_turn)
                            next_turn.wait(10)
                        record_exit(call2, next_turn.process.returncode if next_turn.process else None)
                    evidence['continuation'] = {'call': call2, 'state': next_turn.state,
                                                'session_state': session.state,
                                                'returncode': next_turn.process.returncode,
                                                'process_group_stopped': next_turn.stopped}
                    if combined:
                        natural_raw = cli.raw[raw_start:]
                        background_events = [item for item in natural_raw
                            if item['event'].get('type') == 'assistant' and any(
                                block.get('type') == 'tool_use' and block.get('name') == 'Bash'
                                and block.get('input', {}).get('run_in_background') is True
                                for block in item['event'].get('message', {}).get('content', []))]
                        natural_sleeps = [item for item in natural_processes if item['executable'] == 'sleep']
                        table = processes()
                        natural_remaining = [item for item in natural_processes if item['pid'] in table
                                             and table[item['pid']]['started'] == item['started']]
                        evidence['continuation'].update(
                            scenario='natural', prompt=natural_prompt, signal=None,
                            observed_sleep_processes=natural_sleeps, observed_processes_remaining=natural_remaining,
                            cleanup_actions=cli.cleanup_actions[action_start:],
                            seconds_from_background_call_to_drained=(round(time.monotonic() - background_events[0]['monotonic'], 4)
                                                                     if background_events else None),
                            events=[{'seconds_from_start': round(item['monotonic'] - next_started, 4),
                                     'event': item['event']} for item in natural_raw])
                    path.write_text(json.dumps(clean(evidence), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
                    self.assertEqual(next_turn.state, 'succeeded')
                    self.assertTrue(next_turn.stopped)
                    if combined:
                        self.assertTrue(background_events, 'continuation did not start background Bash')
                        self.assertTrue(natural_sleeps, 'continuation did not observe a live sleep')
                        self.assertFalse(natural_remaining)
                        self.assertEqual(cli.cleanup_actions[action_start:], [], 'natural completion triggered cleanup')
                        self.assertEqual(next_turn.process.returncode, 0)
                        self.assertGreaterEqual(evidence['continuation']['seconds_from_background_call_to_drained'], 19)
            if scenario == 'natural':
                self.assertIsNone(signal_at)
                self.assertEqual((turn.state, session.state), ('succeeded', 'idle'))
                self.assertEqual(turn.process.returncode, 0)
                self.assertEqual(evidence['cleanup_actions'], [], 'natural completion triggered cleanup')
                self.assertGreaterEqual(evidence['seconds_from_background_call_to_drained'], 19,
                                        '20-second sleep ended too early to demonstrate natural completion')

    def test_background_after_first_result(self):
        self.probe('background')

    def test_foreground_long_output(self):
        self.probe('foreground')

    def test_background_natural_completion(self):
        self.probe('natural')


if __name__ == '__main__':
    unittest.main(verbosity=2)
