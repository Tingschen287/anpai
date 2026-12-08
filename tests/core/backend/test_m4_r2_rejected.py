"""A definitive pre-start refusal must let the panel request a fresh attempt."""
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import dispatching
import test_m4_graph_rerun as rerun_tests


class DefiniteRefusalTests(unittest.TestCase):
    setUp = rerun_tests.GraphRerunActionTests.setUp
    action = rerun_tests.GraphRerunActionTests.action

    def test_selection_refusal_is_distinguishable_and_new_key_can_start(self):
        with patch.object(dispatching, '_choose_role', side_effect=APIError(409, 'CONFLICT')):
            with self.assertRaises(APIError) as refusal:
                self.action('legal', 'selection-refused')
        self.assertEqual((refusal.exception.status, refusal.exception.code), (409, 'GRAPH_RERUN_NOT_STARTED'))
        before = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(before[k]) for k in ('starts', 'runs', 'launches')), (0, 0, 0))
        with self.assertRaises(APIError) as replay:
            self.action('legal', 'selection-refused')
        self.assertEqual((replay.exception.status, replay.exception.code), (409, 'GRAPH_RERUN_NOT_STARTED'))
        status, action = self.action('legal', 'selection-corrected')
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        after = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(after[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
