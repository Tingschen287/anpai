#!/usr/bin/env python3
"""Headless checks for tests/ui/hand.py. No window, no service and no App process is started.

Every class names the review finding it proves:
- FrameLogTests: the trial must not hand the milestone frame log to the window.
- ProcessQueryTests: an unknown process state must refuse to start, never read as "nothing runs".
- ServiceLogTests: a failed dry run must not overwrite an earlier round's log.
- SignalTests: signals are recorded for the whole startup cycle, and nothing is stopped or
  removed before this round's App is confirmed gone.
- StopTests: --stop only reports "已退出" after this round's App is confirmed gone, and --force
  signals nothing but the PID this launcher recorded, and nothing at all when the state is unknown.

Run: PYTHONDONTWRITEBYTECODE=1 python3.12 tests/ui/hand_checks.py
"""
import contextlib
import ctypes
import errno
import io
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import hand

MILESTONE_FRAMES = hand.HERE / 'results' / 'LAST-FRAMES.jsonl'
FIXED_LOG = Path('/private/tmp/anpai-hand-service.log')
FIXTURE = '/private/tmp/anpai-hand-check'
# The one line --stop may print only after this round's App is confirmed gone.
CONFIRMED_EXIT = '已退出：本轮 App 进程已确认消失'
EXECUTABLE = FIXTURE + '/Anpai.app/Contents/MacOS/Anpai'


class FakeService:
    def __init__(self):
        self.closed = False
        self.data = Path('/private/tmp/anpai-hand-check/data')

    def app_env(self):
        # ANPAI_FRAME_LOG is the milestone value hand.launch must override.
        return {'ANPAI_TEST_MODE': '1', 'ANPAI_PACKAGE_TEST_MODE': '1',
                'ANPAI_DATA_DIR': str(self.data), 'ANPAI_API_PORT': '1',
                'ANPAI_WORKSPACE': str(self.data / 'workspace'), 'PYTHONDONTWRITEBYTECODE': '1',
                'ANPAI_FRAME_LOG': str(MILESTONE_FRAMES)}

    def close(self):
        self.closed = True


class FakeGate:
    def __init__(self):
        self.records = []

    def record(self, phase, now=None):
        self.records.append(phase)


def fixture_root(case):
    root = Path(tempfile.mkdtemp(prefix='anpai-hand-check-', dir='/private/tmp'))
    case.addCleanup(shutil.rmtree, root, ignore_errors=True)
    return root


class FrameLogTests(unittest.TestCase):
    """The window clears its frame log at startup, so it must never be the milestone's file."""

    def setUp(self):
        self.root = fixture_root(self)
        self.app = self.root / 'Anpai.app'
        self.app.mkdir()
        self.calls = []

    def fake_run(self, args, **kwargs):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 0, '', '')

    def environment(self, args):
        values = {}
        for index, value in enumerate(args):
            if value == '--env':
                key, _, item = args[index + 1].partition('=')
                values[key] = item
        return values

    def test_frame_log_goes_to_this_round_fixture(self):
        with mock.patch.object(hand.subprocess, 'run', self.fake_run):
            hand.launch(self.app, FakeService(), self.root / 'app.log', self.root / 'frames.jsonl')
        args = self.calls[0]
        self.assertEqual(self.environment(args)['ANPAI_FRAME_LOG'], str(self.root / 'frames.jsonl'))
        self.assertNotIn(str(MILESTONE_FRAMES), args)
        self.assertFalse([value for value in args if 'results' in value])

    def test_milestone_frame_log_is_refused_before_any_launch(self):
        for frame_log in (MILESTONE_FRAMES, self.root.parent / 'elsewhere.jsonl', Path('frames.jsonl')):
            with mock.patch.object(hand.subprocess, 'run', self.fake_run):
                with self.assertRaises(RuntimeError):
                    hand.launch(self.app, FakeService(), self.root / 'app.log', frame_log)
        self.assertEqual(self.calls, [])


