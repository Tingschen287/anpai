"""Identity-checked lifecycle for connector subprocesses and their descendants."""
from dataclasses import dataclass
import ctypes
import errno
import os
from pathlib import Path
import selectors
import signal
from subprocess import SubprocessError, TimeoutExpired, run as run_process
import sys
import threading
import time


@dataclass(frozen=True)
class _Process:
    pid: int
    parent: int
    group: int
    session: int
    uid: int
    started: tuple[int, ...]


def _process_key(info):
    return info.pid, info.started, info.uid


class _ProcessTable(dict):
    sessions = None


class ProcessLifecycle:
    def _poll(self, turn):
        with self.gate.lock:
            return turn.process.poll()

    def _verify_root(self, turn):
        """Call under gate.lock; only an unreaped, anchored private group is safe."""
        proc, anchor = turn.process, turn.root_identity
        if anchor is None or proc.poll() is not None:
            raise ProcessLookupError(errno.ESRCH, 'root unavailable or already reaped')
        if (anchor.pid != proc.pid or anchor.group != proc.pid or anchor.session != proc.pid
                or anchor.group <= 1 or anchor.session <= 1
                or anchor.group == os.getpgrp() or anchor.session == os.getsid(0)):
            raise PermissionError(errno.EPERM, 'unsafe root process group or session')
        current = self._process_info(proc.pid)
        if (current.pid, current.started, current.uid, current.group, current.session) != (
                anchor.pid, anchor.started, anchor.uid, anchor.group, anchor.session):
            raise ProcessLookupError(errno.ESRCH, 'root identity changed')

    def _kill(self, turn):
        from .claude import Turn
        with self.gate.lock:
            try:
                if turn.root_identity is None and type(turn) is not Turn:
                    # ACP inherits this cleanup method but has its own launcher.
                    # Hold Popen's wait lock so its still-unreaped child PID cannot
                    # be recycled between the parent/group check and the signal.
                    from .acp import ACPConnector, _Turn
                    if isinstance(self, ACPConnector) and type(turn) is _Turn:
                        proc = turn.process
                        with proc._waitpid_lock:
                            if proc.returncode is not None:
                                return
                            info = self._process_info(proc.pid)
                            if (info.parent != os.getpid() or info.uid != os.getuid()
                                    or info.group != proc.pid or info.session != proc.pid
                                    or info.group <= 1 or info.session <= 1
                                    or info.group == os.getpgrp() or info.session == os.getsid(0)):
                                raise PermissionError(errno.EPERM, 'unsafe ACP process group or session')
                            os.killpg(proc.pid, signal.SIGKILL)
                        return
                self._verify_root(turn)
                os.killpg(turn.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    @staticmethod
    def _stopped(turn):
        # A Linux zombie can keep a process group allocated after all of its
        # members have stopped executing, until its parent reaps it.
        table = ProcessLifecycle._process_table()
        return table is not None and not any(
            group == turn.process.pid and not state.startswith('Z')
            for _, group, _, state in table.values())

    @classmethod
    def _process_table(cls):
        """Read ancestry and groups without using executable names as identity."""
        try:
            fields = 'pid=,ppid=,pgid=,uid=,stat='
            with_sessions = sys.platform.startswith('linux')
            if with_sessions:
                fields += ',sess='
            proc = run_process(['ps', '-axo', fields],
                                  capture_output=True, text=True, check=True, timeout=2,
                                  env={**os.environ, 'LC_ALL': 'C'})
            table = _ProcessTable() if with_sessions else {}
            if with_sessions:
                table.sessions = {}
            for line in proc.stdout.splitlines():
                if with_sessions:
                    pid, parent, group, uid, state, session = line.split()
                else:
                    pid, parent, group, uid, state = line.split()
                table[int(pid)] = (int(parent), int(group), int(uid), state)
                if with_sessions:
                    table.sessions[int(pid)] = int(session)
            return table
        except (OSError, SubprocessError, ValueError, IndexError):
            return None

    @staticmethod
    def _process_info(pid):
        """Read a PID's kernel start time, so a recycled PID is never a target."""
        if sys.platform.startswith('linux'):
            try:
                value = Path(f'/proc/{pid}/stat').read_text()
                fields = value[value.rfind(')') + 2:].split()
                return _Process(pid, int(fields[1]), int(fields[2]), int(fields[3]),
                                os.stat(f'/proc/{pid}').st_uid, (int(fields[19]),))
            except FileNotFoundError:
                raise ProcessLookupError(errno.ESRCH, 'process exited') from None
        if sys.platform == 'darwin':
            class BSDInfo(ctypes.Structure):
                _fields_ = [*((name, ctypes.c_uint32) for name in
                              ('flags', 'status', 'xstatus', 'pid', 'ppid', 'uid', 'gid',
                               'ruid', 'rgid', 'svuid', 'svgid', 'reserved')),
                            ('comm', ctypes.c_char * 16), ('name', ctypes.c_char * 32),
                            *((name, ctypes.c_uint32) for name in
                              ('nfiles', 'pgid', 'pjobc', 'tdev', 'tpgid')),
                            ('nice', ctypes.c_int32), ('sec', ctypes.c_uint64),
                            ('usec', ctypes.c_uint64)]
            lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
            lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                         ctypes.c_void_p, ctypes.c_int]
            lib.proc_pidinfo.restype = ctypes.c_int
            info = BSDInfo()
            ctypes.set_errno(0)
            if lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)) != ctypes.sizeof(info):
                raise OSError(ctypes.get_errno() or errno.EIO, 'cannot inspect process')
            if info.pid != pid:
                raise OSError(errno.ESRCH, 'process identity changed')
            return _Process(pid, info.ppid, info.pgid, os.getsid(pid), info.uid,
                            (info.sec, info.usec))
        raise OSError(errno.ENOTSUP, 'process identity unavailable')

    @classmethod
    def _session_processes(cls, sessions, table):
        """Find live members of the private sessions, including reparented children."""
        snapshot = getattr(table, 'sessions', None)
        if snapshot is not None:
            if set(snapshot) != set(table):
                return None
            return {pid for pid, (_, _, _, state) in table.items()
                    if not state.startswith('Z') and snapshot.get(pid) in sessions}
        members = set()
        try:
            for pid, (_, _, _, state) in table.items():
                if state.startswith('Z'):
                    continue
                try:
                    if os.getsid(pid) in sessions:
                        members.add(pid)
                except ProcessLookupError:
                    # A hidden process can also appear absent to getsid.
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        continue
                    except PermissionError:
                        pass
                    # An extant process may have become a zombie since ps.
                    refreshed = cls._process_table()
                    if refreshed is None:
                        return None
                    entry = refreshed.get(pid)
                    if entry is not None and entry[3].startswith('Z'):
                        continue
                    if entry is None:
                        try:
                            os.kill(pid, 0)
                        except ProcessLookupError:
                            continue
                    return None
            return members
        except OSError:
            return None

    def _sample_descendants(self, turn):
        """Under gate.lock, retain verified identities, including later orphans."""
        table = self._process_table()
        root = turn.process.pid
        if table is None or root not in table:
            return None
        try:
            self._verify_root(turn)
            root_info = self._process_info(root)
            snapshot = {root: root_info}

            def inspect(pid):
                parent, group, uid, state = table[pid]
                if state.startswith('Z'):
                    return None
                try:
                    info = self._process_info(pid)
                except PermissionError:
                    turn.observation_error = 'background_permission_denied'
                    raise
                except OSError as error:
                    if error.errno == errno.ESRCH:
                        return None
                    turn.observation_error = 'background_snapshot_unavailable'
                    raise
                if (info.parent, info.group, info.uid) != (parent, group, uid):
                    raise ValueError('process table changed during sampling')
                return info

            # Previously observed processes can be reparented or create a new
            # session. Their original identity, not their current parent, anchors them.
            for identity, old in list(turn.observed_descendants.items()):
                pid = old.pid
                if pid not in table:
                    continue
                info = inspect(pid)
                if info is None:
                    continue
                if (info.started, info.uid) != (old.started, old.uid):
                    continue
                snapshot[pid] = info
                turn.observed_descendants[identity] = info

            pending = set(table) - set(snapshot)
            while True:
                children = [pid for pid in pending if table[pid][0] in snapshot]
                if not children:
                    break
                for pid in children:
                    pending.remove(pid)
                    try:
                        info = inspect(pid)
                    except (OSError, ValueError, IndexError):
                        if table[pid][2] == root_info.uid:
                            raise
                        # An unreadable child owned by another user may still
                        # belong to the turn. Do not signal it by numeric PID.
                        turn.observation_error = (turn.observation_error or
                                                  'background_snapshot_unavailable')
                        continue
                    if info is None:
                        continue
                    parent = snapshot[info.parent]
                    if info.started < parent.started:
                        turn.observation_error = 'background_ancestry_unverified'
                        continue
                    snapshot[pid] = info
                    turn.observed_descendants[_process_key(info)] = info
            return table, snapshot
        except (OSError, ValueError, IndexError, KeyError):
            return None

    def _descendant_groups(self, turn):
        """Snapshot current and previously observed descendants before SIGINT."""
        sampled = self._sample_descendants(turn)
        if sampled is None:
            return None
        table, current = sampled
        root = turn.process.pid
        snapshot = {_process_key(current[root]): current[root]} | turn.observed_descendants
        try:
            if current[root] != turn.root_identity:
                return None
            # The root owns a private session, so an orphan still in that
            # session belongs to this turn even if sampling missed its parent.
            root_info = current[root]
            root_members = self._session_processes({root_info.session}, table)
            if root_members is None:
                return None
            for pid in root_members - {info.pid for info in snapshot.values()}:
                parent, group, uid, state = table[pid]
                try:
                    info = self._process_info(pid)
                except OSError as error:
                    if uid == root_info.uid:
                        if isinstance(error, ProcessLookupError):
                            continue
                        raise
                    # Keep the session member unverified. The root may still
                    # receive SIGINT, but the turn cannot settle interrupted.
                    turn.observation_error = ('background_permission_denied'
                                              if isinstance(error, PermissionError)
                                              else 'background_snapshot_unavailable')
                    continue
                if (state.startswith('Z') or info.session != root_info.session or
                        uid != info.uid or
                        info.group != group or info.started < root_info.started):
                    return None
                snapshot[_process_key(info)] = info
            groups = {info.group for info in snapshot.values()}
            if not groups or any(group <= 1 for group in groups):
                return None
            members = self._session_processes({info.session for info in snapshot.values()}, table)
            if members is None:
                return None
            # A pre-existing orphan in a private session cannot be killed
            # without the parent chain that proves it belongs to this turn.
            pids = {info.pid for info in snapshot.values()}
            turn.unverified_processes = frozenset(members - pids)
            turn.cancel_snapshot = snapshot
            return frozenset(groups), frozenset(pids)
        except (OSError, ValueError, IndexError):
            return None

    def _inspect_cancelled(self, turn):
        """Return still-live owned PIDs and any reason stop cannot be verified."""
        snapshot = turn.cancel_snapshot
        table = self._process_table()
        if snapshot is None or table is None:
            return set(), turn.snapshot_error or 'background_snapshot_unavailable'
        alive, issue = set(), turn.observation_error
        for identity, previous in snapshot.items():
            pid = previous.pid
            entry = table.get(pid)
            if entry is not None and entry[3].startswith('Z'):
                continue  # A zombie cannot execute or write.
            try:
                current = self._process_info(pid)
            except PermissionError:
                issue = issue or 'background_permission_denied'
                continue
            except OSError as error:
                if error.errno == errno.ESRCH:
                    # A masked process may also look absent in /proc or libproc.
                    # Signal 0 is an existence check, never a delivered signal;
                    # do not probe the reaped root PID even this way.
                    if pid == turn.process.pid:
                        if turn.process.returncode is None:
                            issue = issue or 'process_exit_unconfirmed'
                        continue
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        continue
                    except PermissionError:
                        issue = issue or 'background_permission_denied'
                    except OSError:
                        issue = issue or 'background_snapshot_unavailable'
                    else:
                        issue = issue or 'background_snapshot_unavailable'
                    continue
                issue = issue or 'background_snapshot_unavailable'
                continue
            except (ValueError, IndexError):
                issue = issue or 'background_snapshot_unavailable'
                continue
            if current.started != previous.started or current.uid != previous.uid:
                issue = issue or 'background_identity_changed'
                continue
            if entry is None:
                # Absence from ps alone is not proof of exit: a process may be
                # hidden or its state unreadable. Keep it owned but unconfirmed.
                issue = issue or 'background_snapshot_unavailable'
            alive.add(identity)
        sessions = {info.session for info in snapshot.values()}
        members = self._session_processes(sessions, table)
        if members is None:
            return alive, issue or 'background_snapshot_unavailable'
        descendants = {identity[0] for identity in alive}
        while True:
            expanded = descendants | {pid for pid, (parent, _, _, state) in table.items()
                                      if parent in descendants and not state.startswith('Z')}
            if expanded == descendants:
                break
            descendants = expanded
        known_pids = {info.pid for info in snapshot.values()}
        if (members | descendants) - known_pids - set(turn.unverified_processes):
            issue = issue or 'background_new_descendant'
        if turn.unverified_processes:
            issue = issue or 'background_ancestry_unverified'
        return alive, issue

    def _cleanup_descendants(self, turn):
        """TERM then KILL only identities captured before the delivered interrupt."""
        alive, issue = self._inspect_cancelled(turn)
        # Even if another process appeared, clean up each proven member without
        # signalling its whole group, which could include an unverified process.
        for signum in (signal.SIGTERM, signal.SIGKILL):
            for identity in sorted(alive, key=lambda item: item[0], reverse=True):
                pid = identity[0]
                if pid == turn.process.pid:
                    issue = issue or 'process_exit_unconfirmed'
                    continue
                try:
                    old = turn.cancel_snapshot[identity]
                    current = self._process_info(pid)
                    if current.started != old.started or current.uid != old.uid:
                        issue = issue or 'background_identity_changed'
                        continue
                    os.kill(pid, signum)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    issue = issue or 'background_permission_denied'
                except (OSError, ValueError, IndexError):
                    issue = issue or 'background_cleanup_unconfirmed'
            deadline = time.monotonic() + (.3 if signum == signal.SIGTERM else .5)
            while True:
                alive, observed = self._inspect_cancelled(turn)
                issue = issue or observed
                if not alive or time.monotonic() >= deadline:
                    break
                time.sleep(.02)
            if not alive:
                break
        if alive:
            issue = issue or 'background_cleanup_unconfirmed'
        return issue

    def _all_stopped(self, turn):
        if turn.cancel_at is None:
            if self._poll(turn) is None:
                return False
            if (not getattr(self, 'verify_abnormal_descendants', False) or
                    (turn.process.returncode == 0 and turn.result_seen)):
                return True
            # A crashed CLI can leave both group members and previously seen
            # detached descendants alive. Neither is safe to resume over.
            if not self._stopped(turn):
                return False
            table = self._process_table()
            if table is None:
                return False
            for identity, previous in turn.observed_descendants.items():
                entry = table.get(previous.pid)
                if entry is not None and entry[3].startswith('Z'):
                    continue
                try:
                    current = self._process_info(previous.pid)
                except ProcessLookupError:
                    if entry is not None:
                        return False
                    try:
                        os.kill(previous.pid, 0)
                    except ProcessLookupError:
                        continue
                    except OSError:
                        return False
                    return False
                except (OSError, ValueError, IndexError):
                    return False
                if _process_key(current) == identity:
                    return False
            return True
        if not self._stopped(turn) or turn.cleanup_error:
            return False
        alive, issue = self._inspect_cancelled(turn)
        turn.cleanup_error = issue
        return not alive and turn.cleanup_error is None

    @staticmethod
    def _discard_inherited_pipes(streams):
        """Keep normal background children from getting SIGPIPE after CLI exit."""
        with selectors.DefaultSelector() as selector:
            for stream in streams:
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map():
                for key, _ in selector.select(1):
                    try:
                        chunk = os.read(key.fileobj.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b''
                    if not chunk:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()

    def _advance_lifecycle(self, turn, selector, cleaned, cleanup_time, next_sample, detached):
        proc = turn.process
        # Background tools may inherit a pipe. Once the CLI has
        # exited, clean the captured descendants before waiting
        # for EOF, otherwise that pipe can delay cleanup forever.
        with self.gate.lock:
            cancelled = turn.cancel_at is not None
            returncode = proc.poll()
            now = time.monotonic()
            if not cancelled and returncode is None and now >= next_sample:
                self._sample_descendants(turn)
                next_sample = time.monotonic() + 1.0
        if cancelled and returncode is not None and not cleaned:
            turn.exited_before_cleanup = True
            cleanup_started = time.monotonic()
            turn.cleanup_error = self._cleanup_descendants(turn)
            cleanup_time = time.monotonic() - cleanup_started
            cleaned = True
        elif (not cancelled and returncode is not None and turn.result_seen
              and proc.returncode == 0 and not selector.select(0)):
            # A successful CLI can leave a background child holding
            # stdout/stderr. Let that child run and drain its pipes
            # independently instead of timing out or closing them.
            for stream in (proc.stdout, proc.stderr):
                if stream in selector.get_map():
                    selector.unregister(stream)
                    detached.add(stream)
            if detached:
                threading.Thread(target=self._discard_inherited_pipes,
                                 args=(tuple(detached),), daemon=True).start()
            return True, cleaned, cleanup_time, next_sample
        return False, cleaned, cleanup_time, next_sample

    def _finish_lifecycle(self, turn, streams, failure, cleaned, detached, after_exit=None):
        proc = turn.process
        try:
            # Only an exit observed before our cleanup proves an interrupt stopped it.
            cancelled = turn.cancel_at is not None
            try:
                with self.gate.lock:
                    turn.exited_before_cleanup = turn.exited_before_cleanup or proc.poll() is not None
                if self._poll(turn) is None:
                    self._kill(turn)
            except PermissionError:
                failure = failure or 'process_permission_denied'
            except Exception:
                failure = failure or 'process_cleanup_unconfirmed'
            try:
                with self.gate.lock:
                    proc.wait(timeout=1)
            except TimeoutExpired:
                failure = failure or 'process_exit_unconfirmed'
            except Exception:
                failure = failure or 'process_cleanup_unconfirmed'
            if cancelled and not cleaned:
                try:
                    if self._poll(turn) is None:
                        turn.cleanup_error = 'process_exit_unconfirmed'
                    else:
                        turn.cleanup_error = self._cleanup_descendants(turn)
                except Exception:
                    turn.cleanup_error = 'background_cleanup_unconfirmed'
            for stream in streams:
                if stream is not None and stream not in detached:
                    try:
                        stream.close()
                    except Exception:
                        failure = failure or 'process_cleanup_unconfirmed'
            try:
                turn.stopped = proc.returncode is not None and self._all_stopped(turn)
                forced_interrupt = (getattr(self, 'confirm_forced_interrupt', False) and
                                    cancelled and proc.returncode == -signal.SIGKILL and
                                    failure in ('receipt_timeout', 'drain_timeout'))
                if turn.cancel_at is not None and ((turn.exited_before_cleanup and not failure)
                                                   or forced_interrupt):
                    deadline = time.monotonic() + .5
                    while not turn.stopped and time.monotonic() < deadline:
                        time.sleep(.01)
                        turn.stopped = self._all_stopped(turn)
                if forced_interrupt and turn.stopped:
                    failure = None
            except Exception:
                turn.stopped = False
                failure = failure or 'process_cleanup_unconfirmed'
            with self.gate.lock:
                self._settle_lifecycle(turn, failure)
        except Exception:
            turn.stopped = False
            with self.gate.lock:
                self._unknown(turn, 'process_cleanup_unconfirmed')
        finally:
            try:
                if after_exit is not None:
                    try:
                        after_exit()
                    except Exception:
                        turn.stopped = False
                        with self.gate.lock:
                            self._unknown(turn, 'process_cleanup_unconfirmed')
            finally:
                turn.drained.set()
                turn.events.put(None)

    def _settle_lifecycle(self, turn, failure):
        proc = turn.process
        # An explicit error result can explain a positive exit code.
        reported_failure = (proc.returncode is not None and proc.returncode > 0 and
                            turn.cancel_at is None and turn.result_state == "failed")
        abnormal_exit = proc.returncode != 0 and not reported_failure
        stopped_by_interrupt = (turn.exited_before_cleanup or
                                (getattr(self, 'confirm_forced_interrupt', False) and
                                 proc.returncode == -signal.SIGKILL))
        if (turn.cancel_at is not None and stopped_by_interrupt
                and not failure and turn.stopped):
            turn.stop_kind = "cancel_receipt" if turn.state == "interrupted" else "execution_stopped"
            turn.state, turn.session.state = "interrupted", "idle"
        elif failure or abnormal_exit or not turn.result_seen or not turn.stopped:
            reason = (turn.cleanup_error or
                      ("background_cleanup_unconfirmed" if turn.cancel_at is not None and not turn.stopped
                       else "abnormal_exit" if abnormal_exit else "missing_result"))
            self._unknown(turn, failure or reason)
        elif turn.cancel_at is None:
            turn.state = turn.result_state
            turn.session.state = "idle"
        elif turn.state == "unknown":
            turn.session.state = "unknown"
        else:
            turn.session.state = "idle"

    def _interrupt_process(self, turn, handle):
        from .claude import ConnectorError
        if turn.cancel_at is None:
            # A CLI can put background commands in their own process group.
            # Capture the current descendant groups before signalling the CLI.
            groups = None
            # A short-lived child may exit while the process table is being
            # read. Retry before signalling, never after the snapshot.
            for _ in range(3):
                groups = self._descendant_groups(turn)
                if groups is not None:
                    break
            if groups is None:
                raise ConnectorError("SIGNAL_FAILED")
            try:
                self.gate.signal(turn, handle, signal.SIGINT,
                                 verify=self._verify_root)
            except ProcessLookupError:
                raise ConnectorError("CONFLICT") from None
            except OSError:
                raise ConnectorError("SIGNAL_FAILED") from None
            if groups is not None:
                turn.cancel_groups, turn.cancel_processes = groups
            turn.cancel_at = time.monotonic()
            turn.state = "cancel_pending"
            # A result emitted while the process continued is not a cancel
            # receipt; later process-stop evidence can also settle the turn.
            turn.result_seen = False
