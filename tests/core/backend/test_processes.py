import subprocess
import unittest
from unittest.mock import patch

from core.backend.processes import running


IDENTITY = {'pid': 123, 'pgid': 123, 'started_at': 'Tue Nov 10 15:19:38 2026'}


class ProcessIdentityTests(unittest.TestCase):
    @patch('core.backend.processes.subprocess.run', side_effect=subprocess.TimeoutExpired('ps', 2))
    def test_ps_timeout_has_bound_and_is_unknown(self, run):
        self.assertIsNone(running(IDENTITY))
        self.assertEqual(run.call_args.kwargs['timeout'], 2)

    @patch('core.backend.processes.observe', return_value=IDENTITY)
    def test_same_process_group_and_birth_is_alive(self, observe):
        self.assertTrue(running(IDENTITY))
        observe.assert_called_once_with(123)

    @patch('core.backend.processes.observe', return_value=None)
    def test_exited_or_zombie_process_is_not_alive(self, observe):
        self.assertFalse(running(IDENTITY))

    @patch('core.backend.processes.observe')
    def test_reused_pid_or_changed_group_is_not_the_old_process(self, observe):
        for changed in ({**IDENTITY, 'started_at': 'Tue Nov 10 15:19:39 2026'},
                        {**IDENTITY, 'pgid': 456}, {**IDENTITY, 'pid': 456}):
            with self.subTest(changed=changed):
                observe.return_value = changed
                self.assertFalse(running(IDENTITY))

    def test_missing_or_malformed_audit_cannot_confirm_either_way(self):
        for identity in (None, {}, {**IDENTITY, 'pid': '123'}, {**IDENTITY, 'started_at': ''}):
            self.assertIsNone(running(identity))

    @patch('core.backend.processes.observe', side_effect=OSError('ps unavailable'))
    def test_process_query_failure_cannot_confirm_exit(self, observe):
        self.assertIsNone(running(IDENTITY))


if __name__ == '__main__':
    unittest.main()
