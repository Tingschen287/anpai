import unittest
from unittest.mock import patch
from pathlib import Path

from core.connectors.supervisor import MAX_OPERATIONS, configuration


class ConnectorSupervisorTests(unittest.TestCase):
    def test_configuration_records_all_native_connector_requirements(self):
        configured = configuration()
        self.assertEqual(set(configured['connectors']),
                         {'claude-code', 'acp', 'codex', 'grok', 'opencode', 'antigravity'})
        for item in configured['connectors'].values():
            self.assertTrue(item['reason'])
            self.assertTrue(item['mapping'])
        self.assertEqual(configured['capabilities'].keys(), MAX_OPERATIONS.keys())
        self.assertEqual(configured['tools']['status'], 'get_status')
        self.assertEqual(configured['tools']['task_close'], 'patch_tasks_id')
        self.assertEqual(configured['tools']['read_file'], 'workspace_read_file')
        self.assertEqual(configured['tools']['list_dir'], 'workspace_list_dir')
        self.assertEqual(configured['capabilities']['workspace_read'],
                         {'workspace_read_file', 'workspace_list_dir'})

    def test_configuration_cannot_enable_an_execution_operation(self):
        config = ('{"version":1,"capabilities":{"task":["post_v1_content"]},'
                  '"tools":{},"connectors":{}}')
        with patch.object(Path, 'read_text', return_value=config):
            self.assertIsNone(configuration.__wrapped__())

    def test_claude_code_launch_carries_exactly_the_configured_required_switches(self):
        from core.connectors._supervisor_launch import REQUIRED_SWITCHES, supervisor_arguments
        arguments = supervisor_arguments()
        self.assertEqual(set(configuration()['connectors']['claude-code']['mapping']['required']),
                         REQUIRED_SWITCHES)
        for switch in sorted(REQUIRED_SWITCHES):
            self.assertIn(switch, arguments)
        self.assertIn('mcp__anpai__status', arguments[arguments.index('--allowedTools') + 1].split(','))
        self.assertEqual(arguments[arguments.index('--tools') + 1], '')


if __name__ == '__main__':
    unittest.main()
