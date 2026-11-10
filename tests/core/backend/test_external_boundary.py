"""External events may not reach an unsandboxed CLI, even after recovery."""
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.backend import ConnectorError
from core.connectors.service import ClaudeCode


class ExternalBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        store = SimpleNamespace(lease_status=Mock(), _lock=threading.RLock())
        self.connector = ClaudeCode(store, self.tmp.name, command=('claude',),
                                    allowed_tools=('Bash(anpai:*)',))
        self.spec = {'id': 's', 'workdir': '.', 'origin': 'event'}

    def test_external_session_never_prepares_the_inherited_environment_cli(self):
        with patch('core.connectors.claude.subprocess.Popen') as spawn:
            with self.assertRaises(ConnectorError):
                self.connector.start(self.spec, {})
        self.assertNotIn('s', self.connector.sessions)
        spawn.assert_not_called()

    def test_event_send_cannot_start_even_if_session_was_prepared_without_origin(self):
        self.connector.start({'id': 's', 'workdir': '.'}, {})
        turn = SimpleNamespace(session=self.spec, finish=Mock(), environment=Mock())
        with patch.dict(os.environ, {'DINGTALK_ACCESS_TOKEN': 'synthetic-secret'}), \
                patch('core.connectors.claude.subprocess.Popen') as spawn:
            self.connector.send(turn, 'external content')
        spawn.assert_not_called()
        turn.environment.assert_not_called()
        turn.finish.assert_called_once_with('failed', {'code': 'EXTERNAL_ISOLATION_UNAVAILABLE'})

    def test_owner_resume_cannot_downgrade_an_event_session(self):
        with self.assertRaises(ConnectorError):
            self.connector.resume(self.spec, {'id': 'new', 'workdir': '.', 'origin': 'human'}, {})
        self.assertNotIn('new', self.connector.sessions)


if __name__ == '__main__':
    unittest.main()
