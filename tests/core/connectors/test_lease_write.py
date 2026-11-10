"""Known CLI input race: a lease can expire after spawn and before stdin is written."""
import json
from pathlib import Path
import selectors
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.connectors import ClaudeConnector, LeaseGate


class LeaseWriteTests(unittest.TestCase):
    @unittest.expectedFailure  # The connector must recheck under the lease lock before each stdin write.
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

        def status(_sid, *, lease_id, generation):
            return {'resource_id': 'r', 'can_write': clock[0] < 30 and lease_id == 'window' and generation == 1}

        with tempfile.TemporaryDirectory() as tmp:
            gate = LeaseGate(status)
            cli = ClaudeConnector(gate, command=(sys.executable, str(Path(__file__).with_name('fake_cli.py'))),
                                  turn_timeout=3)
            session = cli.start('s', tmp, lease_id='window', generation=1)
            with patch('core.connectors.claude.selectors.DefaultSelector', PausingSelector):
                turn = cli.send(session, 't', json.dumps({'remember': 'must not arrive'}),
                                lease_id='window', generation=1)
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
