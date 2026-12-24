"""Bounded asynchronous NDJSON host. Callbacks run on the caller's event loop."""
import asyncio
from collections import deque
from dataclasses import dataclass, field
import errno
import json
import os
from pathlib import Path
import signal
import time

from .schema import RPC, loads, valid, validate_manifest

MAX_LINE = 1024 * 1024
MAX_REQUESTS = 4096
DEFAULT_PERMISSIONS = {'event.emit': 'events.emit', 'panel.update': 'panels.update',
                       'task.project': 'tasks.project', 'lifecycle.deliver': 'lifecycle.read',
                       'action.invoke': 'actions.invoke', 'dispatch.advise': 'dispatch.advise'}
DISPATCH_PATHS = {'ANPAI_DISPATCH_POLICY_DIR', 'ANPAI_DISPATCH_POLICY_REPO',
                  'ANPAI_DISPATCH_CONFIG_PATH', 'ANPAI_DISPATCH_POLICY_PATH',
                  'ANPAI_DISPATCH_REGISTRY_PATH', 'ANPAI_DISPATCH_MODELS_PATH'}


class PluginError(Exception):
    """Safe reason code only; never carries plugin text or request bodies."""


@dataclass(frozen=True)
class Authorization:
    enabled: bool = False
    grants: frozenset = frozenset()
    sources: frozenset = frozenset()
    trust: str = 'external'


@dataclass
class Connection:
    manifest: dict
    cwd: Path
    state: str = 'stopped'
    reason: str | None = None
    process: object = None
    attempts: int = 0  # Failures since the last graceful stop.
    retry_at: float = 0
    used: set = field(default_factory=set)
    graph_request_id: int = MAX_REQUESTS
    pending: dict = field(default_factory=dict)
    tasks: list = field(default_factory=list)
    cleanup: object = None
    launch: object = None
    reaped: bool = True
    load_error: bool = False
    logs: deque = field(default_factory=lambda: deque(maxlen=64))
    queue: object = None
    advisory_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    advisory_failures: int = 0
    expired_advice: set = field(default_factory=set)


