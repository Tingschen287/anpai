"""Headless fixture self-checks; these are not numbered product acceptance."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from core.plugin_host import Authorization, PluginHost
from core.testing.m3fix import M3, M3_BOUNDARIES, parse_config, product_scan
from driver import configure


class FixtureChecks(unittest.IsolatedAsyncioTestCase):
    async def test_synthetic_peer_real_discovery_stdio_and_private_audit(self):
        with tempfile.TemporaryDirectory(prefix='m3c-', dir='/private/tmp' if sys.platform == 'darwin' else None) as root:
            plugin_dir = Path(root) / 'p'
            plugin_dir.mkdir()
            received = []
            async def emit(pid, params, auth):
                received.append(params)
                return {'accepted': True}
            host = PluginHost(authorize=lambda _: Authorization(True, frozenset({'events.emit'}),
                                frozenset({'S'}), 'external'), emit=emit)
            fixture = M3(SimpleNamespace(backend=SimpleNamespace(m3=SimpleNamespace(host=host))))
            fixture.plugins = plugin_dir
            fixture.f1({'action': 'install', 'plugins': [{'id': 'test', 'behavior': {'split': True}}]})
            self.assertEqual(host.discover(plugin_dir), {})
            try:
                await host.start('test')
                self.assertNotEqual(host.status('test')['pid'], os.getpid())
                fixture.f1({'action': 'kick', 'id': 'test', 'patch': {'emits': [dict(id=2000,
                    source='S', sender_id='U', dedupe_key='K', raw_text='secret-synthetic-分片')]}})
                async with asyncio.timeout(3):
                    while not received:
                        await asyncio.sleep(.01)
                self.assertEqual(received[0]['raw_text'], 'secret-synthetic-分片')
            finally:
                await host.close()
            audit = (plugin_dir / 'test/audit.jsonl').read_text()
            self.assertNotIn('secret-synthetic', audit)
            self.assertEqual(json.loads(audit.splitlines()[0])['method'], 'initialize')
            self.assertIsNotNone(host.connections['test'].process.returncode)

    async def test_hooks_and_missing_observation(self):
        self.assertTrue(set(M3_BOUNDARIES) <= product_scan()['reached'])
        with self.assertRaisesRegex(ValueError, '未实现入口: F6'):
            M3(SimpleNamespace(backend=SimpleNamespace())).handle({'cmd': 'f6'})
        with self.assertRaises(ValueError):
            parse_config({'unknown': True})
        self.assertEqual(parse_config({'clock': '2026-11-11T12:00:00+00:00'})['clock'],
                         '2026-11-11T12:00:00+00:00')
        for clock in ('not-a-date', '2026-11-11T12:00:00', None):
            with self.subTest(clock=clock), self.assertRaises(ValueError):
                parse_config({'clock': clock})

    async def test_no_real_connector_even_with_ambient_opt_in(self):
        with tempfile.TemporaryDirectory() as root:
            old = os.environ.get('ANPAI_M1_REAL_CLAUDE')
            try:
                os.environ['ANPAI_M1_REAL_CLAUDE'] = '1'
                self.assertFalse(configure(root, '03')['real_enabled'])
            finally:
                if old is None:
                    os.environ.pop('ANPAI_M1_REAL_CLAUDE', None)
                else:
                    os.environ['ANPAI_M1_REAL_CLAUDE'] = old


if __name__ == '__main__':
    unittest.main(verbosity=2)