class ProcessQueryTests(unittest.TestCase):
    """An unreadable process state refuses to start, exactly like the milestone run."""

    def fake_run(self, mapping):
        def run(args, **kwargs):
            for name, result in mapping.items():
                if args[0].endswith(name):
                    if isinstance(result, Exception):
                        raise result
                    return result
            raise AssertionError('unexpected command ' + str(args))
        return run

    def test_lsappinfo_failure_refuses(self):
        with mock.patch.object(hand.subprocess, 'run', self.fake_run({'lsappinfo': OSError('boom')})):
            with self.assertRaises(RuntimeError):
                hand.anpai_processes()

    def test_ps_failure_refuses(self):
        listed = subprocess.CompletedProcess([], 0, '', '')
        failed = subprocess.CompletedProcess([], 1, '', '')
        with mock.patch.object(hand.subprocess, 'run', self.fake_run({'lsappinfo': listed, 'ps': failed})):
            with self.assertRaises(RuntimeError):
                hand.anpai_processes()

    def test_unparsable_app_entry_refuses(self):
        listed = subprocess.CompletedProcess([], 0, 'bundleID="app.anpai.mac"\n\tpid = \n', '')
        empty = subprocess.CompletedProcess([], 0, '', '')
        with mock.patch.object(hand.subprocess, 'run', self.fake_run({'lsappinfo': listed, 'ps': empty})):
            with self.assertRaises(RuntimeError):
                hand.anpai_processes()

    def test_default_service_running_is_unknown_not_false(self):
        failed = subprocess.CompletedProcess([], 1, '', '')
        for result in (OSError('boom'), failed):
            with mock.patch.object(hand.subprocess, 'run', self.fake_run({'ps': result})):
                self.assertIsNone(hand.default_service_running())

    def test_require_no_app_refuses_every_unknown_state(self):
        def unknown():
            raise RuntimeError('无法查询已运行的 App')

        cases = [
            (unknown, lambda: False),
            (lambda: {}, lambda: None),
            (lambda: {7: EXECUTABLE}, lambda: False),
            (lambda: {}, lambda: True),
        ]
        for processes, service in cases:
            with mock.patch.object(hand, 'anpai_processes', processes), \
                    mock.patch.object(hand, 'default_service_running', service):
                with self.assertRaises(RuntimeError):
                    hand.require_no_app()

    def test_require_no_app_passes_only_when_nothing_runs(self):
        with mock.patch.object(hand, 'anpai_processes', lambda: {}), \
                mock.patch.object(hand, 'default_service_running', lambda: False):
            self.assertIsNone(hand.require_no_app())

    def test_unknown_process_state_is_not_gone(self):
        class Stub:
            def __init__(self, number):
                self.number = number

            def proc_pidpath(self, pid, buffer, size):
                ctypes.set_errno(self.number)
                return -1

        saved = hand._libproc
        self.addCleanup(setattr, hand, '_libproc', saved)
        hand._libproc = Stub(errno.EPERM)
        with self.assertRaises(RuntimeError):
            hand.process_executable(4242)
        hand._libproc = Stub(errno.ESRCH)
        self.assertIsNone(hand.process_executable(4242))

    def test_the_kernel_start_time_identifies_a_live_process(self):
        # The offsets are read off this platform's struct, so the real kernel is asked here.
        pid = os.getpid()
        start = hand.process_start_time(pid)
        self.assertIsInstance(start, tuple)
        self.assertEqual(len(start), 2)
        self.assertTrue(hand.same_process(pid, hand.process_executable(pid), start))
        self.assertFalse(hand.same_process(pid, hand.process_executable(pid), (start[0] - 1, start[1])))
        self.assertFalse(hand.same_process(pid, '/other', start))
        finished = subprocess.Popen(['/usr/bin/true'])
        finished.wait()
        self.assertIsNone(hand.process_start_time(finished.pid))

    def test_stop_sends_nothing_when_the_app_state_is_unknown(self):
        state = {'app_pid': 4242, 'app_executable': EXECUTABLE, 'fixture': FIXTURE,
                 'app_start': list(START)}
        kills = []
        with mock.patch.object(hand, 'read_state', lambda: state), \
                mock.patch.object(hand, 'process_executable',
                                  mock.Mock(side_effect=RuntimeError('无法确认进程状态'))), \
                mock.patch.object(hand, 'open_watch_queue', FakeQueue), \
                mock.patch.object(hand, 'anpai_processes', lambda **kwargs: {}), \
                mock.patch.object(hand.os, 'kill', lambda *args: kills.append(args)):
            self.assertEqual(hand.stop_running_trial(), 1)
        self.assertEqual(kills, [])


