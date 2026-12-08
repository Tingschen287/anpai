"""A supervisor's `system/init` tools are compared with its allowlist and only logged.

The check never blocks a launch, retries, or changes the arguments. These tests drive `_map` with a
synthetic `system/init` and read the service logger, so no CLI and no model run here.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.connectors.claude import ClaudeConnector, Session, Turn
from core.connectors.evidence import EvidenceClaudeConnector

LOGGER = 'core.connectors.evidence'
ALLOWED = ['mcp__anpai__status', 'mcp__anpai__task', 'mcp__anpai__dispatch']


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

    def test_reported_tools_inside_the_allowlist_log_a_debug_pass(self):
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
        self.assertNotIn('passed', message)

    def test_missing_tools_field_is_unverified_not_a_pass(self):
        records = self.map(init())
        self.assertEqual([record.levelname for record in records], ['INFO'])
        self.assertIn('unverified', records[0].getMessage())
        self.assertIn('2.1.339', records[0].getMessage())

    def test_no_system_init_at_all_is_unverified_at_the_end_of_the_turn(self):
        connector = EvidenceClaudeConnector(SimpleNamespace())
        turn = supervisor_turn()
        with patch.object(ClaudeConnector, '_run') as base:
            with self.assertLogs(LOGGER, level='DEBUG') as logs:
                connector._run(turn, b'')
        base.assert_called_once()
        self.assertEqual([record.levelname for record in logs.records], ['INFO'])
        self.assertIn('no system/init', logs.records[0].getMessage())

    def test_a_worker_session_is_not_checked(self):
        connector = EvidenceClaudeConnector(SimpleNamespace())
        with self.assertNoLogs(LOGGER, level='DEBUG'):
            connector._map(supervisor_turn(restricted=False), init([*ALLOWED, 'Read']), set())


if __name__ == '__main__':
    unittest.main()
