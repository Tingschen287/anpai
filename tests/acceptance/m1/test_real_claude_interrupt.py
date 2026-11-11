"""Opt-in real CLI interrupt probe; use one private call ledger for every run.

ANPAI_M1_REAL_CLAUDE=1 ANPAI_M1_PROBE_PHASE=before|after \
ANPAI_M1_PROBE_CALLS=/private/tmp/<private-ledger> python3.12 \
    tests/acceptance/m1/test_real_claude_interrupt.py

At most six Claude launches, including retries and the post-fix continuation.
"""
import fcntl
import json
import os
from pathlib import Path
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
                'agents', 'skills', 'slash_commands', 'terminal_slash_commands'}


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



def processes():
    output = subprocess.check_output(['ps', '-axo', 'pid=,ppid=,pgid=,comm='], text=True)
    found = {}
    for line in output.splitlines():
        fields = line.strip().split(None, 3)
        if len(fields) != 4:
            continue
        try:
            pid, parent, group = map(int, fields[:3])
        except ValueError:
            continue
        executable = Path(fields[3]).name
        if executable not in ('claude', 'node', 'bash', 'sh', 'zsh', 'sleep'):
            executable = 'other'
        found[pid] = {'pid': pid, 'ppid': parent, 'pgid': group, 'executable': executable}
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
        if count >= 6:
            raise RuntimeError('real Claude call budget exhausted (6)')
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

    def _map(self, turn, raw, streamed):
        self.raw.append({'monotonic': time.monotonic(), 'event': clean(raw)})
        super()._map(turn, raw, streamed)


class ProbeBudgetTests(unittest.TestCase):
    def test_private_ledger_refuses_seventh_start(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'calls.jsonl'
            with patch.dict(os.environ, {'ANPAI_M1_PROBE_CALLS': str(path)}):
                self.assertEqual([reserve('before', 'background') for _ in range(6)], list(range(1, 7)))
                with self.assertRaises(RuntimeError):
                    reserve('before', 'background')
            self.assertEqual(path.stat().st_mode & 0o077, 0)


@unittest.skipUnless(REAL, 'real Claude disabled; set ANPAI_M1_REAL_CLAUDE=1')
class RealClaudeInterruptProbe(unittest.TestCase):
    def probe(self, scenario):
        phase = os.environ.get('ANPAI_M1_PROBE_PHASE')
        if phase not in ('before', 'before2', 'after'):
            self.fail('ANPAI_M1_PROBE_PHASE must be before, before2 or after')
        path = EVIDENCE / f'claude-interrupt-{phase}-{scenario}.json'
        if path.exists():
            self.fail('evidence file exists; do not overwrite a previous observation')
        exe = shutil.which('claude')
        self.assertTrue(exe, 'Claude CLI unavailable')
        auth = dict(lease_id='probe-lease', generation=1, principal='probe')
        gate = LeaseGate(lambda session_id, **kwargs: {'resource_id': 'probe-resource', 'can_write': True})
        cli = ObservedClaude(gate, command=(exe,), model='sonnet', allowed_tools=('Bash',),
                             turn_timeout=150, cancel_timeout=15)
        with tempfile.TemporaryDirectory(prefix='anpai-y-probe-') as tmp:
            session = cli.start('probe', tmp, **auth)
            session.effort = 'low'
            prompt = ('Run `sleep 60` in the background and reply immediately.' if scenario == 'background'
                      else 'Run in foreground: `for i in {1..600}; do echo $i; sleep 0.1; done`')
            call = reserve(phase, scenario)
            turn = cli.send(session, f'probe-{call}', prompt, **auth)
            signal_at = None
            before_processes = []
            problem = None
            try:
                deadline = time.monotonic() + 110
                while time.monotonic() < deadline and not turn.drained.is_set():
                    ready = turn.result_seen if scenario == 'background' else any(
                        item['event'].get('type') == 'assistant' and any(
                            block.get('type') == 'tool_use' and block.get('name') == 'Bash'
                            for block in item['event'].get('message', {}).get('content', []))
                        for item in cli.raw)
                    if ready:
                        break
                    time.sleep(.02)
                else:
                    problem = 'CLI ended or timed out before the trigger'
                if not problem:
                    time.sleep(10 if scenario == 'background' else 2)
                if not problem:
                    before_processes = descendants(turn.process.pid)
                    cli.interrupt(session, **auth)
                    signal_at = turn.cancel_at
                turn.wait(25)
            except Exception as exc:
                problem = type(exc).__name__
            finally:
                if not turn.drained.is_set():
                    cli._kill(turn)
                    turn.wait(10)
                record_exit(call, turn.process.returncode if turn.process else None)
            remaining_table = processes()
            remaining = [p for p in before_processes if p['pid'] in remaining_table
                         and remaining_table[p['pid']]['pgid'] == p['pgid']
                         and remaining_table[p['pid']]['executable'] == p['executable']]
            events = [{'seconds_from_interrupt': round(item['monotonic'] - signal_at, 4) if signal_at else None,
                       'event': item['event']} for item in cli.raw]
            evidence = {'phase': phase, 'scenario': scenario, 'call': call, 'model': 'sonnet',
                        'prompt': prompt, 'signal': 'SIGINT' if signal_at else None,
                        'returncode': turn.process.returncode, 'process_group_stopped': turn.stopped,
                        'seconds_to_drained': round(time.monotonic() - signal_at, 4) if signal_at else None,
                        'connector_turn_state': turn.state, 'connector_session_state': session.state,
                        'problem': problem, 'processes_before_interrupt': before_processes,
                        'observed_processes_remaining': remaining, 'events': events}
            EVIDENCE.mkdir(exist_ok=True)
            path.write_text(json.dumps(clean(evidence), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            self.assertIsNone(problem, evidence)
            if scenario == 'background':
                tools = [item['event'] for item in events if item['event'].get('type') == 'assistant']
                self.assertTrue(any(block.get('type') == 'tool_use' and block.get('name') == 'Bash'
                                    and block.get('input', {}).get('run_in_background') is True
                                    for item in tools for block in item.get('message', {}).get('content', [])),
                                'probe did not produce a background Bash call')
            self.assertTrue(turn.stopped, 'process group not confirmed stopped')
            self.assertFalse(remaining, 'a process observed under the CLI is still alive')
            if phase == 'after':
                self.assertEqual((turn.state, session.state), ('interrupted', 'idle'))
                if scenario == 'background':
                    call2 = reserve(phase, 'continuation')
                    next_turn = cli.send(session, f'probe-{call2}', 'Reply OK.', **auth)
                    try:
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
                    path.write_text(json.dumps(clean(evidence), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
                    self.assertEqual(next_turn.state, 'succeeded')
                    self.assertTrue(next_turn.stopped)

    def test_background_after_first_result(self):
        self.probe('background')

    def test_foreground_long_output(self):
        self.probe('foreground')


if __name__ == '__main__':
    unittest.main(verbosity=2)