class ServiceLogTests(unittest.TestCase):
    """A failed dry run keeps its own private log instead of overwriting a fixed path."""

    def test_each_failure_keeps_its_own_private_log(self):
        existed = FIXED_LOG.exists()
        before = FIXED_LOG.read_bytes() if existed else b'earlier round\n'
        if not existed:
            FIXED_LOG.write_bytes(before)
            self.addCleanup(FIXED_LOG.unlink, missing_ok=True)
        kept = []
        for tail in (b'first round\n', b'second round\n'):
            root = fixture_root(self)
            (root / 'service.log').write_bytes(b'x' * 10 + tail)
            path = hand.keep_service_log(root)
            self.addCleanup(path.unlink, missing_ok=True)
            kept.append(path)
            self.assertEqual(path.read_bytes()[-len(tail):], tail)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(len(set(kept)), 2)
        self.assertNotIn(FIXED_LOG, kept)
        self.assertEqual(FIXED_LOG.read_bytes(), before)

    def test_no_log_keeps_nothing(self):
        self.assertIsNone(hand.keep_service_log(fixture_root(self)))


class SignalTests(unittest.TestCase):
    """Signals cover the whole startup cycle; nothing is cleaned up before the App is gone."""

    def test_signals_are_recorded_for_the_whole_cycle_and_restored(self):
        before = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
        with hand.Signals() as signals:
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGINT)
            self.assertEqual(signals.received, [signal.SIGTERM, signal.SIGINT])
            with self.assertRaises(hand.Interrupted):
                signals.check()
        for number, handler in before.items():
            self.assertIs(signal.getsignal(number), handler)

    def test_signal_before_the_pid_still_quits_an_app_that_started(self):
        alive = {4242: True}
        kills = []

        def processes():
            return {pid: EXECUTABLE for pid, running in alive.items() if running}

        def executable_of(pid):
            return EXECUTABLE if alive.get(pid) else None

        def kill(pid, signum):
            kills.append((pid, signum))
            alive[pid] = False

        with mock.patch.object(hand, 'anpai_processes', processes), \
                mock.patch.object(hand, 'process_executable', executable_of), \
                mock.patch.object(hand, 'process_start_time',
                                  lambda pid: START if alive.get(pid) else None), \
                mock.patch.object(hand, 'open_watch_queue',
                                  lambda: FakeQueue(gone=lambda pid: not alive.get(pid))), \
                mock.patch.object(hand, 'signal_process', kill), \
                mock.patch.object(hand.time, 'sleep', lambda _seconds: None):
            signals = hand.Signals()
            signals.received.append(signal.SIGINT)
            self.assertTrue(hand.quiesce(EXECUTABLE, None, signals))
        self.assertEqual(kills, [(4242, signal.SIGTERM)])

    def test_waiting_never_asks_the_window_to_quit_by_itself(self):
        alive = {4242: True}
        kills = []

        def processes():
            return {pid: EXECUTABLE for pid, running in alive.items() if running}

        def executable_of(pid):
            return EXECUTABLE if alive.get(pid) else None

        def window_quits(_seconds):
            alive[4242] = False

        with mock.patch.object(hand, 'anpai_processes', processes), \
                mock.patch.object(hand, 'process_executable', executable_of), \
                mock.patch.object(hand, 'process_start_time',
                                  lambda pid: START if alive.get(pid) else None), \
                mock.patch.object(hand, 'open_watch_queue',
                                  lambda: FakeQueue(gone=lambda pid: not alive.get(pid))), \
                mock.patch.object(hand, 'signal_process', lambda pid, signum: kills.append((pid, signum))), \
                mock.patch.object(hand.time, 'sleep', window_quits):
            self.assertTrue(hand.wait_for_exit(4242, EXECUTABLE, hand.Signals()))
        self.assertEqual(kills, [])

    def test_unknown_state_keeps_the_service_and_the_fixture(self):
        root, service, gate = fixture_root(self), FakeService(), FakeGate()
        with mock.patch.object(hand, 'anpai_processes',
                               mock.Mock(side_effect=RuntimeError('无法查询已运行的 App'))):
            settled = hand.settle_round(root=root, service=service, gate=gate, started=True,
                                        executable=EXECUTABLE, pid=None, signals=hand.Signals())
        self.assertFalse(settled)
        self.assertTrue(root.exists())
        self.assertFalse(service.closed)
        self.assertEqual(gate.records, [])

    def test_confirmed_gone_cleans_up_and_records_the_cooldown(self):
        root, service, gate = fixture_root(self), FakeService(), FakeGate()
        with mock.patch.object(hand, 'anpai_processes', lambda: {}), \
                mock.patch.object(hand, 'process_executable', lambda pid: None), \
                mock.patch.object(hand, 'clear_state', lambda fixture: None):
            settled = hand.settle_round(root=root, service=service, gate=gate, started=True,
                                        executable=EXECUTABLE, pid=4242, signals=hand.Signals())
        self.assertTrue(settled)
        self.assertFalse(root.exists())
        self.assertTrue(service.closed)
        self.assertEqual(gate.records, ['complete'])

    def test_a_round_that_never_started_records_no_cooldown(self):
        root, service, gate = fixture_root(self), FakeService(), FakeGate()
        with mock.patch.object(hand, 'anpai_processes', lambda: {}), \
                mock.patch.object(hand, 'clear_state', lambda fixture: None):
            settled = hand.settle_round(root=root, service=service, gate=gate, started=False,
                                        executable=EXECUTABLE, pid=None, signals=hand.Signals())
        self.assertTrue(settled)
        self.assertEqual(gate.records, [])


