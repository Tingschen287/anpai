import hashlib
import tempfile
import threading
import unittest
from pathlib import Path

from core.store import Store, StoreError

TARGET = {"kind": "plugin", "plugin_id": "workspace"}


class ActionReceiptTests(unittest.TestCase):
    """`finish_local_action` is the one writer of a local action's terminal state and output."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "ledger.db"
        self.store = Store(self.db, epoch="test-epoch")
        self.store.register_principal("owner", "human", "mac_signed")
        self.store.register_plugin("workspace", "a" * 64)
        self.ref = self.content("output", b'{"id":"workspace"}')
        self.other = self.content("other", b'{"error":{"code":"not_implemented"}}')

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def reopen(self):
        self.store.close()
        self.store = Store(self.db, epoch="test-epoch")

    def content(self, name, data):
        ref = {"path": f"content/{name}.txt", "sha256": hashlib.sha256(data).hexdigest()}
        self.store.put_content(ref["sha256"], ref["path"], "owner")
        return ref

    def invocation(self, invocation_id="a", *, effect="local", status="queued", shadow=False):
        self.store.create_action_invocation(invocation_id, "owner", TARGET, "initialize", {"path": "/fixture"},
                                            effect=effect, outcome="allow", status=status, shadow=shadow)
        return self.store.get_action_invocation(invocation_id)

    def running(self, invocation_id="a"):
        saved = self.invocation(invocation_id)
        self.store.start_local_action(invocation_id)
        return saved

    def assert_code(self, code, function, *args, **kwargs):
        with self.assertRaises(StoreError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_succeeded_commits_output_and_final_check_together_and_survives_reopen(self):
        self.running()
        saved = self.store.finish_local_action("a", "succeeded", output_ref=self.ref)
        self.assertEqual((saved["status"], saved["outcome"], saved["executed"], saved["shadow"], saved["output_ref"]),
                         ("succeeded", "allow", 1, 0, self.ref))
        self.assertEqual([(c["seq"], c["outcome"], c["shadow"], c["decision_id"]) for c in saved["checks"]],
                         [(1, "allow", 0, None), (2, "allow", 0, None), (3, "allow", 0, None)])
        self.reopen()
        again = self.store.finish_local_action("a", "succeeded", output_ref=dict(reversed(list(self.ref.items()))))
        self.assertEqual((again["status"], again["output_ref"], len(again["checks"])), ("succeeded", self.ref, 3))
        self.assertEqual(self.store.list_action_invocations()["items"][0]["output_ref"], self.ref)

    def test_failed_receipt_is_final_and_replays_only_with_the_same_output(self):
        self.running()
        saved = self.store.finish_local_action("a", "failed", output_ref=self.other)
        self.assertEqual((saved["status"], saved["executed"], saved["output_ref"]), ("failed", 1, self.other))
        self.assertEqual(len(saved["checks"]), 3)
        self.assert_code("CONFLICT", self.store.finish_local_action, "a", "succeeded", output_ref=self.ref)
        self.assert_code("CONFLICT", self.store.finish_local_action, "a", "failed", output_ref=self.ref)
        self.assert_code("CONFLICT", self.store.finish_local_action, "a", "failed")
        self.assert_code("CONFLICT", self.store.finish_local_action, "a", "unknown")
        self.assertEqual(self.store.finish_local_action("a", "failed", output_ref=self.other), saved)

    def test_terminal_state_requires_the_action_to_be_running(self):
        self.invocation()
        self.assert_code("CONFLICT", self.store.finish_local_action, "a", "succeeded", output_ref=self.ref)
        self.assert_code("CONFLICT", self.store.finish_local_action, "a", "failed")
        queued = self.store.get_action_invocation("a")
        self.assertEqual((queued["status"], queued["output_ref"], len(queued["checks"])), ("queued", None, 1))
        self.store.start_local_action("a")
        self.store.finish_local_action("a", "unknown")
        self.assert_code("CONFLICT", self.store.finish_local_action, "a", "succeeded", output_ref=self.ref)
        self.assert_code("CONFLICT", self.store.start_local_action, "a")

    def test_output_must_be_a_registered_reference_and_a_refusal_changes_nothing(self):
        self.running()
        for ref in ({"path": "content/output.txt", "sha256": "0" * 64}, {"sha256": self.ref["sha256"]},
                    {"path": self.ref["path"], "sha256": self.ref["sha256"], "extra": 1}, "content/output.txt"):
            with self.subTest(ref=ref):
                self.assert_code("INVALID_REQUEST", self.store.finish_local_action, "a", "succeeded", output_ref=ref)
        saved = self.store.get_action_invocation("a")
        self.assertEqual((saved["status"], saved["output_ref"], len(saved["checks"])), ("running", None, 2))
        self.assert_code("NOT_FOUND", self.store.finish_local_action, "missing", "succeeded", output_ref=self.ref)
        self.assertEqual(self.store.finish_local_action("a", "succeeded", output_ref=self.ref)["status"], "succeeded")

    def test_succeeded_and_failed_may_carry_no_output(self):
        self.running()
        self.assertEqual(self.store.finish_local_action("a", "failed")["output_ref"], None)
        self.invocation("b")
        self.store.start_local_action("b")
        self.assertEqual(self.store.finish_local_action("b", "succeeded")["status"], "succeeded")
        self.assert_code("CONFLICT", self.store.finish_local_action, "b", "succeeded", output_ref=self.ref)

    def test_unknown_fences_queued_or_running_and_replays(self):
        self.invocation("queued")
        fenced = self.store.finish_local_action("queued", "unknown")
        self.assertEqual((fenced["status"], fenced["executed"], fenced["output_ref"], len(fenced["checks"])),
                         ("unknown", 0, None, 2))
        self.assertEqual(self.store.finish_local_action("queued", "unknown"), fenced)
        self.assert_code("CONFLICT", self.store.start_local_action, "queued")
        self.running("running")
        fenced = self.store.finish_local_action("running", "unknown")
        self.assertEqual((fenced["status"], fenced["executed"], len(fenced["checks"])), ("unknown", 1, 3))
        self.assertEqual(self.store.finish_local_action("running", "unknown"), fenced)
        self.running("finished")
        self.store.finish_local_action("finished", "succeeded", output_ref=self.ref)
        self.assert_code("CONFLICT", self.store.finish_local_action, "finished", "unknown")
        for invocation_id in ("queued", "running", "finished"):
            self.assert_code("INVALID_REQUEST", self.store.finish_local_action, invocation_id, "unknown",
                             output_ref=self.ref)

    def test_invalid_status_or_target_is_refused_before_writing(self):
        for status in ("queued", "running", "denied", "shadowed", "Succeeded", None):
            with self.subTest(status=status):
                self.assert_code("INVALID_REQUEST", self.store.finish_local_action, "a", status, output_ref=self.ref)
        self.assertEqual(self.store.list_action_invocations()["items"], [])
        external = {"kind": "core"}
        self.store.create_decision("d", "act?", ["yes", "no"], "yes",
            action={"target": external, "action": "notify", "arguments": {}}, action_approve_option="yes")
        self.store.create_action_invocation("x", "owner", external, "notify", {}, effect="external", outcome="decision",
                                            status="awaiting_decision", shadow=True, decision_id="d")
        self.assert_code("CONFLICT", self.store.finish_local_action, "x", "unknown")

    def test_finish_joins_the_callers_transaction(self):
        self.running()
        with self.assertRaises(RuntimeError):
            with self.store._write():
                self.store.finish_local_action("a", "succeeded", output_ref=self.ref)
                raise RuntimeError("receipt after the finish failed")
        saved = self.store.get_action_invocation("a")
        self.assertEqual((saved["status"], saved["output_ref"], len(saved["checks"])), ("running", None, 2))
        with self.store._write():
            saved = self.store.finish_local_action("a", "succeeded", output_ref=self.ref)
            self.assertTrue(self.store._conn.in_transaction)
        self.assertEqual((saved["status"], len(saved["checks"])), ("succeeded", 3))

    def test_restart_fences_an_unfinished_receipt(self):
        self.running()
        self.reopen()
        self.assertEqual(self.store.recover_interrupted()["actions"], 1)
        self.assert_code("CONFLICT", self.store.finish_local_action, "a", "succeeded", output_ref=self.ref)
        self.assertEqual(self.store.get_action_invocation("a")["status"], "unknown")

    def test_concurrent_receipts_add_one_final_check(self):
        self.running()
        results, errors = [], []

        def finish():
            try:
                results.append(self.store.finish_local_action("a", "succeeded", output_ref=self.ref))
            except StoreError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=finish) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual([(r["status"], r["output_ref"]) for r in results], [("succeeded", self.ref)] * 8)
        self.assertEqual(len(self.store.get_action_invocation("a")["checks"]), 3)


if __name__ == "__main__":
    unittest.main()
