"""Concurrent Graph/host requests and compatibility with the v1 wire format."""

import asyncio
from contextlib import chdir
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from core.backend._plugin_host import ServicePluginHost
from core.plugin_host import Authorization, PluginHost
from core.plugin_host.host import Connection
from plugins.graph import plugin


ROOT = Path(__file__).resolve().parents[3]


class Wire:
    def __init__(self, sink):
        self.sink = sink
        self.hold = False
        self.waiting = []

    def write(self, data):
        packet = json.loads(data)
        if self.hold and 'method' in packet:
            self.waiting.append((packet, data))
        else:
            self.sink(data)

    def flush(self):
        pass

    async def drain(self):
        pass

    def deliver(self):
        self.hold = False
        waiting, self.waiting = self.waiting, []
        for _, data in waiting:
            self.sink(data)


class GraphDuplexTests(unittest.IsolatedAsyncioTestCase):
    async def test_simultaneous_scan_and_action_do_not_quarantine(self):
        for host_class in (PluginHost, ServicePluginHost):
            with self.subTest(host=host_class.__name__), tempfile.TemporaryDirectory() as temp:
                manifest = json.loads((ROOT / 'plugins/graph/manifest.json').read_text())
                auth = Authorization(True, frozenset({'events.emit', 'actions.invoke'}),
                                     frozenset({'graph'}))
                events = []

                async def emit(_, params, __):
                    events.append(params)
                    return {'accepted': True}

                host = host_class(authorize=lambda _: auth, emit=emit, gate=lambda *_: True, timeout=1)
                connection = Connection(manifest, Path(temp), state='initializing')
                connection.queue = asyncio.Queue()
                host.connections['graph'] = connection
                reader = asyncio.StreamReader()
                to_graph = Wire(reader.feed_data)
                to_host = Wire(lambda data: connection.queue.put_nowait(json.loads(data)))
                connection.process = SimpleNamespace(stdin=to_graph)
                graph = plugin.Graph('controller', Path(temp), to_host)
                poll_stop = asyncio.Event()
                graph.poll = poll_stop.wait
                worker = asyncio.create_task(host._worker(connection))
                server = asyncio.create_task(graph.serve(reader))
                graph_request = host_request = None
                try:
                    with chdir(temp):
                        await host._request(connection, 'initialize', {'protocol_version': 1, 'plugin_id': 'graph'})
                        to_graph.hold = to_host.hold = True
                        graph_request = asyncio.create_task(graph.request(
                            'event.emit', plugin.ready_event('project', 'node')))
                        host_request = asyncio.create_task(host.request('graph', 'action.invoke', {
                            'invocation_id': 'a' * 32, 'action': 'rerun_node',
                            'arguments': {'project': 'project', 'node': 'node',
                                          'expected_status': 'rework', 'expected_attempt': 1}}))
                        async with asyncio.timeout(1):
                            while not to_graph.waiting or not to_host.waiting:
                                await asyncio.sleep(0)
                        sent_host = to_graph.waiting[0][0]['id']
                        sent_graph = to_host.waiting[0][0]['id']
                        to_graph.hold = to_host.hold = False
                        to_host.deliver()
                        to_graph.deliver()
                        _, pending = await asyncio.wait((graph_request, host_request), timeout=.5)
                        for task in pending:
                            task.cancel()
                        results = await asyncio.gather(graph_request, host_request, return_exceptions=True)
                        print(f'{host_class.__name__}: host={sent_host}, graph={sent_graph}, '
                              f'state={connection.state}, reason={connection.reason}, results={results!r}')
                        self.assertEqual(connection.state, 'running')
                        self.assertEqual(sent_host, 4095)
                        self.assertGreater(sent_graph, 4096)
                        self.assertEqual(results[0], {'accepted': True})
                        self.assertIn('output_ref', results[1])
                        self.assertEqual(events, [plugin.ready_event('project', 'node')])
                        # Reusing a plugin request ID is still a protocol error.
                        connection.queue.put_nowait({'jsonrpc': '2.0', 'id': sent_graph,
                            'method': 'event.emit', 'params': plugin.ready_event('project', 'node')})
                        async with asyncio.timeout(1):
                            while connection.state == 'running':
                                await asyncio.sleep(0)
                        self.assertEqual(connection.state, 'quarantined')
                finally:
                    for task in (graph_request, host_request, worker, server):
                        if task and not task.done():
                            task.cancel()
                    await asyncio.gather(*(task for task in (graph_request, host_request, worker, server) if task),
                                         return_exceptions=True)

    async def test_legacy_host_sequential_wire_remains_compatible(self):
        with tempfile.TemporaryDirectory() as temp, chdir(temp):
            reader, received = asyncio.StreamReader(), asyncio.Queue()
            graph = plugin.Graph('controller', Path(temp), Wire(lambda data: received.put_nowait(json.loads(data))))
            graph.poll = asyncio.Event().wait
            server = asyncio.create_task(graph.serve(reader))

            def send(packet):
                reader.feed_data(json.dumps({'jsonrpc': '2.0', **packet}).encode() + b'\n')

            try:
                send({'id': 1, 'method': 'initialize',
                      'params': {'protocol_version': 1, 'plugin_id': 'graph'}})
                self.assertEqual((await asyncio.wait_for(received.get(), 1))['id'], 1)
                request = asyncio.create_task(graph.request('event.emit', plugin.ready_event('project', 'node')))
                packet = await asyncio.wait_for(received.get(), 1)
                self.assertEqual((packet['id'], packet['method']), (2, 'event.emit'))
                send({'id': 2, 'result': {'accepted': True}})
                self.assertEqual(await request, {'accepted': True})
                send({'id': 3, 'method': 'action.invoke', 'params': {
                    'invocation_id': 'b' * 32, 'action': 'rerun_node',
                    'arguments': {'project': 'project', 'node': 'node',
                                  'expected_status': 'rework', 'expected_attempt': 1}}})
                response = await asyncio.wait_for(received.get(), 1)
                self.assertEqual(response['id'], 3)
                self.assertIn('output_ref', response['result'])
                send({'id': 4, 'method': 'shutdown', 'params': {}})
                self.assertEqual((await asyncio.wait_for(received.get(), 1))['result'], {'accepted': True})
                await asyncio.wait_for(server, 1)
            finally:
                if not server.done():
                    server.cancel()
                await asyncio.gather(server, return_exceptions=True)
