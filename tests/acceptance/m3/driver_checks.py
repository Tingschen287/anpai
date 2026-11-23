"""Headless fixture self-checks; these are not numbered product acceptance."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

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

    async def test_point_13_and_14_clocks_are_scoped_and_validated(self):
        with tempfile.TemporaryDirectory(prefix='m3c-', dir='/private/tmp' if sys.platform == 'darwin' else None) as root:
            with patch.dict(os.environ, {'ANPAI_M3_POINT13_CLOCK': '2027-11-18T12:00:00+00:00',
                                         'ANPAI_M3_POINT14_CLOCK': '2027-11-19T12:00:00+00:00'}):
                thirteen = configure(Path(root) / '13', '13')
                fourteen = configure(Path(root) / '14', '14')
                self.assertEqual(thirteen['point13_clock'], '2027-11-18T12:00:00+00:00')
                self.assertEqual(fourteen['point14_clock'], '2027-11-19T12:00:00+00:00')
                self.assertNotIn('point14_clock', thirteen)
                self.assertNotIn('point13_clock', fourteen)
                self.assertNotIn('point13_clock', configure(Path(root) / '12', '12'))
            for point in ('13', '14'):
                with self.subTest(point=point):
                    with patch.dict(os.environ, {'ANPAI_M3_POINT' + point + '_CLOCK': '2027-11-18T12:00:00'}):
                        with self.assertRaisesRegex(ValueError, 'needs a timezone'):
                            configure(Path(root) / ('invalid-' + point), point)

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

    async def test_clocked_service_restores_simulated_clock_and_scopes_reset(self):
        from clocked_service import install
        from core.store import sqlite
        at = datetime.fromisoformat('2026-11-11T23:59:59+00:00')
        resets = []
        observed = []
        real_now = sqlite._now

        class Quota:
            def __init__(self):
                self.limits, self.zone = {}, ZoneInfo('UTC')
                self.clock = lambda: datetime.now(timezone.utc)

        class Store:
            def record_event(self, *args, **kwargs):
                resets.append(('record', kwargs.get('received_at')))
                return kwargs

            def reset_limits(self, *args, **kwargs):
                # Read the clock from another thread before this call returns.
                with ThreadPoolExecutor(max_workers=1) as executor:
                    observed.append(executor.submit(lambda: sqlite._now()).result(timeout=3))
                resets.append(('reset_at', kwargs.get('reset_at')))
                return kwargs

        def stub_f4(r):
            bound['f4'] = r
            return {'retry': False}

        class M3Stub:
            @staticmethod
            def bind(target):
                bound['saved'] = ({}, quota.zone, quota.clock, {})
                target.policy_saved = bound['saved']

            def f4(self, r):
                return stub_f4(r)

        quota = Quota()
        backend = SimpleNamespace(quota=quota, store=Store(), intake=SimpleNamespace())
        fixture = SimpleNamespace(tm=SimpleNamespace(backend=backend), policy_saved=None,
                                  f4=stub_f4)
        bound = {}

        stub = M3Stub()
        install(stub, at)
        stub.bind(fixture)  # the service start path calls the wrapped bind

        self.assertEqual(quota.clock(), at)
        self.assertIs(fixture.policy_saved[2], quota.clock,
                      '驱动缺陷: 夹具恢复基准不是模拟时钟')
        # F4 advancing the clock must move both the live clock and the baseline.
        fixture.f4({'clock': '2026-11-12T00:00:01+00:00', 'limits': {'source': {'wakeups': 1}}})
        self.assertEqual(bound['f4']['clock'], '2026-11-12T00:00:01+00:00')
        self.assertEqual(quota.clock(), datetime.fromisoformat('2026-11-12T00:00:01+00:00'))
        backend.store.record_event('e', source='S', sender_id='U', raw_ref={},
                                   dedupe_key='k', trust='external')
        self.assertEqual(resets[0], ('record', '2026-11-12T00:00:01+00:00'))
        real_before = datetime.now(timezone.utc)
        backend.store.reset_limits('source', 'S', {}, 'tester')
        real_after = datetime.now(timezone.utc)
        concurrent = datetime.fromisoformat(observed[0])
        self.assertTrue(real_before <= concurrent <= real_after,
                        '驱动缺陷: reset_limits 调用期间并发线程读到了模拟时间')
        self.assertEqual(resets[1], ('reset_at', '2026-11-12T00:00:01Z'))
        self.assertIs(sqlite._now, real_now)


if __name__ == '__main__':
    unittest.main(verbosity=2)
