import asyncio
import json
from pathlib import Path
import sys
import unittest

from core.backend._plugin_host import ServicePluginHost
from core.plugin_host import Authorization, PluginError, PluginHost, validate_manifest
from core.plugin_host.host import Connection

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = json.loads((ROOT / 'contracts/plugin.fixtures.json').read_text())['positive']
REQUEST = next(p for p in FIXTURES if p.get('method') == 'dispatch.advise')
PARAMS = REQUEST['params']
RESULT = next(p['result'] for p in FIXTURES if p['id'] == REQUEST['id'] and 'result' in p)
PERMISSION = 'dispatch.advise'
PLUGIN = """
import json, os, sys, time
for line in sys.stdin:
    p = json.loads(line)
    if p['method'] == 'initialize':
        assert os.environ['ANPAI_DISPATCH_CONFIG_PATH'] == '/fixture/config'
        assert not {'HOME', 'ANPAI_DISPATCH_TOKEN', 'ANPAI_DISPATCH_POLICY_PATH'} & os.environ.keys()
        result = dict(protocol_version=1, capabilities=['dispatch_policy'])
    elif p['method'] == 'shutdown':
        result = dict(accepted=True)
    else:
        result = json.loads(sys.argv[1])
        mode = p['params']['request_id']
        result['request_id'] = mode
        if mode == 'slow':
            time.sleep(.58)
        elif mode == 'wrong':
            result['request_id'] = 'other'
        elif mode == 'foreign':
            result['ranked'][0]['bot_id'] = 'other'
        elif mode == 'duplicate':
            result['ranked'] *= 2
        elif mode == 'overflow':
            result['warnings'] = ['x'] * 65
    print(json.dumps(dict(jsonrpc='2.0', id=p['id'], result=result)), flush=True)
"""


class AdviceTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, cls=ServicePluginHost):
        self.auth = Authorization(True, frozenset([PERMISSION]))
        self.host = cls(authorize=lambda _: self.auth, emit=None, plugin_env={'policy': {
            'ANPAI_DISPATCH_CONFIG_PATH': '/fixture/config', 'HOME': '/fixture',
            'ANPAI_DISPATCH_TOKEN': '/fixture', 'ANPAI_DISPATCH_POLICY_PATH': 'relative'}})
        manifest = validate_manifest(dict(id='policy', name='Policy', version='1',
            run=[sys.executable, '-c', PLUGIN, json.dumps(RESULT)], activation=[], events=[],
            panels=[], subscriptions=[], permissions=[PERMISSION], actions=[]))
        self.c = self.host.connections['policy'] = Connection(manifest, ROOT)
        self.addAsyncCleanup(self.host.close)
        await self.host.start('policy')

    async def ask(self, mode='req', **kwargs):
        return await self.host.advise_dispatch('policy', PARAMS | dict(request_id=mode), **kwargs)

    async def test_base_roundtrip_and_invalid_input(self):
        await self.start(PluginHost)
        for change in (dict(task='extra'), dict(attempted=['x'] * 129),
                       dict(at_utc='2026-02-30T00:00:00Z'), dict(at_utc='2026-02-30T00:00:00Z\n')):
            with self.assertRaisesRegex(PluginError, 'invalid request'):
                await self.host.advise_dispatch('policy', PARAMS | change)
        self.assertEqual(await self.ask(), RESULT)

    async def test_policy_environment_and_error_envelope(self):
        key = 'ANPAI_DISPATCH_POLICY_SUBDIR'
        for path in ('/abs', '../bad', 'a/../b', '-bad', 'a\\b', 'skills/dispatch'):
            host = PluginHost(authorize=None, emit=None, plugin_env={'dispatch': {key: path}})
            self.assertEqual(key in host._plugin_env['dispatch'], path == 'skills/dispatch')
        await self.start()
        for packet in ({'jsonrpc': '1.0'}, {'jsonrpc': '2.0', 'result': RESULT}):
            future = asyncio.get_running_loop().create_future()
            self.c.pending[999] = ('dispatch.advise', future)
            self.host._response(self.c, dict(packet, id=999, error={}))
            with self.assertRaisesRegex(PluginError, 'wrong error shape'):
                await future

    async def test_binding_and_success_resets(self):
        await self.start()
        for mode in ('wrong', 'foreign', 'duplicate', 'overflow'):
            with self.assertRaises(PluginError):
                await self.ask(mode)
            self.assertEqual(self.c.advisory_failures, 1)
            self.assertEqual(await self.ask(), RESULT)
            self.assertEqual(self.c.advisory_failures, 0)

    async def test_circuit_reset_and_restart(self):
        await self.start()
        for restart in (False, True):
            for _ in range(3):
                with self.assertRaises(PluginError):
                    await self.ask('wrong')
            used = self.c.used.copy()
            with self.assertRaisesRegex(PluginError, 'advisory circuit open'):
                await self.ask()
            self.assertEqual(used, self.c.used)
            if restart:
                await self.host.stop('policy')
                await self.host.start('policy')
            else:
                self.host.reset_advisory_circuit('policy')
            self.assertEqual(await self.ask(), RESULT)

    async def test_deadline_and_late_response(self):
        await self.start()
        clock = asyncio.get_running_loop().time
        start = clock()
        with self.assertRaisesRegex(PluginError, 'deadline'):
            await self.ask('slow')
        self.assertAlmostEqual(clock() - start, .5, delta=.075)
        self.assertEqual(self.c.advisory_failures, 1)
        self.assertEqual(await self.ask(), RESULT)
        self.assertFalse(self.c.expired_advice)

    async def test_queue_budget(self):
        await self.start()
        used = self.c.used.copy()
        async with self.c.advisory_lock:
            with self.assertRaisesRegex(PluginError, 'deadline'):
                await self.ask(timeout=.02)
        self.assertEqual(used, self.c.used)
        self.assertEqual(self.c.advisory_failures, 1)

    async def test_authorization(self):
        await self.start()
        for self.auth in (Authorization(), Authorization(True)):
            with self.assertRaises(PluginError):
                await self.ask()
        self.auth = Authorization(True, frozenset([PERMISSION]))
        self.c.manifest['permissions'].clear()
        with self.assertRaises(PluginError):
            await self.ask()
        self.assertEqual(self.c.advisory_failures, 0)
