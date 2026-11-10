"""Driver regressions (separate from the 20 owner-approved acceptance points)."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from claude_guard import append, run
from driver import Driver, HERE, configure, dump, ps


class DriverChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='m1-check-', dir='/private/tmp')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = configure(self.root, '01', self.root / 'calls.jsonl')
        self.driver = Driver(self.cfg)
        self.addCleanup(lambda: self.driver.control('cleanup'))

    def test_lifecycle_observes_one_writer_and_loopback(self):
        self.driver.launch()
        first = self.driver.owned()
        self.driver.launch()
        self.assertEqual(first, self.driver.owned())
        self.assertEqual(self.driver.control('inspect_service'),
                         {'writer_pids': [first['pid']], 'listeners': ['127.0.0.1']})
        self.driver.stop()
        self.assertIsNone(self.driver.owned())

    def test_restart_rotates_token_preserves_decision(self):
        self.driver.launch()
        d = self.driver.request('POST', '/v1/decisions', {'context': 'persistent', 'options': ['yes', 'no'], 'recommend': 'yes'})
        old = Path(self.cfg['token_file']).read_text()
        self.driver.control('restart_service')
        self.assertNotEqual(Path(self.cfg['token_file']).read_text(), old)
        self.assertIn(d, self.driver.request('GET', '/v1/decisions')['items'])

    def test_sigkill_preserves_committed_ledger(self):
        self.driver.launch()
        d = self.driver.request('POST', '/v1/decisions', {'context': 'crash', 'options': ['a', 'b'], 'recommend': 'a'})
        self.driver.control('crash_service')
        self.assertIsNone(self.driver.owned())
        self.driver.launch()
        self.assertIn(d, self.driver.request('GET', '/v1/decisions')['items'])
        self.assertEqual(self.driver.sql('PRAGMA integrity_check;'), [{'integrity_check': 'ok'}])

    def test_explicit_fake_and_control_without_real_calls(self):
        self.driver.launch()
        status = self.driver.request('GET', '/v1/status')
        self.assertNotIn('test_mode', status)  # public status stays on the contract
        self.assertTrue(self.driver.control('test_status')['test_mode'])
        self.assertIn('fake', [c['id'] for c in status['connectors']])
        self.assertTrue(self.driver.control('fault', scenario='pause_at_message_saved')['test_mode'])
        self.assertEqual(self.driver.control('fault', scenario='clear')['paused'], False)
        self.assertTrue(self.driver.control('wait_recovery_cycle')['reached'])
        self.assertIn('body_ref', self.driver.control('foreign_content_ref'))
        self.assertEqual(self.driver.records(), [])

    def test_unsupported_fault_and_window_steps_fail_explicitly(self):
        for operation, values in [('proof', {}), ('inspect_renderer', {})]:
            with self.subTest(operation=operation):
                with self.assertRaisesRegex(RuntimeError, '待 owner 试用'):
                    self.driver.control(operation, **values)
        self.driver.launch()
        with self.assertRaisesRegex(RuntimeError, '测试控制失败'):
            self.driver.control('fault', scenario='unsupported')

    def test_connector_kill_checks_identity_and_group(self):
        record = {'pid': 123456, 'birth': 'test'}
        good = {'birth': 'test', 'pgid': record['pid'],
                'command': str(Path(__file__).parent / 'claude_guard.py') + ' ' + str(self.root / 'config.json')}
        for info in (good | {'birth': 'reused'}, good | {'pgid': 99}, good | {'command': 'unrelated'}):
            with patch('driver.ps', return_value=info), patch('driver.os.killpg') as kill:
                with self.assertRaises(RuntimeError):
                    self.driver.kill_connector(record)
                kill.assert_not_called()
        with patch('driver.ps', return_value=good), patch('driver.os.killpg') as kill:
            self.assertTrue(self.driver.kill_connector(record))
            kill.assert_called_once()

    def test_budget_serializes_concurrent_starts_and_refuses_eleventh(self):
        path = self.root / 'budget.jsonl'
        def reserve(i):
            try:
                append(path, {'event': 'start', 'i': i}, reserve=True)
                return True
            except RuntimeError:
                return False
        with ThreadPoolExecutor(12) as pool:
            accepted = list(pool.map(reserve, range(12)))
        self.assertEqual(sum(accepted), 10)
        self.assertEqual(len(path.read_text().splitlines()), 10)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_real_guard_refuses_wrong_model_or_non_real_point(self):
        cfg = self.cfg | {'claude': 'unused', 'real_enabled': True}
        for config, model in ((cfg, 'haiku'), (cfg | {'real_enabled': False}, 'sonnet')):
            with self.assertRaises(RuntimeError):
                run(config, ['--model', model, '--session-id', 'test'])
        self.assertEqual(self.driver.records(), [])

    def test_ps_parses_process_under_chinese_locale(self):
        # zh_CN lstart has four fields; without a fixed C locale birth swallows argv[0]
        # and kill_connector's time.strptime raises (09-11 misreported in a Chinese shell).
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: child.poll() is None and (child.kill(), child.wait()))
        with patch.dict(os.environ, {'LC_ALL': 'zh_CN.UTF-8', 'LANG': 'zh_CN.UTF-8'}):
            info = ps(child.pid)
        self.assertIsNotNone(info)
        self.assertLess(abs(time.mktime(time.strptime(info['birth'])) - time.time()), 30)
        self.assertEqual(info['command'], sys.executable + ' -c import time; time.sleep(30)')

    def test_sigkill_connector_process_group_with_synthetic_child(self):
        # Driver regression only: no product connector or real Claude invocation.
        cfg = self.cfg | {'claude': sys.executable, 'real_enabled': True}
        dump(self.root / 'config.json', cfg)
        with tempfile.TemporaryFile() as out:
            child = subprocess.Popen([sys.executable, '-B', str(HERE / 'claude_guard.py'),
                str(self.root / 'config.json'), '-c', 'import time; time.sleep(30)',
                '--model', 'sonnet', '--session-id', 'synthetic-driver-check'],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
            self.addCleanup(lambda: child.poll() is None and child.kill())
            for _ in range(100):
                records = self.driver.connectors()
                if records:
                    break
                time.sleep(.02)
            self.assertEqual(len(records), 1)
            self.assertTrue(self.driver.kill_connector(records[0]))
            self.assertLess(child.wait(timeout=3), 0)
            self.assertIsNone(ps(child.pid))


if __name__ == '__main__':
    unittest.main(verbosity=2)
