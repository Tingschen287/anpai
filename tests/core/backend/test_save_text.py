"""save_text durability: the file's bytes and the rename into place both reach the disk."""
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.backend.sessions import load_text, save_text
from core.store import Store


class Backend:
    """Only what save_text touches; the ledger is real so put_content is too."""
    def __init__(self, store, data_dir):
        self.store, self.data_dir = store, data_dir


class SaveTextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = Store(self.dir / "ledger.sqlite3", epoch="content-test")
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.dir)

    def traced(self):
        """Record fsync/replace in order while still doing them for real."""
        events = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            events.append("dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            real_fsync(fd)

        def replace(source, target):
            events.append("replace")
            real_replace(source, target)

        return events, (patch("core.backend.sessions.os.fsync", fsync),
                        patch("core.backend.sessions.os.replace", replace))

    def test_fsyncs_the_file_then_the_directory_after_the_rename(self):
        events, patches = self.traced()
        with patches[0], patches[1]:
            ref = save_text(self.backend, "hello", "owner")
        self.assertEqual(events, ["file", "replace", "dir"])
        self.assertEqual(load_text(self.backend, ref), "hello")

    def test_identical_text_already_stored_is_not_written_again(self):
        ref = save_text(self.backend, "hello", "owner")
        events, patches = self.traced()
        with patches[0], patches[1]:
            self.assertEqual(save_text(self.backend, "hello", "owner"), ref)
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
