"""Stop and exit verification for Codex and Grok subprocesses."""
from contextlib import ExitStack
import errno
import os
import signal
from subprocess import SubprocessError, TimeoutExpired, run as run_process
import sys
from threading import Thread
import time

from .claude import ClaudeConnector, ConnectorError, _Process, _process_key


class _ProcessTable(dict):
    sessions = None


class ProcessLifecycle:
    # Reuse kernel identity reads, locked polling and pipe draining.
    _process_info = staticmethod(ClaudeConnector._process_info)
    _discard_inherited_pipes = staticmethod(ClaudeConnector._discard_inherited_pipes)
    _poll = ClaudeConnector._poll

    def _verify_root(self, turn):
        proc, anchor = turn.process, turn.root_identity
        if anchor is None or proc.poll() is not None:
            raise ProcessLookupError(errno.ESRCH, 'root unavailable or reaped')
        if (anchor.pid != proc.pid or anchor.group != proc.pid or anchor.session != proc.pid
                or proc.pid <= 1 or proc.pid in (os.getpgrp(), os.getsid(0))):
            raise PermissionError(errno.EPERM, 'unsafe root process group or session')
        if self._process_info(proc.pid) != anchor:
            raise ProcessLookupError(errno.ESRCH, 'root identity changed')

    def _kill(self, turn):
        with self.gate.lock:
            try:
                self._verify_root(turn)
                os.killpg(turn.process.pid, signal.SIGKILL)
                return True
            except ProcessLookupError:
                return False

    @staticmethod
    def _process_table():
        fields = 'pid=,ppid=,pgid=,uid=,stat='
        table = _ProcessTable()
        if sys.platform.startswith('linux'):
            fields += ',sess='
            table.sessions = {}
        try:
            proc = run_process(['ps', '-axo', fields], capture_output=True, text=True,
                               check=True, timeout=2, env={**os.environ, 'LC_ALL': 'C'})
            for line in proc.stdout.splitlines():
                pid, parent, group, uid, state, *session = line.split()
                table[int(pid)] = (int(parent), int(group), int(uid), state)
                if table.sessions is not None:
                    table.sessions[int(pid)] = int(session[0])
            return table
        except (OSError, SubprocessError, ValueError, IndexError):
            return None

    @classmethod
    def _session_processes(cls, sessions, table):
        snapshot = getattr(table, 'sessions', None)
        members = set()
        for pid, (_, _, _, state) in table.items():
            if state.startswith('Z'):
                continue
            try:
                sid = snapshot[pid] if snapshot is not None else os.getsid(pid)
            except ProcessLookupError:
                if cls._pid_absent(pid):
                    continue
                # Darwin can report ESRCH while the PID is still exiting.
                time.sleep(.05)
                refreshed = cls._process_table()
                if refreshed is not None and (pid not in refreshed or refreshed[pid][3].startswith('Z')
                                              or cls._pid_absent(pid)):
                    continue
                return None
            except (OSError, KeyError):
                return None
            if sid in sessions:
                members.add(pid)
        return members

    def _sample_descendants(self, turn):
        root, table = turn.root_identity, self._process_table()
        try:
            self._verify_root(turn)
        except (OSError, ValueError, IndexError):
            return False
        if table is None or (session := self._session_processes({root.session}, table)) is None:
            return False
        previous = {info.pid: info for info in turn.observed_descendants.values()}
        current = {root.pid: root}
        pending = set(table) - {root.pid}
        while candidates := {pid for pid in pending if table[pid][0] in current or
                             pid in session or pid in previous}:
            pending -= candidates
            for pid in candidates:
                parent, group, uid, state = table[pid]
                if state.startswith('Z'):
                    continue
                try:
                    info = self._process_info(pid)
                except (OSError, ValueError, IndexError) as error:
                    if isinstance(error, ProcessLookupError) and self._pid_absent(pid):
                        continue
                    turn.observation_error = self._identity_error(error)
                    continue
                if ((info.parent, info.group, info.uid) != (parent, group, uid) or
                        info.started < current.get(parent, root).started or
                        (pid in session and info.session != root.session) or
                        (pid in previous and _process_key(info) != _process_key(previous[pid]))):
                    turn.observation_error = 'background_ancestry_unverified'
                    continue
                current[pid] = info
                turn.observed_descendants[_process_key(info)] = info
        return True

    def _descendant_groups(self, turn):
        if not self._sample_descendants(turn):
            return None
        snapshot = turn.observed_descendants | {_process_key(turn.root_identity): turn.root_identity}
        turn.cancel_snapshot = snapshot
        return frozenset(info.group for info in snapshot.values()), frozenset(key[0] for key in snapshot)

    @staticmethod
    def _identity_error(error):
        return ('background_permission_denied' if isinstance(error, PermissionError)
                else 'background_snapshot_unavailable')

    @staticmethod
    def _pid_absent(pid):
        try:
            os.kill(pid, 0)  # Verify absence without delivering a signal.
        except OSError as error:
            return isinstance(error, ProcessLookupError)
        return False

    def _inspect_stop(self, turn):
        snapshot = turn.cancel_snapshot if turn.cancel_at is not None else turn.observed_descendants
        table, root = self._process_table(), turn.root_identity
        if (table is None or root is None or snapshot is None or
                (root.pid, root.group, root.session) != (turn.process.pid,) * 3):
            return set(), 'background_snapshot_unavailable'
        alive, issue = set(), turn.observation_error
        members = self._session_processes({root.session, *(info.session for info in snapshot.values())}, table)
        for identity, previous in snapshot.items():
            pid = previous.pid
            entry = table.get(pid)
            if pid == root.pid or (entry and entry[3].startswith('Z')):
                continue
            try:
                current = self._process_info(pid)
            except (OSError, ValueError, IndexError) as error:
                if isinstance(error, ProcessLookupError) and self._pid_absent(pid):
                    continue
                issue = issue or self._identity_error(error)
                continue
            if _process_key(current) != identity:
                issue = issue or 'background_identity_changed'
                continue
            alive.add(identity)
        if members is None:
            return alive, issue or 'background_snapshot_unavailable'
        owned = {pid for pid, _, _ in alive}
        members |= {pid for pid, (parent, group, _, state) in table.items()
                    if (group == root.group or parent in owned) and not state.startswith('Z')}
        if members - owned:
            issue = issue or 'background_live_process'
        return alive, issue

    def _cleanup_descendants(self, turn):
        alive, issue = self._inspect_stop(turn)
        for signum, grace in ((signal.SIGTERM, .3), (signal.SIGKILL, .5)):
            if not alive:
                break
            for identity in sorted(alive, reverse=True):
                pid = identity[0]
                try:
                    if _process_key(self._process_info(pid)) != identity:
                        issue = issue or 'background_identity_changed'
                    else:
                        os.kill(pid, signum)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    issue = issue or 'background_permission_denied'
                except (OSError, ValueError, IndexError):
                    issue = issue or 'background_cleanup_unconfirmed'
            deadline = time.monotonic() + grace
            while alive and time.monotonic() < deadline:
                time.sleep(.02)
                alive, observed = self._inspect_stop(turn)
                issue = issue or observed
        return issue or ('background_cleanup_unconfirmed' if alive else None)

    def _advance_lifecycle(self, turn, selector, cleaned, cleanup_time, next_sample, detached):
        proc = turn.process
        with self.gate.lock:
            now = time.monotonic()
            cancelled = turn.cancel_at is not None
            returncode = proc.poll()
            if not cancelled and returncode is None and now >= next_sample:
                if not self._sample_descendants(turn) and proc.poll() is None:
                    turn.observation_error = 'background_snapshot_unavailable'
                next_sample = time.monotonic() + 1
        if returncode is not None and cancelled and not cleaned:
            turn.cleanup_error = self._cleanup_descendants(turn)
            return False, True, time.monotonic() - now, next_sample
        if returncode is not None and not cancelled and not selector.select(0):
            detached.update(stream for stream in (proc.stdout, proc.stderr) if stream in selector.get_map())
            for stream in detached:
                selector.unregister(stream)
            if detached:
                Thread(target=self._discard_inherited_pipes, args=(tuple(detached),), daemon=True).start()
            return True, cleaned, cleanup_time, next_sample
        return False, cleaned, cleanup_time, next_sample

    def _finish_lifecycle(self, turn, streams, failure, cleaned, detached, after_exit=None):
        proc = turn.process
        try:
            with ExitStack() as pipes, self.gate.lock:
                for stream in streams:
                    if stream is not None and stream not in detached:
                        pipes.callback(stream.close)
                cancelled = turn.cancel_at is not None
                turn.exited_before_cleanup = proc.poll() is not None
                forced = not turn.exited_before_cleanup and self._kill(turn)
                proc.wait(timeout=1)
            if cancelled and not cleaned:
                turn.cleanup_error = self._cleanup_descendants(turn)
            if (cancelled and forced and proc.returncode == -signal.SIGKILL and
                    failure == 'interrupt_timeout'):
                failure = None
            elif proc.returncode != 0 and not (cancelled and proc.returncode in self.interrupt_exit_codes):
                failure = failure or 'abnormal_exit'
            if not cancelled and not turn.result_seen:
                failure = failure or 'missing_result'
            if proc.stdout in detached:
                failure = failure or 'stream_not_drained'
            alive, issue = self._inspect_stop(turn)
            turn.cleanup_error = turn.cleanup_error or issue or ('background_live_process' if alive else None)
            turn.stopped = not (failure or turn.cleanup_error)
        except Exception as error:
            failure = failure or ('process_exit_unconfirmed' if isinstance(error, TimeoutExpired)
                                  else 'process_cleanup_unconfirmed')
        with self.gate.lock:
            try:
                if after_exit is not None:
                    after_exit()
                self._settle_lifecycle(turn, failure)
            except Exception:
                turn.stopped = False
                self._mark_unknown(turn, 'process_cleanup_unconfirmed')
            finally:
                turn.drained.set()
                turn.events.put(None)

    def _mark_unknown(self, turn, reason):
        turn.state = turn.session.state = 'unknown'
        self._unknown(turn, reason)

    def _settle_lifecycle(self, turn, failure):
        if failure or not turn.stopped:
            self._mark_unknown(turn, failure or turn.cleanup_error or 'process_exit_unconfirmed')
            return
        if turn.cancel_at is not None:
            turn.stop_kind = 'cancel_receipt' if turn.state == 'interrupted' else 'execution_stopped'
            turn.state = 'interrupted'
        else:
            turn.state = turn.result_state
        turn.session.state = 'idle'

    def _interrupt_process(self, turn, handle):
        if turn.cancel_at is not None:
            return
        for _ in range(3):
            groups = self._descendant_groups(turn)
            if groups is not None:
                break
        else:
            raise ConnectorError('SIGNAL_FAILED')
        try:
            self.gate.signal(turn, handle, signal.SIGINT, verify=self._verify_root)
        except ProcessLookupError:
            raise ConnectorError('CONFLICT') from None
        except OSError:
            raise ConnectorError('SIGNAL_FAILED') from None
        turn.cancel_groups, turn.cancel_processes = groups
        turn.cancel_at = time.monotonic()
        turn.state = 'cancel_pending'
        turn.result_seen = False
