"""Frame log wiring for the windowed run (plan-part2 动0). Never starts an App or a service.

Run explicitly: python3.12 tests/ui/frame_checks.py. Smoke runs it through tests/checks/test_ui_frame_checks.py.
"""
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import harness

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
METER = ROOT / 'mac/Sources/AnpaiShell/FrameMeter.swift'
LOG = HERE / 'results' / 'LAST-FRAMES.jsonl'


def app_env(ambient):
    """The App's environment for a run started with `ambient` set around it."""
    with tempfile.TemporaryDirectory(prefix='afl-', dir='/private/tmp') as tmp, patch.dict(os.environ, ambient):
        service = harness.Service(tmp, '/unused/Anpai.app')
        try:
            return service.app_env()
        finally:
            service.close()


class FrameLogTests(unittest.TestCase):
    def test_the_windowed_run_turns_the_frame_meter_on(self):
        env = app_env({})
        self.assertEqual(env['ANPAI_TEST_MODE'], '1')
        self.assertEqual(env['ANPAI_FRAME_LOG'], str(LOG))
        self.assertTrue(Path(env['ANPAI_FRAME_LOG']).is_absolute())
        self.assertEqual(LOG.parent, harness.HERE / 'results')

    def test_ambient_settings_never_reach_the_app(self):
        env = app_env({'ANPAI_FRAME_LOG': '/elsewhere/frames.jsonl', 'ANPAI_UITEST': '1'})
        self.assertEqual(env['ANPAI_FRAME_LOG'], str(LOG))
        self.assertNotIn('ANPAI_UITEST', env)
        with patch.dict(os.environ, {'ANPAI_FRAME_LOG': '/elsewhere/frames.jsonl', 'SAFE_KEY': 'ok'}, clear=True):
            self.assertEqual(harness.clean_env(), {'SAFE_KEY': 'ok'})

    def test_the_meter_reads_exactly_the_names_the_run_gives(self):
        source = METER.read_text(encoding='utf-8')
        names = set(re.findall(r'"(ANPAI_[A-Z_]+)"', source))
        self.assertEqual(names, {'ANPAI_TEST_MODE', 'ANPAI_FRAME_LOG'})
        self.assertIn('environment["ANPAI_TEST_MODE"] == "1"', source)
        self.assertLessEqual(names, set(app_env({})))

    def test_the_log_stays_out_of_commits(self):
        rules = (HERE / '.gitignore').read_text(encoding='utf-8').split()
        self.assertIn('/results/*', rules)
        self.assertNotIn('!/results/' + LOG.name, rules)


if __name__ == '__main__':
    unittest.main(verbosity=2)
