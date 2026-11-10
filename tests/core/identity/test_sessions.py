import os
import tempfile
import unittest
from pathlib import Path

from core.identity import SessionIdentities


class SessionIdentityTests(unittest.TestCase):
    def test_issue_record_and_token_survive_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'run' / 'session-identities.json'
            first = SessionIdentities(path)
            token = first.issue('session-1', 'bot-1', 'external')
            self.assertEqual(first.issue('session-1', 'bot-1', 'external'), token)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

            second = SessionIdentities(path)
            self.assertEqual(second.token('session-1'), token)
            self.assertEqual(second.authenticate(token), {
                'principal': 'session:session-1', 'role': 'external',
                'session_id': 'session-1', 'bot_id': 'bot-1'})
            self.assertIsNone(second.authenticate('not-the-token'))

    def test_invalid_or_loose_records_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'identities.json'
            path.write_text('{"version":1,"sessions":{}}', encoding='utf-8')
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                SessionIdentities(path)
            path.chmod(0o600)
            path.write_text('{"version":1,"sessions":[]}', encoding='utf-8')
            with self.assertRaises(ValueError):
                SessionIdentities(path)


if __name__ == '__main__':
    unittest.main()