START = (1797500000, 123456)


class FakeEvent:
    def __init__(self, ident):
        self.ident = ident
        self.filter = hand.select.KQ_FILTER_PROC


class FakeQueue:
    """A kqueue stand-in: it fires once when a test sets `fired`, like a NOTE_EXIT knote."""

    def __init__(self, gone=None, fired=False):
        self.gone = gone or (lambda pid: False)
        self.fired = fired
        self.pid = None
        self.closed = False

    def control(self, changes, maxevents, timeout=0):
        if changes is not None:
            self.pid = changes[0].ident
            return []
        if self.fired or self.gone(self.pid):
            self.fired = False
            return [FakeEvent(self.pid)]
        return []

    def close(self):
        self.closed = True


class Clock:
    """A monotonic clock that only moves when the code under test sleeps."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class StopTests(unittest.TestCase):
    """--stop waits for a real exit; --force touches only this round's recorded PID."""

    def setUp(self):
        self.state = {'app_pid': 4242, 'app_executable': EXECUTABLE, 'fixture': FIXTURE,
                      'app_start': list(START)}
        self.kills = []
        self.asked = []
        self.clock = Clock()
        self.queue = FakeQueue()

    def kill(self, pid, signum):
        self.kills.append((pid, signum, self.clock.now))

    def run_stop(self, *, executable_of, processes, force=False, state=None, start_of=None,
                 queue=None, kill=None):
        output = io.StringIO()
        self.queue = queue or FakeQueue()
        tables = processes if isinstance(processes, mock.Mock) else (lambda **kwargs: processes())
        send = kill or self.kill
        with mock.patch.object(hand, 'read_state', lambda: state or self.state), \
                mock.patch.object(hand, 'process_executable', executable_of), \
                mock.patch.object(hand, 'process_start_time', start_of or (lambda pid: START)), \
                mock.patch.object(hand, 'open_watch_queue', lambda: self.queue), \
                mock.patch.object(hand, 'anpai_processes', tables), \
                mock.patch.object(hand, 'signal_process', send), \
                mock.patch.object(hand.time, 'monotonic', self.clock.monotonic), \
                mock.patch.object(hand.time, 'sleep', self.clock.sleep), \
                contextlib.redirect_stdout(output):
            code = hand.force_stop_running_trial() if force else hand.stop_running_trial()
        return code, output.getvalue()

    def test_a_blocked_app_fails_with_the_popup_message(self):
        code, output = self.run_stop(executable_of=lambda pid: EXECUTABLE,
                                     processes=lambda: {4242: EXECUTABLE})
        self.assertEqual(code, 1)
        self.assertEqual([(pid, signum) for pid, signum, _ in self.kills], [(4242, signal.SIGTERM)])
        self.assertIn('App 没有退出', output)
        self.assertIn('hand.py --stop --force', output)
        self.assertNotIn(CONFIRMED_EXIT, output)
        self.assertGreaterEqual(self.clock.now, hand.STOP_WAIT)

    def test_stop_reports_exit_only_after_the_app_is_confirmed_gone(self):
        alive = {4242: True}

        def executable_of(pid):
            self.asked.append(pid)
            return EXECUTABLE if alive.get(pid) else None

        def processes():
            return {pid: EXECUTABLE for pid, running in alive.items() if running}

        def kill(pid, signum):
            self.kill(pid, signum)
            alive[pid] = False

        code, output = self.run_stop(executable_of=executable_of, processes=processes, kill=kill,
                                     queue=FakeQueue(gone=lambda pid: not alive.get(pid)))
        self.assertEqual(code, 0)
        self.assertIn(CONFIRMED_EXIT, output)
        self.assertEqual([(pid, signum) for pid, signum, _ in self.kills], [(4242, signal.SIGTERM)])

    def test_unknown_process_table_during_the_wait_is_not_an_exit(self):
        def processes():
            raise RuntimeError('无法查询已运行的 App')

        code, output = self.run_stop(executable_of=lambda pid: EXECUTABLE, processes=processes)
        self.assertEqual(code, 1)
        self.assertIn('不当作已退出', output)
        self.assertNotIn(CONFIRMED_EXIT, output)
        self.assertEqual([(pid, signum) for pid, signum, _ in self.kills], [(4242, signal.SIGTERM)])

    def test_stop_sends_nothing_when_the_pid_was_reused_before_the_signal(self):
        # The first check passes; by the time the signal is due the PID names another process.
        reads = []

        def executable_of(pid):
            reads.append(pid)
            return EXECUTABLE if len(reads) == 1 else '/other'

        code, output = self.run_stop(executable_of=executable_of, processes=lambda: {})
        self.assertEqual(code, 1)
        self.assertEqual(self.kills, [])
        self.assertIn(hand.IDENTITY_MESSAGE, output)

    def test_stop_sends_nothing_when_only_the_start_time_changed(self):
        # Same PID, same path, different process: only the start time tells them apart.
        reads = []

        def start_of(pid):
            reads.append(pid)
            return START if len(reads) == 1 else (START[0] + 1, START[1])

        code, output = self.run_stop(executable_of=lambda pid: EXECUTABLE, processes=lambda: {},
                                     start_of=start_of)
        self.assertEqual(code, 1)
        self.assertEqual(self.kills, [])
        self.assertIn(hand.IDENTITY_MESSAGE, output)

    def test_force_signals_only_this_rounds_recorded_pid(self):
        alive = {4242: True, 7777: True}

        def executable_of(pid):
            self.asked.append(pid)
            return EXECUTABLE if alive.get(pid) else None

        def kill(pid, signum):
            self.kill(pid, signum)
            if signum == signal.SIGKILL:
                alive[pid] = False

        tables = mock.Mock(return_value={4242: EXECUTABLE, 7777: EXECUTABLE})
        code, _ = self.run_stop(executable_of=executable_of, processes=tables, force=True, kill=kill,
                                queue=FakeQueue(gone=lambda pid: not alive.get(pid)))
        self.assertEqual(code, 0)
        self.assertEqual([(pid, signum) for pid, signum, _ in self.kills],
                         [(4242, signal.SIGTERM), (4242, signal.SIGKILL)])
        # SIGKILL comes only after the grace period, and no other PID is ever looked at or signalled.
        self.assertGreaterEqual(self.kills[1][2] - self.kills[0][2], hand.FORCE_GRACE)
        self.assertEqual(set(self.asked), {4242})
        tables.assert_not_called()

    def test_force_does_not_kill_a_reused_pid_after_the_grace_period(self):
        # SIGTERM goes to this round's App; five seconds later the PID belongs to another process.
        reads = []

        def start_of(pid):
            reads.append(pid)
            return START if len(reads) <= 2 else (START[0] + 1, START[1])

        code, output = self.run_stop(executable_of=lambda pid: EXECUTABLE, processes=lambda: {},
                                     force=True, start_of=start_of)
        self.assertEqual(code, 1)
        self.assertEqual([(pid, signum) for pid, signum, _ in self.kills], [(4242, signal.SIGTERM)])
        self.assertIn(hand.IDENTITY_MESSAGE, output)
        self.assertIn('未发 SIGKILL', output)

    def test_force_sends_nothing_when_the_identity_cannot_be_read(self):
        unknown = mock.Mock(side_effect=RuntimeError('无法确认进程启动时间'))
        code, output = self.run_stop(executable_of=lambda pid: EXECUTABLE, processes=lambda: {},
                                     force=True, start_of=unknown)
        self.assertEqual(code, 1)
        self.assertEqual(self.kills, [])
        self.assertIn('未发任何信号', output)

    def test_force_does_not_escalate_when_the_start_time_turns_unknown(self):
        reads = []

        def start_of(pid):
            reads.append(pid)
            if len(reads) <= 2:
                return START
            raise RuntimeError('无法确认进程启动时间')

        code, output = self.run_stop(executable_of=lambda pid: EXECUTABLE, processes=lambda: {},
                                     force=True, start_of=start_of)
        self.assertEqual(code, 1)
        self.assertEqual([(pid, signum) for pid, signum, _ in self.kills], [(4242, signal.SIGTERM)])
        self.assertIn('不再发信号', output)

    def test_nothing_is_signalled_once_the_watched_process_has_exited(self):
        # The kernel reports the original process gone; the PID now belongs to something else.
        code, _ = self.run_stop(executable_of=lambda pid: '/other', processes=lambda: {}, force=True,
                                queue=FakeQueue(fired=True))
        self.assertEqual(code, 0)
        self.assertEqual(self.kills, [])

    def test_stop_does_not_report_exit_while_the_bundle_still_runs(self):
        # The recorded PID is gone, but another process of this round's bundle is still running.
        code, output = self.run_stop(executable_of=lambda pid: None,
                                     processes=lambda: {7777: EXECUTABLE},
                                     queue=FakeQueue(fired=True))
        self.assertEqual(code, 1)
        self.assertEqual(self.kills, [])
        self.assertIn(hand.IDENTITY_MESSAGE, output)
        self.assertNotIn(CONFIRMED_EXIT, output)

    def test_the_wait_is_bounded_by_the_remaining_time(self):
        # A slow process table must not stretch the 30 second wait.
        def slow(timeout=10):
            self.clock.now += min(9.0, timeout)
            return {4242: EXECUTABLE}

        code, _ = self.run_stop(executable_of=lambda pid: EXECUTABLE,
                                processes=mock.Mock(side_effect=slow))
        self.assertEqual(code, 1)
        self.assertLessEqual(self.clock.now, hand.STOP_WAIT + hand.POLL_INTERVAL)

    def test_force_refuses_a_path_outside_this_rounds_bundle(self):
        for state in ({'app_pid': 4242, 'app_executable': '/Applications/Anpai.app/Contents/MacOS/Anpai',
                       'fixture': FIXTURE, 'app_start': list(START)},
                      {'app_pid': 4242, 'app_executable': EXECUTABLE, 'fixture': '/Users/someone/Anpai',
                       'app_start': list(START)},
                      {'app_pid': 4242, 'app_executable': EXECUTABLE, 'fixture': FIXTURE}):
            code, _ = self.run_stop(executable_of=mock.Mock(side_effect=AssertionError('must not look')),
                                    processes=mock.Mock(side_effect=AssertionError('must not look')),
                                    force=True, state=state)
            self.assertEqual(code, 1)
        self.assertEqual(self.kills, [])


    def test_unknown_state_during_the_wait_is_not_an_exit(self):
        seen = []

        def executable_of(pid):
            seen.append(pid)
            # The identity is checked twice before SIGTERM, then the wait reads the path again.
            if len(seen) <= 2:
                return EXECUTABLE
            raise RuntimeError('无法确认进程状态')

        code, output = self.run_stop(executable_of=executable_of, processes=lambda: {4242: EXECUTABLE})
        self.assertEqual(code, 1)
        self.assertIn('不当作已退出', output)
        self.assertNotIn(CONFIRMED_EXIT, output)
        self.assertEqual([(pid, signum) for pid, signum, _ in self.kills], [(4242, signal.SIGTERM)])

    def test_force_sends_nothing_when_the_state_is_unknown(self):
        unknown = mock.Mock(side_effect=RuntimeError('无法确认进程状态'))
        code, _ = self.run_stop(executable_of=unknown, processes=lambda: {4242: EXECUTABLE}, force=True)
        self.assertEqual(code, 1)
        self.assertEqual(self.kills, [])
        self.assertEqual(unknown.call_count, 1)

    def test_force_does_not_escalate_when_the_state_turns_unknown(self):
        seen = []

        def executable_of(pid):
            seen.append(pid)
            # Initial and pre-SIGTERM checks pass; the pre-SIGKILL path read fails.
            if len(seen) <= 2:
                return EXECUTABLE
            raise RuntimeError('无法确认进程状态')

        code, _ = self.run_stop(executable_of=executable_of, processes=lambda: {4242: EXECUTABLE},
                                force=True)
        self.assertEqual(code, 1)
        self.assertEqual([(pid, signum) for pid, signum, _ in self.kills], [(4242, signal.SIGTERM)])

    def test_wrong_kernel_structure_size_refuses_to_signal(self):
        info = hand.ProcBSDInfo()
        info.pbi_start_tvsec, info.pbi_start_tvusec = START
        self.assertEqual(ctypes.sizeof(info), 136)

        for written in (ctypes.sizeof(info) - 1, 152):
            class Stub:
                def proc_pidinfo(self, pid, flavor, argument, buffer, size):
                    if size < 152:
                        raise AssertionError('buffer cannot detect the larger layout')
                    ctypes.memmove(buffer, ctypes.byref(info), ctypes.sizeof(info))
                    return written

            output = io.StringIO()
            with self.subTest(written=written), \
                    mock.patch.object(hand, '_libproc', Stub()), \
                    mock.patch.object(hand, 'read_state', return_value=self.state), \
                    mock.patch.object(hand, 'process_executable', return_value=EXECUTABLE), \
                    mock.patch.object(hand, 'open_watch_queue', return_value=FakeQueue()), \
                    mock.patch.object(hand, 'signal_process') as send, \
                    contextlib.redirect_stdout(output):
                self.assertEqual(hand.force_stop_running_trial(), 1)
                send.assert_not_called()
                self.assertIn('结构大小不符', output.getvalue())

    def test_start_time_uses_both_full_64_bit_fields(self):
        info = hand.ProcBSDInfo()
        expected = (2**32 + 123, 123456)
        info.pbi_start_tvsec, info.pbi_start_tvusec = expected

        class Stub:
            def proc_pidinfo(self, pid, flavor, argument, buffer, size):
                ctypes.memmove(buffer, ctypes.byref(info), ctypes.sizeof(info))
                return ctypes.sizeof(info)

        with mock.patch.object(hand, '_libproc', Stub()), \
                mock.patch.object(hand.time, 'time', return_value=expected[0]):
            self.assertEqual(hand.process_start_time(4242), expected)
            info.pbi_start_tvusec = 2**32 + expected[1]
            with self.assertRaises(RuntimeError):
                hand.process_start_time(4242)

    def test_unavailable_or_unregistered_kqueue_refuses_to_signal(self):
        class BrokenQueue(FakeQueue):
            def control(self, changes, maxevents, timeout=0):
                if changes is not None:
                    raise OSError(errno.EPERM, 'registration failed')
                return super().control(changes, maxevents, timeout)

        for force in (False, True):
            for failure in ('create', 'register'):
                queue = BrokenQueue()
                factory = (mock.Mock(side_effect=OSError(errno.EMFILE, 'kqueue unavailable'))
                           if failure == 'create' else mock.Mock(return_value=queue))
                output = io.StringIO()
                with self.subTest(force=force, failure=failure), \
                        mock.patch.object(hand.select, 'kqueue', factory), \
                        mock.patch.object(hand, 'read_state', return_value=self.state), \
                        mock.patch.object(hand, 'process_executable', return_value=EXECUTABLE) as path, \
                        mock.patch.object(hand, 'process_start_time', return_value=START), \
                        mock.patch.object(hand, 'signal_process') as send, \
                        contextlib.redirect_stdout(output):
                    code = hand.force_stop_running_trial() if force else hand.stop_running_trial()
                    self.assertEqual(code, 1)
                    self.assertIn('无法监听进程退出', output.getvalue())
                    self.assertIn('未发任何信号', output.getvalue())
                    path.assert_not_called()
                    send.assert_not_called()
                if failure == 'register':
                    self.assertTrue(queue.closed)

    def test_exit_during_identity_check_blocks_sigterm(self):
        for force in (False, True):
            queue, reads = FakeQueue(), []

            def start_of(pid):
                reads.append(pid)
                if len(reads) == 2:
                    queue.fired = True
                return START

            with self.subTest(force=force):
                code, output = self.run_stop(executable_of=lambda pid: EXECUTABLE, processes=lambda: {},
                                             force=force, start_of=start_of, queue=queue)
                self.assertEqual(code, 1)
                self.assertEqual(len(reads), 2)
                self.assertEqual(self.kills, [])
                self.assertIn(hand.IDENTITY_MESSAGE, output)

    def test_exit_during_identity_check_blocks_sigkill(self):
        queue, reads = FakeQueue(), []

        def start_of(pid):
            reads.append(pid)
            if len(reads) == 3:
                queue.fired = True
            return START

        code, output = self.run_stop(executable_of=lambda pid: EXECUTABLE, processes=lambda: {},
                                     force=True, start_of=start_of, queue=queue)
        self.assertEqual(code, 1)
        self.assertEqual(len(reads), 3)
        self.assertEqual([(pid, signum) for pid, signum, _ in self.kills], [(4242, signal.SIGTERM)])
        self.assertIn('未发 SIGKILL', output)


if __name__ == '__main__':
    unittest.main(verbosity=2)
