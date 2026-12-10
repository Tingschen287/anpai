"""Runs tests/ui/frame_checks.py on every smoke run.

In its own process: the UI test's modules have generic names (fixture, run, harness) that must not land
on this suite's import path.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECKS = ROOT / "tests" / "ui" / "frame_checks.py"


class UIFrameChecksTests(unittest.TestCase):
    def test_frame_log_wiring(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ANPAI_")}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        result = subprocess.run([sys.executable, "-B", str(CHECKS)], cwd=ROOT, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout[-4000:])
        self.assertRegex(result.stdout, r"Ran [1-9]\d* tests?")


if __name__ == "__main__":
    unittest.main()
