"""Step failures leave a scene file the acceptance temp directory does not own."""
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from core.api import APIError
from core.testing import m4_graph_projection as projection
from core.testing.m4_graph_projection import (
    GraphProjection, _claim_private, _persist_step_failure, check,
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
    @classmethod
    def setUpClass(cls):
        # Stands in for /private/tmp/anpai-test-diag-<uid>/m4-step/. Nothing here may change.
        cls._stand_in = tempfile.TemporaryDirectory()
        cls.stand_in = Path(cls._stand_in.name)
        cls.kept_json = cls.stand_in / "m4-step-failure-000-kept.json"
        cls.kept_txt = cls.stand_in / "m4-step-failure-000-kept.txt"
        cls.kept_json.write_text('{"kept": true}', encoding="utf-8")
        cls.kept_txt.write_text("keep", encoding="utf-8")
        cls._durable = patch(
            "core.testing.m4_graph_projection._durable_directory",
            return_value=cls.stand_in,
        )
        cls._durable.start()

    @classmethod
    def tearDownClass(cls):
        try:
            names = sorted(path.name for path in cls.stand_in.iterdir())
            if names != ["m4-step-failure-000-kept.json", "m4-step-failure-000-kept.txt"]:
                raise AssertionError(names)
            if cls.kept_json.read_text(encoding="utf-8") != '{"kept": true}':
                raise AssertionError("prefixed json changed")
            if cls.kept_txt.read_text(encoding="utf-8") != "keep":
                raise AssertionError("prefixed txt changed")
        finally:
            cls._durable.stop()
            cls._stand_in.cleanup()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.diag = Path(temporary.name)
        self.primary = self.diag / "primary"
        self.durable = self.diag / "durable"
        self.primary.mkdir()
        self.durable.mkdir()
        projection._directories_for_test = (self.primary, self.durable)
        self.addCleanup(self._clear_directories)

    @staticmethod
    def _clear_directories():
        projection._directories_for_test = None

    def tearDown(self):
        # The temporary directory above is the only thing this case removes.
        projection._directories_for_test = None

    def written(self):
        return sorted(path for path in self.primary.iterdir()
                      if path.name.startswith("m4-step-failure-") and path.suffix == ".json")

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
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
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

    def test_accepted_no_review_success_keeps_the_row(self):
        row = {"id": "review-row", "revision": 3}
        fixture = _fresh(self.diag)
        fixture.store = type("Store", (), {
            "get_task": lambda self, task: {"revision": 3},
            "transition_run": lambda self, run, status: None,
        })()
        fixture.backend = type("Backend", (), {
            "identities": type("Ids", (), {"issue": lambda self, actor, who, role: "issued-token"})(),
        })()
        fixture.call = lambda *args, **kwargs: row
        with self.assertRaises(ValueError) as caught:
            fixture.step({"op": "m4", "cmd": "step", "name": "accepted-no-review"})
        self.assertEqual(str(caught.exception), "invalid local review was recorded")
        saved = json.loads(self.written()[0].read_text(encoding="utf-8"))
        self.assertEqual(saved["raw"], row)
        self.assertNotIn("issued-token", json.dumps(saved))

    def test_home_prefix_does_not_eat_a_longer_directory(self):
        with patch.object(Path, "home", return_value=Path("/home/fixture")):
            _persist_step_failure({
                "phase": "duplicate",
                "request": "duplicate",
                "raw": {
                "kept": "/home/fixture-other/x",
                "trimmed": "/home/fixture/x",
                "nested": "/tmp/home/fixture/x",
            },
            "state": {},
            })
        saved = json.loads(self.written()[0].read_text(encoding="utf-8"))
        self.assertEqual(saved["raw"]["kept"], "/home/fixture-other/x")
        self.assertEqual(saved["raw"]["trimmed"], "~/x")
        self.assertEqual(saved["raw"]["nested"], "/tmp/home/fixture/x")

    def test_private_directory_refuses_a_symlink(self):
        real = self.diag / "real"
        real.mkdir()
        link = self.diag / "link"
        link.symlink_to(real, target_is_directory=True)
        self.assertFalse(_claim_private(link))
        self.assertEqual(list(real.iterdir()), [])

    def test_private_directory_is_created_unshared(self):
        path = self.diag / "owned"
        self.assertTrue(_claim_private(path))
        info = path.lstat()
        self.assertTrue(stat.S_ISDIR(info.st_mode))
        self.assertFalse(stat.S_ISLNK(info.st_mode))
        self.assertEqual(info.st_mode & 0o777, 0o700)
        self.assertEqual(info.st_uid, os.getuid())

    def test_diag_write_failure_keeps_the_original_error(self):
        fixture = _fresh(self.diag)
        fixture.rejected = lambda phase: check(False, "unexpected replay reply")
        with patch("core.testing.m4_graph_projection._persist_step_failure", side_effect=OSError("disk")):
            with self.assertRaises(ValueError) as caught:
                fixture.step({"op": "m4", "cmd": "step", "name": "duplicate"})
        self.assertEqual(str(caught.exception), "unexpected replay reply")
        self.assertEqual(self.written(), [])

    def test_only_the_newest_twenty_diag_files_remain(self):
        other = self.primary / "000-other.json"
        other.write_text("{}", encoding="utf-8")
        for index in range(21):
            _persist_step_failure({"phase": "duplicate", "n": index, "raw": None, "state": {}})
        files = self.written()
        self.assertEqual(len(files), 20)
        saved = [json.loads(path.read_text(encoding="utf-8"))["n"] for path in files]
        self.assertEqual(saved, list(range(1, 21)))
        self.assertEqual(other.read_text(encoding="utf-8"), "{}")

    def test_z_stand_in_real_directory_keeps_its_old_file(self):
        self.assertEqual(self.kept_json.read_text(encoding="utf-8"), '{"kept": true}')
        self.assertEqual(self.kept_txt.read_text(encoding="utf-8"), "keep")
        self.assertEqual(sorted(path.name for path in self.stand_in.iterdir()), [
            "m4-step-failure-000-kept.json", "m4-step-failure-000-kept.txt"])


if __name__ == "__main__":
    unittest.main()
