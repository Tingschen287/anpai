import unittest

from core.gate.policy import classify, transition, verdict


class PolicyTests(unittest.TestCase):
    def test_four_stages_and_high_risk(self):
        stages = ('shadow', 'answer', 'read', 'small')
        for stage_index, stage in enumerate(stages):
            for level_index, level in enumerate((*stages, 'high')):
                expected = 'deny' if level == 'high' else 'allow' if level_index <= stage_index else 'decision'
                self.assertEqual(verdict({'stage': stage, 'deny_small': False}, level), expected)
        self.assertEqual(verdict({'stage': 'small', 'deny_small': True}, 'small'), 'deny')

    def test_only_single_stage_escalation_and_strict_arguments(self):
        shadow = {'stage': 'shadow', 'deny_small': False}
        self.assertTrue(transition(shadow, {'stage': 'answer', 'deny_small': False}))
        self.assertFalse(transition(shadow, {'stage': 'small', 'deny_small': False}))
        with self.assertRaises(ValueError):
            classify({'level': 'small', 'command': 'unexpected'})
        with self.assertRaises(ValueError):
            classify({'level': 'small', 'ask': 1})

    def test_command_identity_cannot_lower_the_risk(self):
        for rule, command in (
            ('windows_host', 'rm -rf /fixture'),
            ('windows_host', '/fixture/untrusted/echo dangerous'),
            ('gitlab_governance', '/fixture/untrusted/glab mr view 42'),
            ('gitlab_governance', 'glab mr merge 42'),
            ('windows_host', 'echo safe; rm -rf /fixture'),
            ('windows_host', 'echo safe\nrm -rf /fixture'),
            ('gitlab_governance', 'echo safe $(rm -rf /fixture)'),
        ):
            with self.subTest(rule=rule, command=command):
                self.assertEqual(classify({'rule': rule, 'command': command}), 'high')
        self.assertEqual(classify({'rule': 'windows_host', 'command': 'echo nvidia-smi.exe'}), 'read')
