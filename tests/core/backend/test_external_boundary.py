"""Event sessions use the policy directory and cannot become human sessions."""
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from core.backend import ConnectorError
from core.connectors.service import ClaudeCode
from core.connectors.policy import external_directory_identity


class ExternalBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        store = SimpleNamespace(path=self.root / 'ledger.sqlite3', lease_status=Mock(), _lock=threading.RLock())
        self.connector = ClaudeCode(store, self.root / 'workspace', command=('claude', '--dangerously-skip-permissions'),
                                    allowed_tools=('Bash(anpai:*)',))
        (self.root / 'workspace').mkdir()
        self.sid = 'a' * 32
        self.workdir = self.root / 'external' / self.sid
        self.workdir.mkdir(mode=0o700, parents=True)
        self.spec = {'id': self.sid, 'workdir': 'external/' + self.sid, 'origin': 'event',
                     '_external_dir_identity': external_directory_identity(self.workdir)}

    def test_only_new_empty_data_directory_is_accepted(self):
        self.connector.start(self.spec, {})
        self.assertTrue(self.connector.sessions[self.sid].external)
        self.assertEqual(self.connector.sessions[self.sid].workdir, str(self.workdir))
        (self.workdir / 'not-empty').write_text('x')
        with self.assertRaises(ConnectorError):
            self.connector.start(self.spec, {})
        with self.assertRaises(ConnectorError):
            self.connector.start({**self.spec, 'workdir': '../workspace'}, {})

    def test_event_send_cannot_reuse_human_session(self):
        self.connector.start({'id': self.sid, 'workdir': '.'}, {})
        turn = SimpleNamespace(session=self.spec, finish=Mock(), environment=Mock())
        self.connector.send(turn, 'external content')
        turn.environment.assert_not_called()
        turn.finish.assert_called_once_with('failed', {'code': 'EXTERNAL_ORIGIN_MISMATCH'})

    def test_event_directory_must_still_be_empty_at_spawn(self):
        self.connector.start(self.spec, {})
        (self.workdir / 'unexpected').write_text('x')
        turn = SimpleNamespace(session=self.spec, finish=Mock(), environment=Mock())
        self.connector.send(turn, 'external content')
        turn.finish.assert_called_once_with('failed', {'code': 'EXTERNAL_WORKDIR_CHANGED',
                                                       'reason': '隔离目录已改变或不为空，外部会话不启动'})

    def test_event_session_cannot_be_resumed_in_either_direction(self):
        for old, new in ((self.spec, {'id': 'new', 'workdir': '.', 'origin': 'human'}),
                         ({'id': 'old', 'workdir': '.', 'origin': 'human'}, self.spec)):
            with self.assertRaises(ConnectorError):
                self.connector.resume(old, new, {})


if __name__ == '__main__':
    unittest.main()
