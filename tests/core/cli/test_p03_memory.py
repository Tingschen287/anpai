"""Exercise the shipped CLI over loopback with synthetic session identity."""
import json
import os
from pathlib import Path
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import unittest


BIN = Path(__file__).resolve().parents[3] / 'bin/anpai'
ITEMS = [{'id': f'memory-{i}', 'content_ref': {'path': f'{i}.md', 'sha256': str(i) * 64}}
         for i in (1, 2)]


class MemoryCLITests(unittest.TestCase):
    def invoke(self, responses, *args):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get('X-Anpai-Session') == 'fixture-session'))
                status, body = responses[len(requests) - 1]
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *unused):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
            thread.start()
            try:
                result = subprocess.run(
                    [str(BIN), 'memory', '--json', *args], capture_output=True, text=True, timeout=5,
                    env={'PATH': os.defpath, 'ANPAI_PYTHON': sys.executable, 'PYTHONDONTWRITEBYTECODE': '1',
                         'ANPAI_BASE_URL': f'http://127.0.0.1:{server.server_port}',
                         'ANPAI_SESSION_AUTH': '1', 'ANPAI_SESSION': 'fixture-session'})
            finally:
                server.shutdown()
                thread.join()
        return result.returncode, json.loads(result.stdout), requests

    def test_reads_all_pages_through_service(self):
        code, payload, requests = self.invoke([
            (200, {'items': ITEMS[:1], 'next_after': 1}),
            (200, {'items': ITEMS[1:], 'next_after': None}),
        ])
        self.assertEqual(code, 0)
        self.assertEqual(payload, {'items': ITEMS, 'next_after': None})
        self.assertEqual(requests, [('/v1/memory?limit=100', True), ('/v1/memory?limit=100&after=1', True)])

    def test_errors_discard_partial_results(self):
        first = (200, {'items': ITEMS[:1], 'next_after': 1})
        for reply, expected in [
            (first, 'INVALID_REQUEST'),
            ((403, {'error': {'code': 'FORBIDDEN', 'message': 'denied', 'request_id': 'fixture'}}), 'FORBIDDEN'),
        ]:
            with self.subTest(expected=expected):
                code, payload, requests = self.invoke([first, reply])
                self.assertEqual(code, 1)
                self.assertEqual(set(payload), {'error'})
                self.assertEqual(payload['error']['code'], expected)
                self.assertEqual(len(requests), 2)
