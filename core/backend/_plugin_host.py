"""Service host maps ledger errors to the contracted JSON-RPC responses."""
import asyncio

from core.plugin_host import PluginError, PluginHost
from core.plugin_host.schema import RPC, valid
from core.store import StoreError


class ServicePluginHost(PluginHost):
    async def scan_schedule(self, builtin, params):
        c = self.connections.get('schedule')
        if c is None or c is not builtin or c.state != 'running':
            raise PluginError('schedule scan unavailable')
        self._auth(c, 'event.emit')
        return await self._request(c, 'schedule.scan', params)

    async def _worker(self, c):
        try:
            while True:
                packet = await c.queue.get()
                if 'method' not in packet:
                    pending = c.pending.pop(packet['id'], None)
                    if not pending:
                        raise PluginError('unexpected response id')
                    method, future = pending
                    if 'error' in packet:
                        future.set_exception(PluginError('plugin RPC error'))
                        continue
                    branch = {'initialize': 0, 'shutdown': 1, 'lifecycle.deliver': 1,
                              'schedule.scan': 1, 'action.invoke': 2}[method]
                    if not valid(RPC['oneOf'][7]['properties']['result']['oneOf'][branch], packet['result']):
                        future.set_exception(PluginError('wrong result shape'))
                        raise PluginError('wrong result shape')
                    if method == 'initialize':
                        c.state = 'running'
                    future.set_result(packet['result'])
                    continue
                rid, method, params = packet['id'], packet['method'], packet['params']
                if rid in c.used or len(c.used) >= 4096 or c.state != 'running' or method not in self.handlers:
                    raise PluginError('invalid reverse request')
                c.used.add(rid)
                try:
                    auth = self._auth(c, method)
                    if method == 'event.emit' and (params['source'] not in auth.sources
                                                  or params['source'] not in c.manifest['events']):
                        raise PluginError('source denied')
                    if method == 'panel.update' and not any(
                            all(params[k] == panel[k] for k in ('id', 'kind', 'slot', 'title'))
                            for panel in c.manifest['panels']):
                        raise PluginError('panel denied')
                    handler = self.handlers[method]
                    if handler is None:
                        raise PluginError('handler unavailable')
                except PluginError:
                    await self._send(c, {'jsonrpc': '2.0', 'id': rid,
                                         'error': {'code': -32003, 'message': 'unauthorized'}})
                    continue
                try:
                    async with asyncio.timeout(self.timeout):
                        result = await handler(c.manifest['id'], params, auth)
                        branch = 3 if method == 'task.project' else 1
                        if not valid(RPC['oneOf'][7]['properties']['result']['oneOf'][branch], result):
                            raise PluginError('invalid callback result')
                        await self._send(c, {'jsonrpc': '2.0', 'id': rid, 'result': result})
                except StoreError as exc:
                    code = -32602 if exc.code in ('CONFLICT', 'IDEMPOTENCY_CONFLICT', 'INVALID_REQUEST') else (
                           -32003 if exc.code == 'FORBIDDEN' else -32603)
                    message = 'CONFLICT' if exc.code in ('CONFLICT', 'IDEMPOTENCY_CONFLICT') else (
                              exc.code if code != -32603 else 'internal error')
                    await self._send(c, {'jsonrpc': '2.0', 'id': rid, 'error': {'code': code, 'message': message}})
        except TimeoutError:
            self._fail(c, 'timed_out', 'callback or write deadline exceeded')
        except Exception:
            self._fail(c, 'quarantined', 'protocol or callback failure')
