"""A supervisor's `system/init` tools are compared with its allowlist and only logged.

The check never blocks a launch, retries, or changes the arguments. These tests drive `_map` with a
synthetic `system/init` and read the service logger, so no CLI and no model run here.
"""
from pathlib import Path
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.connectors._supervisor_launch import SUPERVISOR_ALLOWED
from core.connectors.claude import ClaudeConnector, Session, Turn
from core.connectors.evidence import EvidenceClaudeConnector

LOGGER = 'core.connectors.evidence'
ALLOWED = list(SUPERVISOR_ALLOWED)
ROOT = Path(__file__).resolve().parents[3]
DEFAULT_LOG_PROBE = '''
from types import SimpleNamespace
from unittest.mock import patch
from core.connectors.claude import ClaudeConnector, Session, Turn
from core.connectors.evidence import EvidenceClaudeConnector

def turn():
    return Turn("t", Session("s", "/tmp", None, restricted=True))

connector = EvidenceClaudeConnector(SimpleNamespace())
connector._map(turn(), {"type": "system", "subtype": "init", "claude_code_version": "2.1.339"}, set())
with patch.object(ClaudeConnector, "_run"):
    connector._run(turn(), b"")
'''


def init(tools=None, version='2.1.339'):
    raw = {'type': 'system', 'subtype': 'init', 'claude_code_version': version}
    if tools is not None:
        raw['tools'] = tools
    return raw


def supervisor_turn(restricted=True):
    return Turn('turn-1', Session('session-1', '/tmp', None, restricted=restricted))


class SupervisorInitCheckTests(unittest.TestCase):
    def map(self, raw, *, restricted=True):
        connector = EvidenceClaudeConnector(SimpleNamespace())
        turn = supervisor_turn(restricted)
        with self.assertLogs(LOGGER, level='DEBUG') as logs:
            connector._map(turn, raw, set())
        return logs.records

    def test_exactly_all_five_allowed_tools_log_a_debug_pass(self):
        records = self.map(init(ALLOWED))
        self.assertEqual([record.levelname for record in records], ['DEBUG'])
        self.assertIn('passed', records[0].getMessage())
        self.assertIn('2.1.339', records[0].getMessage())

    def test_native_file_tools_outside_the_allowlist_log_a_warning(self):
        records = self.map(init([*ALLOWED, 'Read', 'Glob', 'Grep']))
        self.assertEqual([record.levelname for record in records], ['WARNING'])
        message = records[0].getMessage()
        for tool in ('Read', 'Glob', 'Grep', '2.1.339'):
            self.assertIn(tool, message)
        self.assertIn('unexpected', message)
        self.assertNotIn('passed', message)

    def test_a_missing_allowed_tool_logs_a_warning(self):
        records = self.map(init(ALLOWED[:-1]))
        self.assertEqual([record.levelname for record in records], ['WARNING'])
        message = records[0].getMessage()
        self.assertIn('missing', message)
        self.assertIn(ALLOWED[-1], message)
        self.assertNotIn('passed', message)

    def test_an_empty_tools_list_logs_every_missing_tool(self):
        records = self.map(init([]))
        self.assertEqual([record.levelname for record in records], ['WARNING'])
        message = records[0].getMessage()
        self.assertIn('missing', message)
        for tool in ALLOWED:
            self.assertIn(tool, message)
        self.assertNotIn('passed', message)

    def test_missing_tools_field_is_a_warning_not_a_pass(self):
        records = self.map(init())
        self.assertEqual([record.levelname for record in records], ['WARNING'])
        self.assertIn('unverified', records[0].getMessage())
        self.assertIn('2.1.339', records[0].getMessage())

    def test_no_system_init_at_all_is_a_warning_at_the_end_of_the_turn(self):
        connector = EvidenceClaudeConnector(SimpleNamespace())
        turn = supervisor_turn()
        with patch.object(ClaudeConnector, '_run') as base:
            with self.assertLogs(LOGGER, level='DEBUG') as logs:
                connector._run(turn, b'')
        base.assert_called_once()
        self.assertEqual([record.levelname for record in logs.records], ['WARNING'])
        self.assertIn('no system/init', logs.records[0].getMessage())

    def test_unverified_warnings_reach_stderr_with_default_logging(self):
        result = subprocess.run([sys.executable, '-c', DEFAULT_LOG_PROBE], cwd=ROOT,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('did not report tools', result.stderr)
        self.assertIn('no system/init', result.stderr)

    def test_malformed_tool_and_version_values_are_not_echoed(self):
        records = self.map(init([*ALLOWED, {'name': 'Read'}], version={'v': '2.1.339'}))
        self.assertEqual([record.levelname for record in records], ['WARNING'])
        message = records[0].getMessage()
        self.assertIn('〈格式不符〉(dict)', message)
        self.assertNotIn("'name'", message)
        self.assertNotIn('2.1.339', message)

    def test_an_overlong_tool_name_is_reported_as_malformed(self):
        records = self.map(init([*ALLOWED, 'a' * 129]))
        self.assertEqual([record.levelname for record in records], ['WARNING'])
        self.assertIn('〈格式不符〉(str)', records[0].getMessage())
        self.assertNotIn('a' * 129, records[0].getMessage())

    def test_a_worker_session_is_not_checked(self):
        connector = EvidenceClaudeConnector(SimpleNamespace())
        with self.assertNoLogs(LOGGER, level='DEBUG'):
            connector._map(supervisor_turn(restricted=False), init([*ALLOWED, 'Read']), set())


if __name__ == '__main__':
    unittest.main()
