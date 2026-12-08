"""Step failures leave a scene file the acceptance temp directory does not own."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.api import APIError
from core.testing.m4_graph_projection import (
    GraphProjection, _persist_step_failure, check,
)


# The frozen driver treats these words in the control error as "入口未接线".
DRIVER_ENTRY = ("unknown", "not implemented", "unsupported")


def _fresh(directory):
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
    fixture.notes = "note-fixture"
    return fixture


class StepFailureSceneTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.diag = Path(temporary.name)
        self.environ = patch.dict(os.environ, {"ANPAI_TEST_DIAG_DIR": str(self.diag)})
        self.environ.start()
        self.addCleanup(self.environ.stop)

    def written(self):
        return sorted(path for path in self.diag.iterdir() if path.suffix == ".json")

    def test_fake_failure_response_is_stored_without_rewriting(self):
        raw = {
            "jsonrpc": "2.0",
            "id": 7,
            "error": {"code": -1, "message": "source_state unknown"},
        }
        fixture = _fresh(self.diag)

        def rejected(phase):
            self.assertEqual(phase, "unknown-state")
            fixture._failed_reply = raw
            check(False, "unexpected replay reply")

        fixture.rejected = rejected
        with self.assertRaises(ValueError) as caught:
            fixture.step({"op": "m4", "cmd": "step", "name": "unknown-state"})

        self.assertEqual(str(caught.exception), "unexpected replay reply")
        lowered = str(caught.exception).lower()
        self.assertFalse(any(word in lowered for word in DRIVER_ENTRY))
        self.assertNotIn("\u200b", str(caught.exception))

        files = self.written()
        self.assertEqual(len(files), 1)
        text = files[0].read_text(encoding="utf-8")
        self.assertNotIn("\u200b", text)
        saved = json.loads(text)
        self.assertEqual(saved["request"], "unknown-state")
        self.assertEqual(saved["phase"], "invalid-state")
        self.assertEqual(saved["raw"], raw)
        self.assertEqual(saved["state"]["probe"], 7)
        self.assertEqual(saved["state"]["task"], "task-fixture")
        self.assertEqual(saved["state"]["scan"], "settled")
        self.assertEqual(saved["state"]["inject_errors"], [])

    def test_accepted_no_review_conflict_keeps_the_api_error(self):
        fixture = _fresh(self.diag)
        fixture.store = type("Store", (), {
            "get_task": lambda self, task: {"revision": 3},
            "transition_run": lambda self, run, status: None,
        })()
        fixture.backend = type("Backend", (), {
            "identities": type("Ids", (), {"issue": lambda self, actor, who, role: "issued-token"})(),
        })()
        def call(*args, **kwargs):
            raise APIError(409, "CONFLICT", "synthetic conflict")

        fixture.call = call
        with self.assertRaises(ValueError) as caught:
            fixture.step({"op": "m4", "cmd": "step", "name": "accepted-no-review"})

        self.assertEqual(str(caught.exception), "review request hit the wrong guard")
        saved = json.loads(self.written()[0].read_text(encoding="utf-8"))
        self.assertEqual(saved["request"], "accepted-no-review")
        self.assertEqual(saved["phase"], "accepted-no-review")
        self.assertEqual(saved["raw"], {
            "status": 409, "code": "CONFLICT", "message": "synthetic conflict"})
        self.assertNotIn("issued-token", json.dumps(saved))

    def test_diag_write_failure_keeps_the_original_error(self):
        fixture = _fresh(self.diag)
        fixture.rejected = lambda phase: check(False, "unexpected replay reply")
        with patch("core.testing.m4_graph_projection._persist_step_failure", side_effect=OSError("disk")):
            with self.assertRaises(ValueError) as caught:
                fixture.step({"op": "m4", "cmd": "step", "name": "duplicate"})
        self.assertEqual(str(caught.exception), "unexpected replay reply")
        self.assertEqual(self.written(), [])

    def test_only_the_newest_twenty_diag_files_remain(self):
        for index in range(21):
            _persist_step_failure({"phase": "duplicate", "n": index, "raw": None, "state": {}})
        files = self.written()
        self.assertEqual(len(files), 20)
        saved = [json.loads(path.read_text(encoding="utf-8"))["n"] for path in files]
        self.assertEqual(saved, list(range(1, 21)))


if __name__ == "__main__":
    unittest.main()
