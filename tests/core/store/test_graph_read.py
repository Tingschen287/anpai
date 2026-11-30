"""Graph read helpers verify controller-format hashes and never follow links."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.store import graph_read

from core.testing.safe_temp import test_directory


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


class GraphReadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="graph-read-", dir=test_directory('/private/tmp'))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.outside = Path(self.temp.name) / "outside.txt"
        self.outside.write_bytes(b"outside secret")
        self.write("output/report.txt", b"submitted result")
        self.expected = digest(b"submitted result")

    def write(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def manifest(self, **changes):
        body = {"project_id": "demo-project", "node_id": "node-a", "attempt": 1,
                "artifacts": [{"source_path": "output/report.txt", "sha256": self.expected,
                               "type": "file", "size_bytes": 16}],
                **changes}
        claim = digest(canonical(body))
        path = self.write("evidence/manifest.json", canonical({**body, "manifest_sha256": claim}))
        return path, claim

    def assert_error(self, code, call, *args):
        with self.assertRaises(graph_read.GraphReadError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)

    def load(self, relative, expected, project="demo-project", node="node-a", attempt=1):
        return graph_read.load_manifest(self.root, relative, expected, project, node, attempt)

    def track_outside_streams(self):
        outside, real_fdopen, streams = self.outside.stat(), os.fdopen, []

        def tracked(fd, *args, **kwargs):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (outside.st_dev, outside.st_ino):
                streams.append(True)
            return real_fdopen(fd, *args, **kwargs)

        return patch.object(graph_read.os, "fdopen", side_effect=tracked), streams

    def test_manifest_requires_event_hash_and_identity(self):
        _, expected = self.manifest()
        for project, node, attempt in (("other-project", "node-a", 1),
                                       ("demo-project", "node-b", 1),
                                       ("demo-project", "node-a", 2),
                                       ("demo-project", "node-a", True)):
            with self.subTest(project=project, node=node, attempt=attempt):
                self.assert_error("GRAPH_BINDING_MISMATCH", self.load,
                                  "evidence/manifest.json", expected, project, node, attempt)
        self.assert_error("EVIDENCE_CHANGED", self.load, "evidence/manifest.json", "a" * 64)
        self.assert_error("GRAPH_BINDING_MISMATCH", self.load, "evidence/manifest.json", "bad")

    def test_manifest_tamper_embedded_hash_and_invalid_json_are_rejected(self):
        path, expected = self.manifest()
        tampered = json.loads(path.read_bytes())
        tampered["manifest_sha256"] = "a" * 64
        path.write_bytes(canonical(tampered))
        self.assert_error("EVIDENCE_CHANGED", self.load, "evidence/manifest.json", expected)
        path.write_bytes(b'{"attempt":NaN}')
        self.assert_error("EVIDENCE_CHANGED", self.load, "evidence/manifest.json", expected)

    def test_manifest_and_file_limits_are_enforced(self):
        _, expected = self.manifest()
        with patch.object(graph_read, "MANIFEST_MAX_BYTES", 4):
            self.assert_error("EVIDENCE_CHANGED", self.load, "evidence/manifest.json", expected)
        with patch.object(graph_read, "EVIDENCE_MAX_BYTES", 3):
            self.assert_error("EVIDENCE_CHANGED", graph_read.verify_file, self.root,
                              "output/report.txt", self.expected)

    def test_intermediate_symlink_is_rejected(self):
        (self.root / "linked-directory").symlink_to(self.outside.parent, target_is_directory=True)
        self.assert_error("EVIDENCE_OUTSIDE_PROJECT", graph_read.verify_file,
                          self.root, "linked-directory/outside.txt", self.expected)
        self.assert_error("EVIDENCE_OUTSIDE_PROJECT", self.load, "linked-directory/outside.txt", self.expected)

    def test_root_symlink_and_non_regular_files_are_rejected(self):
        alias = Path(self.temp.name) / "root-alias"
        alias.symlink_to(self.root, target_is_directory=True)
        self.assert_error("EVIDENCE_OUTSIDE_PROJECT", graph_read.verify_file,
                          alias, "output/report.txt", self.expected)
        os.mkfifo(self.root / "pipe")
        self.assert_error("EVIDENCE_CHANGED", graph_read.verify_file, self.root, "pipe", self.expected)
        self.assert_error("EVIDENCE_CHANGED", graph_read.verify_file, self.root, "output", self.expected)

    def test_hardlinks_to_outside_never_open_a_body_stream(self):
        os.link(self.outside, self.root / "linked-file")
        (self.root / "linked-dir").mkdir()
        os.link(self.outside, self.root / "linked-dir/member")
        tracker, outside_streams = self.track_outside_streams()
        with tracker:
            self.assert_error("EVIDENCE_OUTSIDE_PROJECT", graph_read.verify_file,
                              self.root, "linked-file", self.expected)
            self.assert_error("EVIDENCE_OUTSIDE_PROJECT", graph_read.verify_directory,
                              self.root, "linked-dir", self.expected)
            self.assert_error("EVIDENCE_OUTSIDE_PROJECT", self.load, "linked-file", self.expected)
        self.assertEqual(outside_streams, [])

    def test_head_missing_corrupt_or_symlinked_fails(self):
        tail = {"schema_version": "1.0", "project_id": "demo-project", "seq": 2,
                "event_id": "evt_000002_12345678", "event_sha256": "b" * 64}
        head = {**tail, "head_sha256": digest(canonical(tail))}
        relative = "records/ledger-head.json"
        path = self.write(relative, canonical(head))
        self.assertEqual(graph_read.verify_head(self.root, relative, "demo-project", tail),
                         head["head_sha256"])
        for field, replacement in (("schema_version", "9.9"), ("project_id", "another-project"),
                                   ("seq", 3), ("event_id", "other"), ("event_sha256", "a" * 64)):
            with self.subTest(field=field):
                self.assert_error("GRAPH_BINDING_MISMATCH", graph_read.verify_head,
                                  self.root, relative, "demo-project", {**tail, field: replacement})
        path.write_bytes(canonical({**head, "head_sha256": "a" * 64}))
        self.assert_error("EVIDENCE_CHANGED", graph_read.verify_head,
                          self.root, relative, "demo-project", tail)
        path.write_bytes(b'{"seq":2,"seq":2}')
        self.assert_error("EVIDENCE_CHANGED", graph_read.verify_head,
                          self.root, relative, "demo-project", tail)
        path.unlink()
        self.assert_error("GRAPH_BINDING_MISMATCH", graph_read.verify_head,
                          self.root, relative, "demo-project", tail)
        path.symlink_to(self.outside)
        self.assert_error("EVIDENCE_OUTSIDE_PROJECT", graph_read.verify_head,
                          self.root, relative, "demo-project", tail)

    def test_directory_swap_does_not_redirect_already_open_descriptor(self):
        inside = self.root / "output"
        outside_directory = Path(self.temp.name) / "outside-directory"
        outside_directory.mkdir()
        (outside_directory / "report.txt").write_bytes(b"outside secret")
        original_open = os.open
        swapped = []

        def swap_on_open(path, flags, **kwargs):
            fd = original_open(path, flags, **kwargs)
            if path == "output" and not swapped:
                inside.rename(self.root / "saved-output")
                inside.symlink_to(outside_directory, target_is_directory=True)
                swapped.append(True)
            return fd

        with patch.object(graph_read.os, "open", side_effect=swap_on_open):
            self.assert_error("EVIDENCE_OUTSIDE_PROJECT", graph_read.verify_file,
                              self.root, "output/report.txt", self.expected)
        self.assertEqual(swapped, [True])

    def test_file_and_manifest_reject_atomic_replacement_after_read(self):
        manifest, manifest_hash = self.manifest()
        for target, call in (
            (self.root / "output/report.txt",
             lambda: graph_read.verify_file(self.root, "output/report.txt", self.expected)),
            (manifest, lambda: self.load("evidence/manifest.json", manifest_hash)),
        ):
            with self.subTest(target=target.name):
                replacement = target.with_name(target.name + ".replacement")
                replacement.write_bytes(b"replacement")
                original = graph_read._read_descriptor

                def replace_after_read(fd, *args, **kwargs):
                    result = original(fd, *args, **kwargs)
                    replacement.replace(target)
                    return result

                with patch.object(graph_read, "_read_descriptor", side_effect=replace_after_read):
                    self.assert_error("EVIDENCE_CHANGED", call)

    def test_directory_digest_matches_controller_for_nested_and_empty_directories(self):
        self.write("results/a/part.txt", b"one")
        self.write("results/a.txt", b"two")
        (self.root / "results/empty").mkdir()
        # pathlib sorts by components, so a/part.txt precedes a.txt.
        entries = [{"path": "a/part.txt", "sha256": digest(b"one"), "size_bytes": 3},
                   {"path": "a.txt", "sha256": digest(b"two"), "size_bytes": 3}]
        expected = digest(canonical(entries))
        self.assertEqual(graph_read.verify_directory(self.root, "results", expected), expected)
        empty = digest(b"[]")
        self.assertEqual(graph_read.verify_directory(self.root, "results/empty", empty), empty)

    def test_directory_rejects_links_missing_and_excess(self):
        self.write("results/one", b"one")
        expected = digest(canonical([{"path": "one", "sha256": digest(b"one"), "size_bytes": 3}]))
        (self.root / "results/link").symlink_to(self.outside)
        tracker, outside_streams = self.track_outside_streams()
        with tracker:
            self.assert_error("EVIDENCE_OUTSIDE_PROJECT", graph_read.verify_directory,
                              self.root, "results", expected)
        self.assertEqual(outside_streams, [])
        (self.root / "results/link").unlink()
        for name, limit in (("DIRECTORY_MAX_FILES", 0), ("DIRECTORY_MAX_BYTES", 2), ("DIRECTORY_MAX_ENTRIES", 0)):
            with self.subTest(limit=name), patch.object(graph_read, name, limit):
                self.assert_error("EVIDENCE_CHANGED", graph_read.verify_directory, self.root, "results", expected)
        self.assert_error("EVIDENCE_NOT_FOUND", graph_read.verify_directory, self.root, "missing", expected)

    def test_directory_rechecks_first_file_after_reading_another(self):
        first = self.write("results/first", b"one")
        second = self.write("results/second", b"two")
        expected = digest(canonical([
            {"path": "first", "sha256": digest(b"one"), "size_bytes": 3},
            {"path": "second", "sha256": digest(b"two"), "size_bytes": 3},
        ]))
        by_inode = {first.stat().st_ino: first, second.stat().st_ino: second}
        original = graph_read._read_descriptor
        read_files = []

        def mutate_after_both(fd, *args, **kwargs):
            path = by_inode[os.fstat(fd).st_ino]
            result = original(fd, *args, **kwargs)
            read_files.append(path)
            if len(read_files) == 2:
                read_files[0].write_bytes(b"changed after its hash was read")
            return result

        with patch.object(graph_read, "_read_descriptor", side_effect=mutate_after_both):
            self.assert_error("EVIDENCE_CHANGED", graph_read.verify_directory,
                              self.root, "results", expected)
        self.assertEqual(len(read_files), 2)


if __name__ == "__main__":
    unittest.main()
