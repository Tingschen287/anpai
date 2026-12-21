"""One-line local-only owner proof bridge; no HTTP or TCP listener."""
import json
import os
import re
import socket
import stat
import sys
import threading
from pathlib import Path

from .proofs import ProofError


def runtime_directory(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_DIRECTORY', 0))
    try:
        if os.fstat(fd).st_uid != os.geteuid():
            raise PermissionError('wrong runtime directory owner')
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return path


def load_key(directory):
    """A per-installation random HMAC key, not the development signing key."""
    path = runtime_directory(directory)
    parent = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_DIRECTORY', 0))
    try:
        try:
            fd = os.open('human-proof.key', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        except FileExistsError:
            pass
        else:
            try:
                key = os.urandom(32)
                os.write(fd, key)
                os.fsync(fd)
            finally:
                os.close(fd)
        fd = os.open('human-proof.key', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or
                stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise PermissionError('unsafe proof key')
            key = os.read(fd, 33)
            if len(key) != 32:
                raise ValueError('invalid proof key')
            return key
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate field')
        result[key] = value
    return result


class HumanProofBridge:
    def __init__(self, directory, authority, verifier):
        self.directory = runtime_directory(directory)
        directory_info = self.directory.lstat()
        self._directory_id = (directory_info.st_dev, directory_info.st_ino)
        self.path = self.directory / 'human-proof.sock'
        self.authority, self.verifier = authority, verifier
        self.server = self.thread = None
        self.stop_event = threading.Event()

    def start(self):
        if self.server is not None:
            raise RuntimeError('proof bridge already started')
        try:
            old = self.path.lstat()
        except FileNotFoundError:
            old = None
        if old:
            if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid():
                raise FileExistsError('unsafe existing proof socket')
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(self.path))
                except ConnectionRefusedError:
                    current = self.path.lstat()
                    if (current.st_dev, current.st_ino) != (old.st_dev, old.st_ino):
                        raise FileExistsError('proof socket changed')
                    self.path.unlink()
                else:
                    raise FileExistsError('proof socket already active')
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(self.path))
            os.chmod(self.path, 0o600, follow_symlinks=False)
            info = self.path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise PermissionError('unsafe proof socket')
            self._inode = (info.st_dev, info.st_ino)
            self._check_path()
            server.listen(16)
            server.settimeout(0.2)
        except Exception:
            server.close()
            raise
        self.server = server
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        return self

    def _check_path(self):
        directory = self.directory.lstat()
        sock = self.path.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid() or
            stat.S_IMODE(directory.st_mode) != 0o700 or
            (directory.st_dev, directory.st_ino) != self._directory_id or
            not stat.S_ISSOCK(sock.st_mode) or sock.st_uid != os.geteuid() or
            stat.S_IMODE(sock.st_mode) != 0o600 or (sock.st_dev, sock.st_ino) != self._inode):
            raise PermissionError('proof socket path changed')

    def _serve(self):
        while not self.stop_event.is_set():
            try:
                connection, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(connection,), daemon=True).start()

    def _handle(self, connection):
        request_id = '0' * 32
        with connection:
            connection.settimeout(2)
            try:
                self._check_path()
                peer = self.verifier(connection)
                if not isinstance(peer, bytes) or not peer:
                    raise ProofError('FORBIDDEN')
                raw = bytearray()
                while b'\n' not in raw:
                    chunk = connection.recv(min(65536, 1048577 - len(raw)))
                    if not chunk or len(raw) + len(chunk) > 1048576:
                        raise ProofError('INVALID_REQUEST')
                    raw.extend(chunk)
                line, _, trailing = bytes(raw).partition(b'\n')
                if trailing:
                    raise ProofError('INVALID_REQUEST')
                request = json.loads(line.decode('utf-8'), object_pairs_hook=_object)
                if isinstance(request, dict) and isinstance(request.get('request_id'), str) and re.fullmatch('[a-f0-9]{32}', request['request_id']):
                    request_id = request['request_id']
                kind = request.get('type') if isinstance(request, dict) else None
                if kind == 'issue' and set(request) == {'type', 'request_id', 'decision_id', 'answer'}:
                    response = self.authority.issue(peer, request['request_id'], request['decision_id'], request['answer'])
                elif kind == 'issue_resume' and set(request) == {'type', 'request_id', 'session_id', 'lease_id', 'generation'}:
                    response = self.authority.issue_resume(peer, request['request_id'], request['session_id'],
                                                           request['lease_id'], request['generation'])
                elif kind == 'issue_run_interrupt' and set(request) == {
                        'type', 'request_id', 'run_id', 'turn_id'}:
                    response = self.authority.issue_run_interrupt(peer, request['request_id'],
                                                                   request['run_id'], request['turn_id'])
                elif kind == 'issue_inbox_resume' and set(request) == {
                        'type', 'request_id', 'bot_id', 'recovery_id', 'service_generation'}:
                    response = self.authority.issue_inbox_resume(peer, request['request_id'], request['bot_id'],
                                                                 request['recovery_id'], request['service_generation'])
                elif kind == 'issue_owner_review' and set(request) == {
                        'type', 'request_id', 'task_id', 'revision', 'verdict', 'reason', 'run_watermark'}:
                    response = self.authority.issue_owner_review(
                        peer, request['request_id'], request['task_id'], request['revision'],
                        request['verdict'], request['reason'], request['run_watermark'])
                elif kind == 'issue_run_resolution' and set(request) == {
                        'type', 'request_id', 'run_id', 'view_id', 'choice', 'note'}:
                    response = self.authority.issue_run_resolution(
                        peer, request['request_id'], request['run_id'], request['view_id'],
                        request['choice'], request['note'])
                else:
                    raise ProofError('INVALID_REQUEST')
            except ProofError as exc:
                print('human-proof request rejected: code=' + exc.code, file=sys.stderr)
                response = {'type': 'error', 'request_id': request_id, 'code': exc.code}
            except (ValueError, UnicodeError, OSError):
                print('human-proof request rejected: code=INVALID_REQUEST', file=sys.stderr)
                response = {'type': 'error', 'request_id': request_id, 'code': 'INVALID_REQUEST'}
            except Exception as exc:
                print('human-proof request rejected: code=UNAVAILABLE error=' + type(exc).__name__, file=sys.stderr)
                response = {'type': 'error', 'request_id': request_id, 'code': 'UNAVAILABLE'}
            try:
                connection.sendall(json.dumps(response, separators=(',', ':')).encode() + b'\n')
            except OSError:
                pass

    def close(self):
        self.stop_event.set()
        if self.server:
            self.server.close()
        if self.thread:
            self.thread.join(timeout=3)
        try:
            info = self.path.lstat()
            if (info.st_dev, info.st_ino) == self._inode and stat.S_ISSOCK(info.st_mode):
                self.path.unlink()
        except FileNotFoundError:
            pass