class PluginHost:
    def __init__(self, *, authorize, emit, panel=None, project=None, gate=None,
                 timeout=30, stop_timeout=1, max_starts=3, backoff=1,
                 clock=time.monotonic, permissions=None, plugin_env=None):
        self.authorize, self.emit = authorize, emit
        self.handlers = {'event.emit': emit, 'panel.update': panel, 'task.project': project}
        self.gate = gate
        self.timeout, self.stop_timeout = timeout, stop_timeout
        self.max_starts, self.backoff, self.clock = max_starts, backoff, clock
        self.permissions = dict(DEFAULT_PERMISSIONS if permissions is None else permissions)
        self._plugin_env = {
            pid: {name: path for name, path in values.items()
                  if isinstance(path, str) and path and '\0' not in path and (
                      (name in DISPATCH_PATHS and Path(path).is_absolute()) or
                      (name == 'ANPAI_DISPATCH_POLICY_SUBDIR' and '\\' not in path
                       and all(part not in ('', '.', '..') and not part.startswith('-')
                               for part in path.split('/'))))}
            for pid, values in (plugin_env or {}).items()
        }
        self.connections = {}
        self._closed = False

    def discover(self, directory):
        """Read */manifest.json; reject every member of a duplicate-id group."""
        candidates, rejected = {}, {}
        for path in sorted(Path(directory).glob('*/manifest.json')):
            try:
                if path.stat().st_size > MAX_LINE:
                    raise ValueError('manifest too large')
                m = validate_manifest(loads(path.read_bytes()))
                candidates.setdefault(m['id'], []).append((path, m))
            except (OSError, ValueError, RecursionError) as e:
                rejected[str(path)] = str(e) if type(e) is ValueError else 'unreadable or invalid manifest'
        for pid, items in candidates.items():
            if len(items) != 1 or pid in self.connections:
                for path, _ in items:
                    rejected[str(path)] = 'duplicate plugin id'
                # Re-discovery cannot leave an earlier conflicting registration usable.
                if pid in self.connections:
                    self.connections[pid].load_error = True
                    self._fail(self.connections[pid], 'quarantined', 'duplicate plugin id')
                continue
            path, m = items[0]
            self.connections[pid] = Connection(m, path.parent.resolve())
        return rejected

    def status(self, plugin_id):
        c = self.connections[plugin_id]
        return dict(state=c.state, reason=c.reason, attempts=c.attempts,
                    retry_at=c.retry_at, pid=c.process.pid if c.process else None)

    def logs(self, plugin_id):
        return list(self.connections[plugin_id].logs)

    def _auth(self, c, method=None):
        if c.load_error:
            raise PluginError('duplicate plugin id')
        a = self.authorize(c.manifest['id'])
        if not a.enabled:
            raise PluginError('disabled')
        if method:
            p = self.permissions.get(method)
            if not p or p not in c.manifest['permissions'] or p not in a.grants:
                raise PluginError('permission denied')
        return a

    async def activate(self, activation):
        return await asyncio.gather(*(self.start(pid) for pid, c in self.connections.items()
                                      if activation in c.manifest['activation']), return_exceptions=True)

    async def start(self, plugin_id):
        c = self.connections[plugin_id]
        if self._closed:
            raise PluginError('host closed')
        self._auth(c)
        if c.cleanup:
            await c.cleanup
        if c.state in ('running', 'initializing', 'stopping'):
            raise PluginError('already started')
        if c.attempts >= self.max_starts or self.clock() < c.retry_at:
            raise PluginError('restart limited')
        c.state, c.reason = 'initializing', None
        c.launch = asyncio.current_task()
        c.used, c.pending, c.queue = set(), {}, asyncio.Queue(maxsize=16)
        c.graph_request_id = MAX_REQUESTS
        c.expired_advice.clear()
        # Allowlist rather than credential-name heuristics. No HOME or service tokens.
        env = {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'PYTHONUNBUFFERED': '1'}
        env.update(self._plugin_env.get(plugin_id, {}))
        try:
            c.process = await asyncio.create_subprocess_exec(*c.manifest['run'], cwd=c.cwd,
                env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=MAX_LINE + 1)
            c.reaped = False
            c.tasks = [asyncio.create_task(f(c)) for f in
                       (self._stdout, self._stderr, self._worker, self._watch)]
            if self._closed:
                self._fail(c, 'lost', 'host closed')
                raise PluginError(c.reason)
            await self._request(c, 'initialize', {'protocol_version': 1, 'plugin_id': plugin_id})
        except (OSError, PluginError):
            self._fail(c, 'crashed', 'launch or initialization failed')
            if c.cleanup:
                await c.cleanup
            c.launch = None
            raise PluginError(c.reason) from None
        c.launch = None

    def reset_advisory_circuit(self, plugin_id):
        self.connections[plugin_id].advisory_failures = 0

    def _check_advisory(self, c):
        self._auth(c, 'dispatch.advise')
        if c.advisory_failures >= 3:
            raise PluginError('advisory circuit open')
        if c.state != 'running':
            raise PluginError('request unavailable')

    async def advise_dispatch(self, plugin_id, params, *, timeout=0.5):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        c = self.connections.get(plugin_id)
        if c is None:
            raise PluginError('request unavailable')
        self._check_advisory(c)
        try:
            async with asyncio.timeout_at(deadline):
                async with c.advisory_lock:
                    self._check_advisory(c)
                    if loop.time() >= deadline:
                        raise TimeoutError
                    if not valid(RPC['$defs']['DispatchAdviseInput'], params):
                        raise PluginError('invalid request')
                    request_id = params['request_id']
                    allowed = {item['bot_id'] for item in params['candidates']}
                    try:
                        result = await self._request(c, 'dispatch.advise', params)
                        ranked = [item['bot_id'] for item in result['ranked']]
                        if (result['request_id'] != request_id or len(set(ranked)) != len(ranked)
                                or not allowed.issuperset(ranked)):
                            raise PluginError('invalid advisory result')
                    except PluginError:
                        c.advisory_failures += 1
                        raise
                    if loop.time() >= deadline:
                        raise TimeoutError
                    # Concurrent queue timeouts may already have opened the circuit.
                    self._check_advisory(c)
                    c.advisory_failures = 0
                    return result
        except TimeoutError:
            c.advisory_failures += 1
            raise PluginError('RPC deadline exceeded') from None

    async def request(self, plugin_id, method, params):
        c = self.connections[plugin_id]
        self._auth(c, method)
        if c.state != 'running' or method not in ('action.invoke', 'lifecycle.deliver'):
            raise PluginError('request unavailable')
        if method == 'action.invoke':
            action = next((a for a in c.manifest['actions'] if a['id'] == params.get('action')), None)
            if not action or not valid(action['parameters'], params.get('arguments')):
                raise PluginError('invalid action')
            # Caller supplies a trusted gate; unknown/external actions never execute here.
            if action['effect'] != 'local' or not self.gate or not self.gate(plugin_id, action, params):
                raise PluginError('gate denied')
        elif params.get('kind') not in c.manifest['subscriptions']:
            raise PluginError('undeclared subscription')
        return await self._request(c, method, params)

    async def _send(self, c, packet):
        raw = json.dumps(packet, ensure_ascii=False, allow_nan=False).encode() + b'\n'
        if len(raw) - 1 > MAX_LINE:
            raise PluginError('outbound line too large')
        async with asyncio.timeout(self.timeout):
            c.process.stdin.write(raw)
            await c.process.stdin.drain()

    async def _request(self, c, method, params):
        if len(c.pending) >= 16 or len(c.used) >= MAX_REQUESTS:
            self._fail(c, 'quarantined', 'request budget exceeded')
            raise PluginError(c.reason)
        if c.manifest['id'] == 'graph':
            # Graph (including the previous release) starts its counter at the
            # initialize ID and increases it. Reserve IDs 1..4096 for host
            # requests and initialize with 4096, so Graph emits above that
            # range. The unchanged v1 wire format still accepts older peers.
            rid = c.graph_request_id
            while rid > 0 and rid in c.used:
                rid -= 1
            if rid == 0:
                self._fail(c, 'quarantined', 'request budget exceeded')
                raise PluginError(c.reason)
            c.graph_request_id = rid - 1
        else:
            rid = max(c.used, default=0) + 1
        packet = dict(jsonrpc='2.0', id=rid, method=method, params=params)
        if not valid(RPC, packet):
            raise PluginError('invalid request')
        c.used.add(rid)
        future = asyncio.get_running_loop().create_future()
        c.pending[rid] = (method, future)
        try:
            async with asyncio.timeout(self.timeout if method != 'shutdown' else self.stop_timeout):
                await self._send(c, packet)
                return await asyncio.shield(future)
        except TimeoutError:
            if method != 'dispatch.advise':
                self._fail(c, 'timed_out', 'RPC deadline exceeded')
            raise PluginError('RPC deadline exceeded') from None
        except (BrokenPipeError, ConnectionError):
            self._fail(c, 'lost', 'pipe disconnected')
            raise PluginError('pipe disconnected') from None
        except asyncio.CancelledError:
            if method != 'dispatch.advise':
                self._fail(c, 'lost', 'request cancelled; result unknown')
            raise
        finally:
            if c.pending.pop(rid, None) and method == 'dispatch.advise':
                # IDs are never reused within a connection (bounded by MAX_REQUESTS).
                c.expired_advice.add(rid)
            if future.done() and not future.cancelled():
                future.exception()
            else:
                future.cancel()

    async def _stdout(self, c):
        try:
            total = 0
            while True:
                line = await c.process.stdout.readline()
                if not line:
                    return
                total += len(line)
                if not line.endswith(b'\n') or len(line) - 1 > MAX_LINE or total > 16 * MAX_LINE:
                    raise ValueError()
                packet = loads(line.decode('utf-8'))
                # Let the worker reject malformed advice without losing the connection.
                rid = packet.get('id') if isinstance(packet, dict) else None
                advice = (type(rid) is int and 'method' not in packet and
                          (rid in c.expired_advice or c.pending.get(rid, (None,))[0] == 'dispatch.advise'))
                if not advice and not valid(RPC, packet):
                    raise ValueError()
                c.queue.put_nowait(packet)
        except (ValueError, UnicodeError, RecursionError, asyncio.QueueFull):
            self._fail(c, 'quarantined', 'invalid protocol or output budget exceeded')

    async def _stderr(self, c):
        total = 0
        while chunk := await c.process.stderr.read(4096):
            total += len(chunk)
            # Drop text entirely: even split secrets and request bodies cannot escape.
            c.logs.append({'stream': 'stderr', 'bytes': len(chunk), 'text': '[filtered]'})
            if total > MAX_LINE:
                self._fail(c, 'quarantined', 'stderr budget exceeded')
                return

    def _response(self, c, packet):
        rid = packet['id']
        if rid in c.expired_advice:
            c.expired_advice.remove(rid)
            return
        pending = c.pending.pop(rid, None)
        if not pending:
            raise PluginError('unexpected response id')
        method, future = pending
        if 'error' in packet:
            if method == 'dispatch.advise' and (packet.get('jsonrpc') != '2.0'
                    or set(packet) != {'jsonrpc', 'id', 'error'}):
                future.set_exception(PluginError('wrong error shape'))
                return
            future.set_exception(PluginError('plugin RPC error'))
            return
        branch = {'initialize': 0, 'shutdown': 1, 'lifecycle.deliver': 1,
                  'schedule.scan': 1, 'action.invoke': 2, 'dispatch.advise': 4}[method]
        schema = RPC['oneOf'][7]['properties']['result']['oneOf'][branch]
        if (set(packet) != {'jsonrpc', 'id', 'result'} or packet['jsonrpc'] != '2.0'
                or not valid(schema, packet['result'])):
            future.set_exception(PluginError('wrong result shape'))
            if method == 'dispatch.advise':
                return
            raise PluginError('wrong result shape')
        if method == 'initialize':
            c.state = 'running'
            c.advisory_failures = 0
        future.set_result(packet['result'])

    async def _worker(self, c):
        try:
            while True:
                p = await c.queue.get()
                if 'method' not in p:
                    self._response(c, p)
                    continue
                rid, method, params = p['id'], p['method'], p['params']
                if rid in c.used or len(c.used) >= 4096:
                    raise PluginError('duplicate id or request budget exceeded')
                c.used.add(rid)
                if c.state != 'running':
                    raise PluginError('request outside initialized lifetime')
                if method not in self.handlers:
                    raise PluginError('reverse method')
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
                    await self._send(c, dict(jsonrpc='2.0', id=rid,
                        error={'code': -32003, 'message': 'unauthorized'}))
                    continue
                async with asyncio.timeout(self.timeout):
                    result = await handler(c.manifest['id'], params, auth)
                    response = dict(jsonrpc='2.0', id=rid, result=result)
                    branch = 3 if method == 'task.project' else 1
                    if not valid(RPC['oneOf'][7]['properties']['result']['oneOf'][branch], result):
                        raise PluginError('invalid callback result')
                    await self._send(c, response)
        except TimeoutError:
            self._fail(c, 'timed_out', 'callback or write deadline exceeded')
        except Exception:
            self._fail(c, 'quarantined', 'protocol or callback failure')

    async def _watch(self, c):
        # wait() alone can block on pipes inherited by an orphaned grandchild.
        while c.process.returncode is None:
            await asyncio.sleep(.02)
        code = c.process.returncode
        if c.state not in ('stopped', 'stopping', 'quarantined', 'timed_out', 'lost', 'crashed'):
            self._fail(c, 'crashed' if code else 'lost', 'process exited')

    def _fail(self, c, state, reason):
        if c.state in ('quarantined', 'timed_out', 'lost', 'crashed'):
            return
        c.state, c.reason = state, reason
        c.attempts += 1
        c.retry_at = self.clock() + self.backoff * 2 ** (c.attempts - 1)
        for _, f in c.pending.values():
            if not f.done():
                f.set_exception(PluginError(reason))
        if c.process and not c.reaped and not c.cleanup:
            c.cleanup = asyncio.create_task(self._reap(c))

    async def _reap(self, c):
        if c.reaped:
            return
        # Kill the group even if the leader has exited. Darwin can report EPERM
        # for a zombie-only group, but it can also mean a live group denied the signal.
        waited = False
        try:
            os.killpg(c.process.pid, signal.SIGKILL)
        except OSError as exc:
            if exc.errno == errno.EPERM:
                try:
                    await asyncio.wait_for(c.process.wait(), timeout=self.stop_timeout)
                    waited = True
                except TimeoutError:
                    raise exc from None
            elif exc.errno != errno.ESRCH:
                raise
        for task in c.tasks:
            task.cancel()
        await asyncio.gather(*c.tasks, return_exceptions=True)
        if not waited:
            await c.process.wait()
        c.process.stdin.close()
        c.reaped = True
        c.cleanup = None

    async def _wait_launch(self, c):
        if c.launch is not None and c.launch is not asyncio.current_task():
            await asyncio.gather(c.launch, return_exceptions=True)

    async def stop(self, plugin_id):
        c = self.connections[plugin_id]
        if c.cleanup:
            await c.cleanup
        if c.process and not c.reaped:
            if c.state == 'initializing':
                reason = 'host closed' if self._closed else 'stopped while initializing'
                self._fail(c, 'lost', reason)
            if c.state == 'running':
                c.state = 'stopping'
                try:
                    result = await self._request(c, 'shutdown', {})
                    if not result['accepted']:
                        self._fail(c, 'crashed', 'shutdown rejected')
                except PluginError:
                    self._fail(c, 'crashed', 'shutdown failed')
            if c.cleanup:
                await c.cleanup
            else:
                c.cleanup = asyncio.create_task(self._reap(c))
                await c.cleanup
        if c.state == 'stopping':
            c.state = 'stopped'
            c.attempts, c.retry_at = 0, 0
        await self._wait_launch(c)

    async def close(self):
        self._closed = True
        await asyncio.gather(*(self.stop(pid) for pid in self.connections))
