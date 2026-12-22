"""Known CLI input race: a lease can expire after spawn and before stdin is written."""
import json
import os
from pathlib import Path
import selectors
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.connectors import ClaudeConnector, ConnectorError, LeaseGate, Turn
from core.connectors.acp import ACPConnector
from core.connectors.codex import CodexConnector
from core.connectors.grok import GrokConnector
from tests.core.connectors.test_acp_opencode import opencode_connector


PIPE_FAKE = r'''
import sys
from pathlib import Path
if sys.stdin.read().strip():
    Path('delivered').touch()
'''

ACP_FAKE = r'''
import json, sys, threading, time
from pathlib import Path
def finish_when_requested():
    while not Path('finish').exists():
        time.sleep(.01)
    print(json.dumps({'jsonrpc': '2.0', 'id': 4, 'result': {'stopReason': 'end_turn'}}), flush=True)
    Path('finished').touch()
for line in sys.stdin:
    req = json.loads(line)
    method = req.get('method')
    if method == 'initialize':
        result = {'protocolVersion': 1, 'agentCapabilities': {'loadSession': True}}
    elif method == 'session/new':
        result = {'sessionId': 'native', 'configOptions': [{'id': 'model', 'currentValue': 'test-model'}]}
    elif method == 'session/set_mode':
        result = {}
    elif method == 'session/prompt':
        Path('delivered').touch()
        threading.Thread(target=finish_when_requested, daemon=True).start()
        continue
    elif method == 'session/cancel':
        Path('cancelled').touch()
        if Path('accept-cancel').exists():
            print(json.dumps({'jsonrpc': '2.0', 'id': 4, 'result': {'stopReason': 'cancelled'}}), flush=True)
        continue
    else:
        continue
    print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': result}), flush=True)
'''

GROK_FAKE = r'''
import sys
from pathlib import Path
path = sys.argv[sys.argv.index('--prompt-file') + 1]
if Path(path).read_text():
    Path('delivered').touch()
'''


class LeaseWriteTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('CI', None)

    def wait_prompt(self, turn):
        deadline = time.monotonic() + 5
        while not turn.prompt_sent and time.monotonic() < deadline:
            threading.Event().wait(.001)
        self.assertTrue(turn.prompt_sent)

    def test_acp_unsent_cancel_rejected_then_natural_result_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority = {'generation': 1}

            def status(_sid, *, lease_id, generation, principal):
                return {'resource_id': 'r', 'can_write': lease_id == 'window'
                        and generation == authority['generation'] and principal == 'owner'}

            gate = LeaseGate(status)
            cli = ACPConnector(gate, command=(sys.executable, '-u', '-c', ACP_FAKE),
                               model='test-model', turn_timeout=5)
            lease = dict(lease_id='window', generation=1, principal='owner')
            session = cli.start('s', tmp, **lease)
            selected, resume, ready = threading.Event(), threading.Event(), threading.Event()
            write = gate.write

            def pause(turn, fd, data, **kwargs):
                if kwargs.get('check_running'):
                    result = write(turn, fd, data, **kwargs)
                    ready.set()
                    return result
                if kwargs.get('handle'):
                    selected.set()
                    if not resume.wait(5):
                        raise TimeoutError('cancel boundary was not released')
                return write(turn, fd, data, **kwargs)

            with patch.object(gate, 'write', side_effect=pause):
                turn = cli.send(session, 'turn', 'input', **lease)
                try:
                    self.assertTrue(ready.wait(5))
                    self.wait_prompt(turn)
                    cli.interrupt(session, **lease)
                    self.assertTrue(selected.wait(5))
                    authority['generation'] = 2
                    Path(tmp, 'finish').touch()  # CLI completes before cancel can be sent.
                finally:
                    resume.set()
                try:
                    self.assertEqual(turn.wait(5), 'succeeded')
                finally:
                    if not turn.drained.is_set():
                        cli._kill(turn)
                        turn.wait(5)
            errors = [e['data']['payload'] for e in turn.read(timeout=1)
                      if e['data'].get('kind') == 'error']
            self.assertIn({'code': 'INTERRUPT_NOT_DISPATCHED', 'reason': 'CONFLICT'}, errors)
            self.assertFalse(Path(tmp, 'cancelled').exists())

    def test_acp_partial_cancel_then_fence_loss_remains_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority = {'generation': 1}

            def status(_sid, *, lease_id, generation, principal):
                return {'resource_id': 'r', 'can_write': lease_id == 'window'
                        and generation == authority['generation'] and principal == 'owner'}

            gate = LeaseGate(status)
            cli = ACPConnector(gate, command=(sys.executable, '-u', '-c', ACP_FAKE),
                               model='test-model', turn_timeout=5)
            lease = dict(lease_id='window', generation=1, principal='owner')
            session = cli.start('s', tmp, **lease)
            ready, write = threading.Event(), gate.write

            def partial(turn, fd, data, **kwargs):
                if kwargs.get('check_running'):
                    result = write(turn, fd, data, **kwargs)
                    ready.set()
                    return result
                if kwargs.get('handle') and authority['generation'] == 1:
                    result = write(turn, fd, data[:5], **kwargs)
                    authority['generation'] = 2
                    return result
                return write(turn, fd, data, **kwargs)

            with patch.object(gate, 'write', side_effect=partial):
                turn = cli.send(session, 'turn', 'input', **lease)
                try:
                    self.assertTrue(ready.wait(5))
                    self.wait_prompt(turn)
                    cli.interrupt(session, **lease)
                    self.assertEqual(turn.wait(5), 'unknown')
                finally:
                    if not turn.drained.is_set():
                        cli._kill(turn)
                        turn.wait(5)
            self.assertFalse(Path(tmp, 'cancelled').exists())

    def test_acp_unsent_cancel_can_retry_with_replacement_fence(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority = {'generation': 1}

            def status(_sid, *, lease_id, generation, principal):
                return {'resource_id': 'r', 'can_write': lease_id == 'window'
                        and generation == authority['generation'] and principal == 'owner'}

            gate = LeaseGate(status)
            cli = ACPConnector(gate, command=(sys.executable, '-u', '-c', ACP_FAKE),
                               model='test-model', turn_timeout=5)
            lease = dict(lease_id='window', generation=1, principal='owner')
            session = cli.start('s', tmp, **lease)
            selected, resume, write = threading.Event(), threading.Event(), gate.write

            def pause(turn, fd, data, **kwargs):
                if kwargs.get('handle') and not selected.is_set():
                    selected.set()
                    if not resume.wait(5):
                        raise TimeoutError('cancel boundary was not released')
                return write(turn, fd, data, **kwargs)

            with patch.object(gate, 'write', side_effect=pause):
                turn = cli.send(session, 'turn', 'input', **lease)
                try:
                    self.wait_prompt(turn)
                    cli.interrupt(session, **lease)
                    self.assertTrue(selected.wait(5))
                    authority['generation'] = 2
                    resume.set()
                    deadline = time.monotonic() + 5
                    while turn.cancel_at is not None and time.monotonic() < deadline:
                        time.sleep(.001)
                    self.assertIsNone(turn.cancel_at)
                    self.assertEqual(turn.state, 'running')
                    with self.assertRaises(ConnectorError):
                        cli.interrupt(session, **lease)
                    Path(tmp, 'accept-cancel').touch()
                    cli.interrupt(session, **{**lease, 'generation': 2})
                    self.assertEqual(turn.wait(5), 'interrupted')
                finally:
                    resume.set()
                    if not turn.drained.is_set():
                        cli._kill(turn)
                        turn.wait(5)
            self.assertTrue(Path(tmp, 'cancelled').exists())

    def test_acp_natural_receipt_before_queued_cancel_is_not_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = LeaseGate(lambda _sid, **_kw: {'resource_id': 'r', 'can_write': True})
            cli = ACPConnector(gate, command=(sys.executable, '-u', '-c', ACP_FAKE),
                               model='test-model', turn_timeout=5)
            lease = dict(lease_id='window', generation=1, principal='owner')
            session = cli.start('s', tmp, **lease)
            queue_cancel = cli._queue
            selector_factory = selectors.DefaultSelector

            class ReadFirst:
                def __init__(self):
                    self.inner = selector_factory()
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    return self.inner.__exit__(*args)
                def __getattr__(self, name):
                    return getattr(self.inner, name)
                def select(self, timeout):
                    return sorted(self.inner.select(timeout), key=lambda pair: not (pair[1] & selectors.EVENT_READ))

            def queue_after_result(turn, message, **kwargs):
                if message.get('method') == 'session/cancel':
                    Path(tmp, 'finish').touch()
                    deadline = time.monotonic() + 5
                    while not Path(tmp, 'finished').exists() and time.monotonic() < deadline:
                        time.sleep(.001)
                return queue_cancel(turn, message, **kwargs)

            with patch.object(cli, '_queue', side_effect=queue_after_result), \
                    patch('core.connectors.acp.selectors.DefaultSelector', ReadFirst):
                turn = cli.send(session, 'turn', 'input', **lease)
                try:
                    self.wait_prompt(turn)
                    cli.interrupt(session, **lease)
                    self.assertEqual(turn.wait(5), 'succeeded')
                finally:
                    if not turn.drained.is_set():
                        cli._kill(turn)
                        turn.wait(5)
            errors = [e['data']['payload'] for e in turn.read(timeout=1)
                      if e['data'].get('kind') == 'error']
            self.assertIn({'code': 'INTERRUPT_NOT_DISPATCHED', 'reason': 'CONFLICT'}, errors)
            self.assertFalse(Path(tmp, 'cancelled').exists())

    def test_expiry_before_stdin_write_must_prevent_delivery(self):
        selected, resume = threading.Event(), threading.Event()
        real_selector = selectors.DefaultSelector
        clock = [0]

        class PausingSelector:
            def __init__(self):
                self.inner, self.paused = real_selector(), False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self.inner.__exit__(*args)

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def select(self, timeout):
                ready = self.inner.select(timeout)
                if not self.paused and any(mask & selectors.EVENT_WRITE for _, mask in ready):
                    self.paused = True
                    selected.set()
                    if not resume.wait(5):
                        raise TimeoutError('test did not release the stdin boundary')
                return ready

        def status(_sid, *, lease_id, generation, principal):
            return {'resource_id': 'r', 'can_write': clock[0] < 30 and lease_id == 'window'
                    and generation == 1 and principal == 'owner'}

        with tempfile.TemporaryDirectory() as tmp:
            gate = LeaseGate(status)
            cli = ClaudeConnector(gate, command=(sys.executable, str(Path(__file__).with_name('fake_cli.py'))),
                                  turn_timeout=3)
            session = cli.start('s', tmp, lease_id='window', generation=1, principal='owner')
            with patch('core.connectors.claude.selectors.DefaultSelector', PausingSelector):
                turn = cli.send(session, 't', json.dumps({'remember': 'must not arrive'}),
                                lease_id='window', generation=1, principal='owner')
                try:
                    self.assertTrue(selected.wait(5), 'stdin write boundary was not reached')
                    clock[0] = 30
                finally:
                    resume.set()
                try:
                    turn.wait(5)
                finally:
                    if not turn.drained.is_set():
                        cli._kill(turn)
                        turn.wait(5)
            self.assertFalse(Path(tmp, 'fake-calls.jsonl').exists(), 'expired input reached the CLI')

    def test_image_check_under_lease_does_not_bypass_retry_or_partial_write_fences(self):
        from unittest.mock import MagicMock
        from core.connectors import Session, Turn

        status = dict(resource_id='r', can_write=True)
        gate = LeaseGate(lambda *args, **kwargs: status)
        turn = Turn('t', Session('s', '.', 'r'), lease_id='l', generation=1, principal='owner')
        turn.images = MagicMock()
        turn._rerun_input_guard = guard = MagicMock()
        with patch('os.write', return_value=2) as write:
            guard.hold.return_value.__enter__.side_effect = ConnectorError('GRAPH_RERUN_NOT_SENT')
            with self.assertRaisesRegex(ConnectorError, 'GRAPH_RERUN_NOT_SENT'):
                gate.write(turn, 9, b'data', check_running=True)
            turn.images.check.assert_not_called()
            guard.hold.return_value.__enter__.side_effect = None
            turn.images.check.side_effect = ConnectorError('IMAGES_NOT_DELIVERED')
            with self.assertRaisesRegex(ConnectorError, 'IMAGES_NOT_DELIVERED'):
                gate.write(turn, 9, b'data', check_running=True)
            write.assert_not_called()
            turn.images.check.side_effect = None
            self.assertEqual(gate.write(turn, 9, b'data', check_running=True), 2)
            guard.wrote.assert_called_once_with(2)
            status['can_write'] = False
            with self.assertRaisesRegex(ConnectorError, 'LEASE_REVOKED'):
                gate.write(turn, 9, b'ta', check_running=True)
            write.assert_called_once_with(9, b'data')

    def test_every_connector_rechecks_at_actual_input_boundary(self):
        """A fake clock or changed identity/fence cannot slip past a paused write."""
        for name in ('claude', 'codex', 'acp', 'grok', 'opencode'):
            for change in ('expiry', 'generation', 'principal', 'resource'):
                with self.subTest(connector=name, change=change), tempfile.TemporaryDirectory() as tmp:
                    authority = {'time': 0, 'generation': 1, 'principal': 'owner', 'resource': 'r'}

                    def status(_sid, *, lease_id, generation, principal):
                        return {'resource_id': authority['resource'], 'can_write': authority['time'] < 30
                                and lease_id == 'window' and generation == authority['generation']
                                and principal == authority['principal']}

                    gate = LeaseGate(status)
                    options = {'command': (sys.executable, '-u', '-c', PIPE_FAKE), 'turn_timeout': 4}
                    if name == 'claude':
                        cli = ClaudeConnector(gate, **options)
                    elif name == 'codex':
                        cli = CodexConnector(gate, model='test-model', effort='low', **options)
                    elif name == 'acp':
                        options['command'] = (sys.executable, '-u', '-c', ACP_FAKE)
                        cli = ACPConnector(gate, model='test-model', **options)
                    elif name == 'opencode':
                        cli = opencode_connector(gate, turn_timeout=4)
                    else:
                        options['command'] = (sys.executable, '-u', '-c', GROK_FAKE)
                        cli = GrokConnector(gate, model='test-model', **options)
                    lease = dict(lease_id='window', generation=1, principal='owner')
                    session = cli.start('s', tmp, **lease)
                    selected, resume = threading.Event(), threading.Event()
                    write = gate.write

                    def pause(turn, fd, data, **kwargs):
                        if kwargs.get('check_running') and not selected.is_set():
                            selected.set()
                            if not resume.wait(5):
                                raise TimeoutError('input boundary was not released')
                        return write(turn, fd, data, **kwargs)

                    with patch.object(gate, 'write', side_effect=pause):
                        turn = cli.send(session, 'turn', 'protected input', **lease)
                        try:
                            self.assertTrue(selected.wait(5), 'actual input boundary was not reached')
                            with gate.lock:
                                authority[{'expiry': 'time', 'generation': 'generation',
                                           'principal': 'principal', 'resource': 'resource'}[change]] = {
                                               'expiry': 30, 'generation': 2,
                                               'principal': 'other', 'resource': 'other-resource'}[change]
                        finally:
                            resume.set()
                        try:
                            self.assertEqual(turn.wait(5), 'unknown')
                        finally:
                            if not turn.drained.is_set():
                                cli._kill(turn)
                                turn.wait(5)
                    events = list(turn.read(timeout=1))
                    errors = [event['data']['payload'].get('code') for event in events
                              if event['data'].get('kind') == 'error']
                    self.assertIn('LEASE_REVOKED', errors)
                    self.assertFalse(Path(tmp, 'delivered').exists())

    def test_acp_cancel_is_checked_when_the_cancel_frame_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = [0]

            def status(_sid, *, lease_id, generation, principal):
                return {'resource_id': 'r', 'can_write': clock[0] < 30 and lease_id == 'window'
                        and generation == 1 and principal == 'owner'}

            gate = LeaseGate(status)
            cli = ACPConnector(gate, command=(sys.executable, '-u', '-c', ACP_FAKE),
                               model='test-model', turn_timeout=5)
            lease = dict(lease_id='window', generation=1, principal='owner')
            session = cli.start('s', tmp, **lease)
            selected, resume, ready = threading.Event(), threading.Event(), threading.Event()
            write = gate.write

            def pause(turn, fd, data, **kwargs):
                if b'session/prompt' in data:
                    result = write(turn, fd, data, **kwargs)
                    ready.set()
                    return result
                if b'session/cancel' in data:
                    selected.set()
                    if not resume.wait(5):
                        raise TimeoutError('cancel boundary was not released')
                return write(turn, fd, data, **kwargs)

            with patch.object(gate, 'write', side_effect=pause):
                turn = cli.send(session, 'turn', 'input', **lease)
                try:
                    self.assertTrue(ready.wait(5))
                    self.wait_prompt(turn)
                    cli.interrupt(session, **lease)
                    self.assertTrue(selected.wait(5))
                    with gate.lock:
                        clock[0] = 30
                finally:
                    resume.set()
                Path(tmp, 'finish').touch()
                self.assertEqual(turn.wait(5), 'succeeded')
            errors = [e['data']['payload'].get('code') for e in turn.read(timeout=1)
                      if e['data'].get('kind') == 'error']
            self.assertIn('INTERRUPT_NOT_DISPATCHED', errors)
            self.assertFalse(Path(tmp, 'cancelled').exists())

    def test_partial_input_is_checked_again_before_the_next_chunk(self):
        for name in ('claude', 'acp', 'grok', 'opencode'):
            with self.subTest(connector=name), tempfile.TemporaryDirectory() as tmp:
                clock, chunks = [0], [0]

                def status(_sid, *, lease_id, generation, principal):
                    return {'resource_id': 'r', 'can_write': clock[0] < 30 and lease_id == 'window'
                            and generation == 1 and principal == 'owner'}

                gate = LeaseGate(status)
                if name == 'opencode':
                    cli = opencode_connector(gate, turn_timeout=5)
                else:
                    driver, fixture, model = {
                        'claude': (ClaudeConnector, PIPE_FAKE, None),
                        'acp': (ACPConnector, ACP_FAKE, 'test-model'),
                        'grok': (GrokConnector, GROK_FAKE, 'test-model'),
                    }[name]
                    cli = driver(gate, command=(sys.executable, '-u', '-c', fixture), model=model, turn_timeout=5)
                lease = dict(lease_id='window', generation=1, principal='owner')
                session = cli.start('s', tmp, **lease)
                selected, resume = threading.Event(), threading.Event()
                write = gate.write

                def partial(turn, fd, data, **kwargs):
                    if kwargs.get('check_running'):
                        chunks[0] += 1
                        if chunks[0] == 1:
                            return write(turn, fd, data[:5], **kwargs)
                        selected.set()
                        if not resume.wait(5):
                            raise TimeoutError('partial input boundary was not released')
                    return write(turn, fd, data, **kwargs)

                with patch.object(gate, 'write', side_effect=partial):
                    turn = cli.send(session, 'turn', 'input which must remain incomplete', **lease)
                    try:
                        self.assertTrue(selected.wait(5))
                        with gate.lock:
                            clock[0] = 30
                    finally:
                        resume.set()
                    self.assertEqual(turn.wait(5), 'unknown')
                errors = [e['data']['payload'].get('code') for e in turn.read(timeout=1)
                          if e['data'].get('kind') == 'error']
                self.assertIn('LEASE_REVOKED', errors)
                self.assertFalse(Path(tmp, 'delivered').exists())

    def test_grok_partial_fifo_waits_for_unconfirmed_process_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            valid, chunks = [True], [0]
            def status(_sid, **_):
                return {'resource_id': 'r', 'can_write': valid[0]}
            gate = LeaseGate(status)
            cli = GrokConnector(gate, command=(sys.executable, '-u', '-c', GROK_FAKE),
                                model='test-model', turn_timeout=5)
            lease = dict(lease_id='window', generation=1, principal='owner')
            session = cli.start('s', tmp, **lease)
            selected, resume, write = threading.Event(), threading.Event(), gate.write
            prompts, create = [], cli._write_prompt

            def capture(text):
                prompt = create(text)
                prompts.append(prompt)
                return prompt

            def partial(turn, fd, data, **kwargs):
                if kwargs.get('check_running'):
                    chunks[0] += 1
                    if chunks[0] == 1:
                        return write(turn, fd, data[:5], **kwargs)
                    selected.set()
                    if not resume.wait(5):
                        raise TimeoutError('partial input boundary was not released')
                return write(turn, fd, data, **kwargs)

            with patch.object(gate, 'write', side_effect=partial), \
                 patch.object(cli, '_write_prompt', side_effect=capture), \
                 patch.object(cli, '_kill', side_effect=PermissionError('synthetic')):
                turn = cli.send(session, 'turn', 'input which must remain incomplete', **lease)
                try:
                    self.assertTrue(selected.wait(5))
                    with gate.lock:
                        valid[0] = False
                    resume.set()
                    self.assertEqual(turn.wait(5), 'unknown')
                    self.assertIsNone(turn.process.poll())
                    self.assertFalse(Path(tmp, 'delivered').exists())
                    self.assertIsNotNone(prompts[0].fd)
                    os.fstat(prompts[0].fd)
                finally:
                    resume.set()
                    if turn.process.poll() is None:
                        turn.process.kill()
                    turn.process.wait(timeout=3)
            deadline = time.monotonic() + 3
            while prompts[0].fd is not None and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertIsNone(prompts[0].fd)
            self.assertFalse(Path(tmp, 'delivered').exists())

    def test_signal_interrupt_rechecks_after_acceptance(self):
        for name in ('claude', 'codex', 'grok'):
            with self.subTest(connector=name), tempfile.TemporaryDirectory() as tmp:
                checks = [0]

                def status(_sid, *, lease_id, generation, principal):
                    checks[0] += 1
                    return {'resource_id': 'r', 'can_write': checks[0] <= 2}

                gate = LeaseGate(status)
                if name == 'claude':
                    cli = ClaudeConnector(gate)
                elif name == 'codex':
                    cli = CodexConnector(gate, model='test-model', effort='low')
                else:
                    cli = GrokConnector(gate, model='test-model')
                lease = dict(lease_id='window', generation=1, principal='owner')
                session = cli.start('s', tmp, **lease)
                session.turn = Turn('turn', session, process=SimpleNamespace(pid=12345))
                with patch('os.killpg') as signal_process:
                    with self.assertRaises(ConnectorError):
                        cli.interrupt(session, **lease)
                signal_process.assert_not_called()
                self.assertIsNone(session.turn.cancel_at)
                self.assertEqual(session.turn.state, 'running')
