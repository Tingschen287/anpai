"""Synthetic native CLI processes must recheck authorization at prompt writes."""
from contextlib import contextmanager
import json
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.connectors import ConnectorError, LeaseGate
from core.connectors.acp import ACPConnector
from core.connectors.claude import ClaudeConnector
from core.connectors.codex import CodexConnector
from core.connectors.grok import GrokConnector, GrokLeaseGate


# A dependency-free process: ACP responds to its handshake; other CLIs read input.
FAKE = r'''
import json, sys
args = sys.argv[1:]
if args and args[-1] == 'acp':
    for line in sys.stdin:
        req = json.loads(line)
        method = req.get('method')
        if method == 'initialize':
            result = {'protocolVersion': 1, 'agentCapabilities': {}}
        elif method == 'session/new':
            result = {'sessionId': 'synthetic', 'configOptions': [{'category': 'model', 'currentValue': 'synthetic'}]}
        elif method == 'session/set_mode':
            result = {}
        else:
            break
        print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': result}), flush=True)
elif '--prompt-file' in args:
    with open(args[args.index('--prompt-file') + 1], 'rb') as stream:
        stream.read()
else:
    sys.stdin.buffer.read()
'''


class Authority:
    def __call__(self, session_id, *, lease_id, generation, principal):
        return {'resource_id': 'resource', 'can_write': True}


class SyntheticGuard:
    def __init__(self, revoked):
        self.revoked = revoked
        self.written = 0

    def expect(self, count):
        self.expected = count

    @contextmanager
    def hold(self):
        if self.revoked.is_set():
            raise ConnectorError('GRAPH_RERUN_NOT_SENT')
        yield

    def wrote(self, count):
        self.written += count


class NativePromptAuthorizationTests(unittest.TestCase):
    def test_revocation_before_actual_prompt_write_blocks_all_native_clis(self):
        for kind in ('claude', 'codex', 'grok', 'acp'):
            with self.subTest(cli=kind), tempfile.TemporaryDirectory() as directory:
                gate = (GrokLeaseGate if kind == 'grok' else LeaseGate)(Authority())
                command = (sys.executable, '-u', '-c', FAKE)
                if kind == 'claude':
                    cli = ClaudeConnector(gate, command=command, turn_timeout=5, cancel_timeout=.3)
                elif kind == 'codex':
                    cli = CodexConnector(gate, command=command, model='synthetic', effort='low', turn_timeout=5, cancel_timeout=.3)
                elif kind == 'grok':
                    cli = GrokConnector(gate, command=command, model='synthetic', turn_timeout=5, cancel_timeout=.3)
                else:
                    cli = ACPConnector(gate, command=command, model='synthetic', turn_timeout=5, cancel_timeout=.3)
                lease = {'lease_id': 'lease', 'generation': 1, 'principal': 'owner'}
                session = cli.start('session', directory, **lease)
                reached, release, revoked = threading.Event(), threading.Event(), threading.Event()
                guard = SyntheticGuard(revoked)
                session._rerun_input_guard = guard
                written = []
                original = gate.write

                def pause_prompt(turn, fd, data, **kwargs):
                    if kwargs.get('check_running'):
                        reached.set()
                        if not release.wait(5):
                            raise RuntimeError('synthetic test gate timed out')
                    count = original(turn, fd, data, **kwargs)
                    if kwargs.get('check_running'):
                        written.append(count)
                    return count

                turn = None
                try:
                    with patch.object(gate, 'write', side_effect=pause_prompt):
                        turn = cli.send(session, 'turn', json.dumps({'synthetic': True}), **lease)
                        self.assertTrue(reached.wait(5), 'prompt write was not reached')
                        revoked.set()  # revocation has completed before the first prompt write
                        release.set()
                        turn.wait(6)
                    self.assertEqual(written, [], 'prompt bytes were written after revocation')
                    self.assertEqual(guard.written, 0)
                finally:
                    release.set()
                    if turn and turn.process and not turn.drained.is_set():
                        cli._kill(turn)
                        turn.wait(5)
