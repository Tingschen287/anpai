"""Step failures keep the phase, the raw reply and the state that was already in hand."""
import re
import unittest

from core.testing.m4_graph_projection import GraphProjection, check


# Same words the frozen driver uses to decide "入口未接线" instead of "step 返回失败".
DRIVER_ENTRY = re.compile(r"unknown|not implemented|unsupported", re.I)


class StepFailureSceneTests(unittest.TestCase):
    def test_fake_failure_response_keeps_phase_and_raw_reply(self):
        raw = {
            "jsonrpc": "2.0",
            "id": 7,
            "error": {"code": -1, "message": "synthetic-failure-marker"},
        }
        fixture = GraphProjection.__new__(GraphProjection)
        fixture.started = True
        fixture.probe = 7
        fixture.reply = None
        fixture.review = None
        fixture.scan = (123, "settled")
        fixture.task = "task-fixture"
        fixture._failed_reply = None
        fixture.audit = None
        fixture.foreign = None

        def rejected(phase):
            self.assertEqual(phase, "unknown-state")
            fixture._failed_reply = raw
            check(raw.get("result") == {"projection": "applied", "reason": None},
                  "unexpected replay reply")

        fixture.rejected = rejected
        with self.assertRaises(ValueError) as caught:
            fixture.step({"op": "m4", "cmd": "step", "name": "unknown-state"})

        text = str(caught.exception)
        lines = text.splitlines()
        self.assertEqual(lines[0], "unexpected replay reply")
        self.assertTrue(any(line.startswith("phase=") for line in lines[1:]))
        self.assertTrue(any(line.startswith("raw=") for line in lines[1:]))
        self.assertTrue(any(line.startswith("state=") for line in lines[1:]))
        visible = text.replace("\u200b", "")
        self.assertIn("phase=unknown-state", visible)
        self.assertIn("synthetic-failure-marker", visible)
        self.assertIn('"task": "task-fixture"', text)
        self.assertIn('"scan": "settled"', text)
        self.assertIsNone(DRIVER_ENTRY.search(text))


if __name__ == "__main__":
    unittest.main()
