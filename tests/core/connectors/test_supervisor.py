import unittest
from unittest.mock import patch
from pathlib import Path

from core.connectors.supervisor import MAX_OPERATIONS, configuration


class ConnectorSupervisorTests(unittest.TestCase):
    def test_configuration_records_all_four_native_connector_requirements(self):
        configured = configuration()
        self.assertEqual(set(configured['connectors']), {'claude-code', 'acp', 'codex', 'grok'})
        for item in configured['connectors'].values():
            self.assertTrue(item['reason'])
            self.assertTrue(item['mapping'])
        self.assertEqual(configured['capabilities'].keys(), MAX_OPERATIONS.keys())
        self.assertEqual(configured['tools']['status'], 'get_status')

    def test_configuration_cannot_enable_an_execution_operation(self):
        config = ('{"version":1,"capabilities":{"task":["post_v1_content"]},'
                  '"tools":{},"connectors":{}}')
        with patch.object(Path, 'read_text', return_value=config):
            self.assertIsNone(configuration.__wrapped__())


if __name__ == '__main__':
    unittest.main()
