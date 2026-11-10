"""Test-mode control socket: one JSON request line in, one JSON response line out. Same OS user
only (0600 socket in the 0700 data/run/test directory); there is no HTTP route for it.
`run/test/control.sock` existing means test mode. The status op returns test_mode true."""
import json
import os
import socket
import stat
import threading
from pathlib import Path


class ControlServer:
    def __init__(self, path, handle):
        self.path, self.handle, self.server = Path(path), handle, None
        self.stop = threading.Event()

    def start(self):
        try:
            old = self.path.lstat()
        except FileNotFoundError:
            pass
        else:  # the service lock is held, so a socket left here belongs to a dead process
            if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid():
                raise FileExistsError('unsafe test control path')
            self.path.unlink()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(self.path))
            os.chmod(self.path, 0o600)
            server.listen(16)
            server.settimeout(.2)
        except Exception:
            server.close()
            raise
        self.server = server
        threading.Thread(target=self._serve, name='test-control', daemon=True).start()
        return self

    def _serve(self):
        while not self.stop.is_set():
            try:
                connection, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._answer, args=(connection,), daemon=True).start()

    def _answer(self, connection):
        with connection:
            try:
                connection.settimeout(10)
                request = json.loads(connection.makefile('rb').readline(1 << 20))
                if not isinstance(request, dict):
                    raise ValueError('request must be a JSON object')
                connection.settimeout(None)  # recovery waits may take a while
                response = {'ok': True, **self.handle(request)}
            except Exception as exc:  # noqa: BLE001 - every failure goes back to the caller
                response = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
            try:
                connection.sendall(json.dumps(response, ensure_ascii=False).encode() + b'\n')
            except OSError:
                pass

    def close(self):
        self.stop.set()
        if self.server is not None:
            self.server.close()
            self.path.unlink(missing_ok=True)


def call(path, request, timeout=120):
    """One control request; `ok` false carries `error`."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(path))
        client.sendall(json.dumps(request, ensure_ascii=False).encode() + b'\n')
        return json.loads(client.makefile('rb').readline())
