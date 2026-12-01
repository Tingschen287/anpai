"""The macOS process snapshot is read in-process: no child to schedule, no wall-clock budget."""
import ctypes
import errno
import os
import select
import signal
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.connectors import claude, _process
from core.connectors.claude import ClaudeConnector


def fake_libproc(pids, results, struct):
    """A libproc stand-in class with a fixed pid list and scripted inspection outcomes."""
    class Fake:
        def __init__(self):
            # Plain functions, like the entry points of a real CDLL: the product sets argtypes on them.
            def listpids(kind, info, buffer, size):
                return self._listpids(kind, info, buffer, size)

            def pidinfo(pid, flavor, arg, ref, width):
                return self._pidinfo(pid, flavor, arg, ref, width)
            self.proc_listpids, self.proc_pidinfo = listpids, pidinfo

        def _listpids(self, kind, info, buffer, size):
            if buffer is None:
                return 4 * len(pids)
            for index in range(min(size // 4, len(pids))):
                buffer[index] = pids[index]
            return min(size, 4 * len(pids))

        def _pidinfo(self, pid, flavor, arg, ref, width):
            outcome = results.get(pid, errno.ESRCH)
            if isinstance(outcome, int):
                ctypes.set_errno(outcome)
                return 0
            info = ctypes.cast(ref, ctypes.POINTER(struct)).contents
            for name, value in zip(('pid', 'ppid', 'pgid', 'uid', 'status'), outcome):
                setattr(info, name, value)
            return width
    return Fake


class DarwinProcessTableTests(unittest.TestCase):
    struct = claude._BSDInfo

    def read(self, pids, results, sessions):
        """results: pid -> (pid, ppid, pgid, uid, status) or an errno; sessions: readable pids."""
        def getsid(pid):
            if pid not in sessions:
                raise ProcessLookupError(errno.ESRCH, 'gone')
            return sessions[pid]

        with patch('core.connectors.claude.ctypes.CDLL', return_value=fake_libproc(pids, results, self.struct)()), \
             patch('os.getsid', side_effect=getsid), patch('os.kill', side_effect=AssertionError('signalled')):
            return claude._darwin_table()

    def test_unreadable_session_makes_the_snapshot_unavailable(self):
        def refuses(pid):
            raise PermissionError(errno.EPERM, 'synthetic')

        live = fake_libproc([720001], {720001: (720001, 100, 720001, 501, 3)}, self.struct)()
        with patch('core.connectors.claude.ctypes.CDLL', return_value=live), \
             patch('os.getsid', side_effect=refuses):
            self.assertIsNone(claude._darwin_table())
        with patch('core.connectors.claude.ctypes.CDLL', return_value=fake_libproc([], {}, self.struct)()):
            self.assertIsNone(claude._darwin_table())

    def test_exited_and_foreign_processes_are_kept_apart_from_live_members(self):
        table = self.read(
            pids=[0, 720001, 720002, 720003, 720004, 720005],
            results={720001: (720001, 100, 720001, 501, 3),     # live, ours
                     720002: (720002, 720001, 720002, 501, 3),  # live, ours
                     720003: errno.ESRCH,                       # zombie: listed until reaped
                     720004: errno.ESRCH,                       # reaped since the listing
                     720005: errno.EPERM},                      # another user's live process
            sessions={720001: 720001, 720002: 720001, 720005: 720001})
        self.assertEqual(sorted(table), [720001, 720002, 720003, 720004, 720005])
        self.assertEqual(table[720001], (100, 720001, 501, 'S'))
        self.assertEqual(table[720003], (-1, -1, -1, 'Z'))
        self.assertEqual(table[720004], (-1, -1, -1, 'Z'))
        self.assertEqual(table[720005], (-1, -1, -1, '?'))
        self.assertEqual(table.sessions, {720001: 720001, 720002: 720001, 720003: -1,
                                          720004: -1, 720005: 720001})
        lifecycle = _process.ProcessLifecycle()
        self.assertEqual(lifecycle._session_processes({720001}, table), {720001, 720002, 720005})
        self.assertEqual(lifecycle._session_processes({1}, table), set())

    def test_process_exiting_between_the_kernel_reads_is_exited(self):
        table = self.read(pids=[720001], results={720001: (720001, 100, 720001, 501, 3)}, sessions={})
        self.assertEqual((table[720001], table.sessions[720001]), ((-1, -1, -1, 'Z'), -1))
        table = self.read(pids=[720001, 720005], results={720001: errno.EPERM, 720005: errno.EPERM},
                          sessions={720005: 720005})
        self.assertEqual(sorted(table), [720001, 720005])
        self.assertEqual((table[720001], table.sessions[720001]), ((-1, -1, -1, 'Z'), -1))
        self.assertEqual((table[720005], table.sessions[720005]), ((-1, -1, -1, '?'), 720005))

    def test_private_session_member_of_another_user_still_fails_closed(self):
        results = {720001: (720001, 100, 720001, 501, 3), 720006: errno.EPERM}
        lifecycle = _process.ProcessLifecycle()
        table = self.read(pids=[720001, 720006], results=results, sessions={720001: 720001, 720006: 720001})
        self.assertEqual(lifecycle._session_processes({720001}, table), {720001, 720006})
        self.assertEqual(ClaudeConnector._session_processes({720001}, table), {720001, 720006})
        table = self.read(pids=[720001, 720006], results=results, sessions={720001: 720001, 720006: 1})
        self.assertEqual(lifecycle._session_processes({720001}, table), {720001})

    def test_confirm_zombie_when_identity_disappears_after_a_live_snapshot(self):
        root = claude._Process(720001, os.getpid(), 720001, 720001, os.getuid(), (1, 0))
        child = claude._Process(720002, root.pid, root.group, root.session, root.uid, (2, 0))
        live = self.read([child.pid], {child.pid: (child.pid, root.pid, root.group, child.uid, 3)},
                         {child.pid: root.session})
        zombie = self.read([child.pid], {child.pid: errno.ESRCH}, {})
        turn = SimpleNamespace(process=SimpleNamespace(pid=root.pid, returncode=0),
                               cancel_at=1, cancel_snapshot={claude._process_key(child): child},
                               root_identity=root, observation_error=None, unverified_processes=())
        connector = ClaudeConnector(None)
        lifecycle = _process.ProcessLifecycle()
        for driver, inspect in ((connector, connector._inspect_cancelled),
                                (lifecycle, lifecycle._inspect_stop)):
            with self.subTest(driver=type(driver).__name__), \
                 patch.object(driver, '_process_table', side_effect=[live, zombie]), \
                 patch.object(driver, '_process_info', side_effect=ProcessLookupError(errno.ESRCH, 'exited')), \
                 patch('os.kill', side_effect=AssertionError('zombie required no signal')):
                self.assertEqual(inspect(turn), (set(), None))

    def test_growing_process_list_is_read_whole(self):
        class Growing(fake_libproc([720001], {720001: (720001, 100, 720001, 501, 3)}, self.struct)):
            calls = 0

            def _listpids(self, kind, info, buffer, size):
                self.calls += 1
                if self.calls == 2:  # the first read filled its buffer: processes forked meanwhile
                    return size
                return super()._listpids(kind, info, buffer, size)
        lib = Growing()
        with patch('core.connectors.claude.ctypes.CDLL', return_value=lib), \
             patch('os.getsid', return_value=720001):
            table = claude._darwin_table()
        self.assertEqual(lib.calls, 3)
        self.assertEqual(table[720001], (100, 720001, 501, 'S'))


if sys.platform == 'darwin':
    class DarwinKernelTests(unittest.TestCase):
        @staticmethod
        def kill(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

        def spawn_session(self):
            """A private session whose leader forks one member; both die with the test."""
            leader = subprocess.Popen(['/bin/sh', '-c', 'sleep 30 & echo $!; sleep 30'],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                                      start_new_session=True)
            member = int(leader.stdout.readline())
            leader.stdout.close()

            def reap():
                for pid in (member, leader.pid):
                    self.kill(pid)
                leader.wait()
            self.addCleanup(reap)
            return leader, member

        def test_snapshot_reads_every_process_without_starting_or_signalling_one(self):
            leader, member = self.spawn_session()
            forbidden = AssertionError('reading the process table started or signalled a process')
            with patch('core.connectors.claude.run_process', side_effect=forbidden), \
                 patch('core.connectors._process.Popen', side_effect=forbidden), \
                 patch('core.connectors.claude.subprocess.Popen', side_effect=forbidden), \
                 patch('os.kill', side_effect=forbidden):
                for reader in (claude._darwin_table, ClaudeConnector._process_table,
                               _process.ProcessLifecycle._process_table):
                    table = reader()
                    self.assertIsNotNone(table)
                    self.assertEqual(table[os.getpid()][:3], (os.getppid(), os.getpgrp(), os.getuid()))
                    self.assertEqual(table.sessions[os.getpid()], os.getsid(0))
                    # Members of a private session carry that exact session, like the Linux snapshot.
                    self.assertEqual((table[member][0], table.sessions[member]), (leader.pid, leader.pid))
                    self.assertEqual(table.sessions[leader.pid], leader.pid)
                    if os.getuid() != 0:
                        # Another user's process cannot be inspected; its session is still known.
                        self.assertEqual((table[1], table.sessions[1]), ((-1, -1, -1, '?'), 1))

        def test_zombie_is_listed_as_exited_until_reaped(self):
            leader = subprocess.Popen(['/bin/sleep', '30'], start_new_session=True)
            self.addCleanup(self.kill, leader.pid)
            table = _process.ProcessLifecycle._process_table()
            self.assertEqual((table[leader.pid][0], table[leader.pid][2], table.sessions[leader.pid]),
                             (os.getpid(), os.getuid(), leader.pid))
            # The exit is observed without reaping, so the leader stays a zombie as a CLI
            # child does between its exit and the connector's wait().
            queue = select.kqueue()
            queue.control([select.kevent(leader.pid, filter=select.KQ_FILTER_PROC,
                                         flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE,
                                         fflags=select.KQ_NOTE_EXIT)], 0, 0)
            os.kill(leader.pid, signal.SIGKILL)
            self.assertEqual(len(queue.control(None, 1, 10)), 1)
            self.assertIsNone(leader.returncode)
            table = _process.ProcessLifecycle._process_table()
            self.assertEqual((table[leader.pid], table.sessions[leader.pid]), ((-1, -1, -1, 'Z'), -1))
            with self.assertRaises(ProcessLookupError):
                ClaudeConnector._process_info(leader.pid)  # the identity read alone cannot tell a zombie
            leader.wait()
            self.assertNotIn(leader.pid, _process.ProcessLifecycle._process_table())

if __name__ == '__main__':
    unittest.main()
