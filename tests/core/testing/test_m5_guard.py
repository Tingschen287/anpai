"""The synthetic effect probe observes real OS call boundaries before blocking them."""
import asyncio
import socket
import subprocess
import sys
import unittest

from core.testing.m5_guard import Counter


class EffectProbeTests(unittest.TestCase):
    def test_selftest_and_real_attempts(self):
        class Host:
            async def _request(self, *_args):
                raise AssertionError('host action reached the plugin')
        host = Host()
        probe = Counter(host)
        self.addCleanup(probe.enabled.clear)
        probe.enable('tool_sink')
        probe.enable('external_sink')
        self.assertEqual(probe.calls, [])
        with self.assertRaises(PermissionError):
            subprocess.Popen([sys.executable, '-c', 'pass'])
        with socket.socket() as sock, self.assertRaises(PermissionError):
            sock.connect(('127.0.0.1', 0))
        with socket.socket(type=socket.SOCK_DGRAM) as sock, self.assertRaises(PermissionError):
            sock.sendto(b'probe', ('127.0.0.1', 0))
        with self.assertRaises(PermissionError):
            asyncio.run(host._request(None, 'action.invoke', {}))
        self.assertEqual([item['kind'] for item in probe.calls],
                         ['tool_sink', 'external_sink', 'external_sink', 'tool_sink'])
