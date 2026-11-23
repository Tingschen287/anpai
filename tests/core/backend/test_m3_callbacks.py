import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, ledger
from core.backend._plugin_host import ServicePluginHost
from core.plugin_host import Authorization
from core.store import StoreError


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = ledger(self.tmp.name)
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, Path(self.tmp.name),
                               m3_config={'plugin_sources': {'p': ['synthetic']}})
        self.addCleanup(self.backend.close)
        self.manifest = {'id': 'p', 'name': 'Plugin', 'version': '1', 'activation': [], 'events': ['synthetic'],
            'panels': [{'id': 'list', 'title': 'List', 'slot': 'right', 'kind': 'list'}],
            'actions': [], 'permissions': ['panels.update', 'events.emit'], 'subscriptions': []}
        self.backend.m3.host.connections['p'] = SimpleNamespace(manifest=self.manifest, state='running',
                                                               reason=None, attempts=1, retry_at=0,
                                                               process=None)
        self.store.register_plugin('p', 'a' * 64, enabled=True, declared_permissions=self.manifest['permissions'])
        self.store.update_plugin_access('p', expected_revision=1, grants=self.manifest['permissions'])
        self.auth = Authorization(True, frozenset({'panels.update'}), frozenset(), 'external')

    async def test_panel_updates_are_filtered_persisted_and_readable(self):
        panel = {**self.manifest['panels'][0], 'data': {'items': [{'id': '1', 'label': 'password=secret'}]}}
        self.assertEqual(await self.backend.m3.panel('p', panel, self.auth), {'accepted': True})
        status, result = self.backend.handle('get_plugins_id_panels_panel', {'id': 'p', 'panel': 'list'}, {}, None, {})
        self.assertEqual(status, 200)
        self.assertNotIn('secret', str(result))
        self.assertEqual(self.store.stream_events()['items'][-1]['type'], 'panel.updated')
        with self.assertRaises(APIError):
            self.backend.handle('get_plugins_id_panels_panel', {'id': 'p', 'panel': 'other'}, {}, None, {})
        with self.assertRaises(StoreError):
            await self.backend.m3.panel('p', panel, Authorization())

    async def test_runtime_emit_requires_grant_and_still_receives_with_grant(self):
        runtime = self.backend.m3
        params = dict(source='synthetic', sender_id='u', dedupe_key='rpc', raw_text='body')
        with patch.object(runtime, 'schedule') as schedule:
            for grants in (frozenset(), frozenset({'panels.update'})):
                with self.subTest(grants=grants), patch.object(runtime.intake, 'receive') as receive:
                    auth = Authorization(True, grants, frozenset({'synthetic'}), 'external')
                    with self.assertRaises(StoreError) as caught:
                        await runtime.emit('p', params, auth)
                    self.assertEqual(caught.exception.code, 'FORBIDDEN')
                    receive.assert_not_called()
                    schedule.assert_not_called()
            self.assertEqual(self.store.list_events()['items'], [])
            self.store.register_principal('plugin:p', 'plugin', 'stdio')
            auth = Authorization(True, frozenset({'events.emit'}), frozenset({'synthetic'}), 'external')
            self.assertEqual(await runtime.emit('p', params, auth), {'accepted': True})
            event, = self.store.list_events()['items']
            self.assertEqual((event['source'], event['trust']), ('synthetic', 'external'))
            schedule.assert_called_once_with(event['id'])

    async def test_rpc_conflict_is_precise_and_connection_survives(self):
        count = 0
        async def emit(_pid, _params, _auth):
            nonlocal count
            count += 1
            if count == 1:
                raise StoreError('CONFLICT')
            return {'accepted': True}
        host = ServicePluginHost(authorize=lambda _: Authorization(True, frozenset({'events.emit'}),
                                                                   frozenset({'synthetic'})), emit=emit)
        sent = []
        async def send(_connection, packet):
            sent.append(packet)
        host._send = send
        c = SimpleNamespace(queue=asyncio.Queue(), used=set(), state='running', load_error=False,
            manifest={'id': 'p', 'permissions': ['events.emit'], 'events': ['synthetic']})
        worker = asyncio.create_task(host._worker(c))
        for number in (1, 2):
            await c.queue.put({'id': number, 'method': 'event.emit', 'params': {'source': 'synthetic'}})
        for _ in range(100):
            if len(sent) == 2:
                break
            await asyncio.sleep(.01)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(sent[0]['error'], {'code': -32602, 'message': 'CONFLICT'})
        self.assertEqual(sent[1]['result'], {'accepted': True})
        self.assertEqual(c.state, 'running')
