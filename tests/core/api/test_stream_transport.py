"""Backpressure and retained cursors through real loopback connections."""
import json
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.api import LocalService
from core.api import websocket
from core.backend.events import StoreEvents, ledger
from core.store import Store
from test_service import read_exact, request, upgrade

from core.testing.safe_temp import test_directory


def raw_frame(sock):
    first, size = read_exact(sock, 2)
    if size & 128:
        raise AssertionError('server frame is masked')
    if size == 126:
        size = struct.unpack('!H', read_exact(sock, 2))[0]
    elif size == 127:
        size = struct.unpack('!Q', read_exact(sock, 8))[0]
    return first, read_exact(sock, size)


def message(sock):
    parts = []
    while True:
        first, body = raw_frame(sock)
        if first & 15 == 8:
            return None, struct.unpack('!H', body[:2])[0]
        if first & 15 not in (0, 1):
            raise AssertionError('unexpected frame')
        parts.append(body)
        if first & 128:
            return json.loads(b''.join(parts)), None


class StreamTransportTests(unittest.TestCase):
    def test_startup_retention_configuration(self):
        root = Path(__file__).resolve().parents[3]
        for args, env_limit, count in (([], '2', 2), (['--stream-max-events', '1'], '5', 1)):
            with self.subTest(args=args), tempfile.TemporaryDirectory(prefix='p17-', dir=test_directory('/tmp')) as directory:
                with ledger(directory) as store:
                    epoch = store.epoch
                    for number in range(4):
                        store.append_stream_event('session.output', {'number': number})
                env = {k: v for k, v in os.environ.items() if not k.startswith('ANPAI_')}
                env.update(HOME=directory, ANPAI_STREAM_MAX_EVENTS=env_limit)
                proc = subprocess.Popen([sys.executable, '-m', 'core.api', '--data-dir', directory,
                                         '--port', '0', '--workspace', directory, *args],
                                        cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    ready, _, _ = select.select([proc.stdout], [], [], 15)
                    self.assertTrue(ready, 'service did not announce its address')
                    address = json.loads(proc.stdout.readline())
                    service = SimpleNamespace(address=(address['host'], address['port']),
                                              token=Path(directory, 'run/token').read_text().strip())
                    status, body, _ = request(service, path=f'/v1/stream/events?epoch={epoch}&after=0')
                    self.assertEqual((status, body['error']['code']), (410, 'CURSOR_EXPIRED'))
                    status, body, _ = request(service, path=f'/v1/stream/events?epoch={epoch}&after={4-count}')
                    self.assertEqual((status, [e['seq'] for e in body['items']]),
                                     (200, list(range(5-count, 5))))
                finally:
                    proc.terminate()
                    try:
                        _, stderr = proc.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                        self.fail('service did not stop')
                self.assertEqual(proc.returncode, 0, stderr.decode(errors='replace'))

    def test_partial_frame_is_completed_before_close(self):
        class Socket:
            def __init__(self, partial):
                self.partial = partial
                self.output = bytearray()
                self.calls = 0

            def send(self, data):
                self.calls += 1
                if self.partial and self.calls == 1:
                    self.output.extend(data[:3])
                    return 3
                raise socket.timeout()

            def settimeout(self, timeout):
                self.timeout = timeout

            def sendall(self, data):
                self.output.extend(data)

        for partial in (False, True):
            sock = Socket(partial)
            with self.subTest(partial=partial):
                with self.assertRaises(websocket.SlowConsumer) as error:
                    websocket.send_frame(sock, 1, b'hello', final=False)
                websocket.finish_slow_close(sock, error.exception.remaining)
            expected = websocket.frame_bytes(1, b'hello', final=False) if partial else b''
            self.assertEqual(sock.output, expected + websocket.frame_bytes(8, struct.pack('!H', 4408)))
            self.assertIsNone(sock.timeout)

    def test_slow_subscriber_gets_complete_frames_and_can_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory + '/ledger.sqlite3', epoch='fixture', stream_max_events=20)
            self.addCleanup(store.close)
            events = StoreEvents(store, {})
            service = LocalService(directory, events=events).start()
            self.addCleanup(service.close)
            slow, status, _ = upgrade(service, 'epoch=fixture&after=0')
            self.addCleanup(slow.close)
            self.assertEqual(status, 101)
            slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            slow.settimeout(15)
            slow_started = threading.Event()
            original = websocket.finish_slow_close

            def report_backpressure(sock, remaining):
                slow_started.set()
                return original(sock, remaining)

            with patch.object(websocket, 'finish_slow_close', side_effect=report_backpressure):
                store.append_stream_event('session.output', {'chunk': 'x' * (4 * 1024 * 1024)})
                self.assertTrue(slow_started.wait(10), 'socket never reached backpressure')
                fast, status, _ = upgrade(service, 'epoch=fixture&after=1')
                self.addCleanup(fast.close)
                self.assertEqual(status, 101)
                expected = {'version': 1, **store.append_stream_event('session.output', {'chunk': 'still running'})}
                self.assertEqual(message(fast), (expected, None))
                self.assertEqual(request(service, path='/v1/snapshot')[0], 200)

                last_complete = 0
                while True:
                    item, code = message(slow)
                    if code is not None:
                        self.assertEqual(code, 4408)
                        break
                    last_complete = item['seq']
                status, page, _ = request(service, path=f'/v1/stream/events?after={last_complete}&epoch=fixture')
                self.assertEqual(status, 200)
                self.assertEqual([e['seq'] for e in page['items']], list(range(last_complete + 1, 3)))
                self.assertIsNone(page['next_after'])
                resumed, status, _ = upgrade(service, 'epoch=fixture&after=2')
                self.addCleanup(resumed.close)
                self.assertEqual(status, 101)
                expected = {'version': 1, **store.append_stream_event('session.output', {'chunk': 'resumed'})}
                self.assertEqual(message(resumed), (expected, None))

                # A peer that never resumes reading must not prevent shutdown.
                unread, status, _ = upgrade(service, 'epoch=fixture&after=3')
                self.addCleanup(unread.close)
                self.assertEqual(status, 101)
                unread.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
                slow_started.clear()
                store.append_stream_event('session.output', {'chunk': 'y' * (4 * 1024 * 1024)})
                self.assertTrue(slow_started.wait(10))
                stopped = threading.Event()

                def stop():
                    service.close()
                    stopped.set()

                closer = threading.Thread(target=stop, daemon=True)
                closer.start()
                try:
                    self.assertTrue(stopped.wait(5), 'slow peer prevented service shutdown')
                finally:
                    unread.close()
                    closer.join(5)

    def test_pruned_cursor_rejected_by_http_and_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory + '/ledger.sqlite3', epoch='one', stream_max_events=2)
            self.addCleanup(store.close)
            service = LocalService(directory, events=StoreEvents(store, {})).start()
            self.addCleanup(service.close)
            for number in range(3):
                store.append_stream_event('session.output', {'number': number})
            status, body, _ = request(service, path='/v1/stream/events?after=0&epoch=one')
            self.assertEqual((status, body['error']['code']), (410, 'CURSOR_EXPIRED'))
            sock, status, _ = upgrade(service, 'epoch=one&after=0')
            sock.close()
            self.assertEqual(status, 410)
            status, snapshot, _ = request(service, path='/v1/snapshot')
            self.assertEqual((status, snapshot['epoch'], snapshot['high_watermark']), (200, 'one', 3))
            sock, status, _ = upgrade(service, 'epoch=one&after=3')
            self.addCleanup(sock.close)
            self.assertEqual(status, 101)
            event = store.append_stream_event('session.output', {'number': 3})
            self.assertEqual(message(sock)[0], {'version': 1, **event})

    def test_subscription_closes_when_retention_overtakes_cursor(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory + '/ledger.sqlite3', epoch='one', stream_max_events=1)
            self.addCleanup(store.close)
            waiting, release = threading.Event(), threading.Event()

            class GatedEvents(StoreEvents):
                calls = 0

                def page(self, *args):
                    self.calls += 1
                    if self.calls == 2:
                        waiting.set()
                        if not release.wait(5):
                            raise TimeoutError('test did not release page')
                    return super().page(*args)

            service = LocalService(directory, events=GatedEvents(store, {})).start()
            self.addCleanup(service.close)
            sock, status, _ = upgrade(service, 'epoch=one&after=0')
            self.addCleanup(sock.close)
            self.assertEqual(status, 101)
            try:
                self.assertTrue(waiting.wait(5))
                store.append_stream_event('session.output', {'number': 1})
                store.append_stream_event('session.output', {'number': 2})
            finally:
                release.set()
            self.assertEqual(message(sock), (None, 4408))
            status, body, _ = request(service, path='/v1/stream/events?after=0&epoch=one')
            self.assertEqual((status, body['error']['code']), (410, 'CURSOR_EXPIRED'))


if __name__ == '__main__':
    unittest.main()
