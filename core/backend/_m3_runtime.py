"""Service-owned event loop and conservative M3 component wiring."""
import asyncio
import concurrent.futures
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import stat
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile

from core.gate import ActionGate, bind_gate
from core.limits import Quota, load_config
from core.lines_knowledge import weekly_review
from core.plugin_host import Authorization, PluginError
from core.plugin_host.schema import loads, valid
from core.store import StoreError
from core.store import schedule_rules
from core.store.schedule import ScheduleLedger

from .binding import ThreadBindings
from .events import atomic, rows
from ._external import EventStore, ExternalWork, ServiceIntake
from ._plugin_host import ServicePluginHost
from .registry import SCHEMAS
from .workspace_health import consume_schedule
from .workspace_project import backfill

# close() bounds. LAUNCH_GRACE is how long a plugin that is mid-fork gets to land
# so its connection owns the process; KILL_GRACE is how long a killed process gets
# to be collected. Everything stop() does shares CLOSE_TIMEOUT - KILL_GRACE, so the
# fallback kill still fits before close() returns: close() is bounded at CLOSE_TIMEOUT.
LAUNCH_GRACE = 2.0
KILL_GRACE = 1.0
CLOSE_TIMEOUT = 5.0

_PLUGIN_RELEASE_FILES = frozenset({
    'manifest.json', 'mapping.py', 'policy_adapter.py', 'plugin.py', 'upstream.py', 'synthetic.ndjson',
})


class CloseIncomplete(Exception):
    """Internal: stop() ran out of budget after killing; the caller collects."""

_LEGACY_GRAPH = {
    'manifest.json': '2f208f666d2e03535818f6d3a78cce375b07b6208c898b0a899379500fbe6f20',
    'plugin.py': 'a9d9f898042ef18f65678ec1a45a83c14125a4c7290a7c38e95f2b7be81484f6',
}
_PREVIOUS_GRAPH = {
    'manifest.json': '1ad4426a7e7315efa8e88036127e7b9f152869003fe143d7bd2bfc5a9a1f0449',
    'plugin.py': 'daf565ad8994c8768ca7fa6f9c862d279fca1d010fd76234a654249aa65eff20',
}
_CURRENT_GRAPH = {
    'manifest.json': 'e69cb0102e5ec1e9ce62fa1673cdca477f9280ef0e19b55b988cd0f88e1746d7',
    'plugin.py': 'cfef898f310046a7f57187de2da3fcd4771c4b2de32bb03a327cbeaf64fe8ffe',
}
_GRAPH_BEFORE_PANEL_REFRESH = {
    'manifest.json': '718e795356ac3876ae9c050a28b91bfcbccde19736c72ebc1770379fb1b9221f',
    'plugin.py': 'e4451ea7d2f738c49addf63a97323a710293acd20adc1058eeb8dfa8f5131cd3',
}
_LEGACY_SCHEDULE = '9d05f8cd5ac21f1016fac673811bae688b7c3d454ace1022ba93d7e650e49f31'
_LOG = logging.getLogger(__name__)
_WORKSPACE = 'workspace'
_WORKSPACE_PERMISSION = 'actions.invoke'
_MAX_WORKSPACE_RECEIPT = 1024 * 1024


def _copy_plugin_release(source, destination):
    if source.is_symlink() or not source.is_dir():
        raise ValueError('内置插件源必须是非链接目录')
    release = []
    for name in _PLUGIN_RELEASE_FILES:
        path = source / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError('内置插件发布文件必须是非链接普通文件')
        if path.is_file():
            release.append(path)
    if destination.is_symlink():
        raise ValueError('内置插件目标必须是非链接目录')
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path in release:
        target = destination / path.name
        if not target.exists() and not target.is_symlink():
            shutil.copy2(path, target, follow_symlinks=False)


def _stage_schedule(source, destination):
    """Stage the shared rules and recognize the service's own release."""
    manifest = destination / 'manifest.json'
    if manifest.is_symlink() or not manifest.is_file() or manifest.read_bytes() != (source / manifest.name).read_bytes():
        return False
    entry = destination / 'plugin.py'
    if entry.is_symlink() or not entry.is_file():
        return False
    shipped_entry = (source / entry.name).read_bytes()
    installed_entry = entry.read_bytes()
    if installed_entry != shipped_entry and hashlib.sha256(installed_entry).hexdigest() != _LEGACY_SCHEDULE:
        return False
    rules = destination / 'schedule_rules.py'
    if rules.is_symlink() or rules.exists() and not rules.is_file():
        return False
    # Publish complete files, keeping the existing manifest and its ledger grants.
    for target, data in ((rules, Path(schedule_rules.__file__).read_bytes()), (entry, shipped_entry)):
        if not target.exists() or target.read_bytes() != data:
            with NamedTemporaryFile(dir=destination, delete_on_close=False) as staged:
                staged.write(data)
                staged.close()
                Path(staged.name).replace(target)
    return True


def _atomic_file(path, data):
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as staged:
        try:
            staged.write(data)
            staged.close()
            Path(staged.name).replace(path)
        finally:
            Path(staged.name).unlink(missing_ok=True)


def _stage_graph(source, destination):
    """Recognize the shipped Graph, upgrading only the known previous release."""
    staged = {}
    for name, previous in _LEGACY_GRAPH.items():
        installed = destination / name
        if installed.is_symlink() or not installed.is_file():
            return False
        old, new = installed.read_bytes(), (source / name).read_bytes()
        if old != new:
            if hashlib.sha256(old).hexdigest() not in (
                    previous, _PREVIOUS_GRAPH[name], _CURRENT_GRAPH[name], _GRAPH_BEFORE_PANEL_REFRESH[name]):
                return False
            staged[installed] = new
    # Write the manifest last so an interrupted upgrade can finish on restart.
    for target in reversed(staged):
        _atomic_file(target, staged[target])
    return True


class _SyncProbe:
    def __init__(self, probe):
        self.probe = probe

    def reached(self, name):
        self.probe.reached(name)
        self.probe.hold()


class M3Runtime:
    def __init__(self, backend, config):
        self.backend, self.config = backend, config
        quota_config = load_config(backend.data_dir / 'limits.json')
        quota_config.update({k: config[k] for k in ('limits', 'timezone') if k in config})
        self.quota = Quota(backend.store, quota_config.get('limits'), tz=quota_config.get('timezone', 'UTC'))
        backend.store.configure_limits(self.quota.limits)
        self.action_gate = ActionGate(config.get('catalog'), issued_secrets=backend.redaction_values)
        bind_gate(backend.store, self.action_gate)
        self.work = ExternalWork(self)
        self.intake = ServiceIntake(EventStore(self), backend.data_dir, triage=config.get('triage'),
                                    timeout=config.get('triage_timeout', 1),
                                    quota=self.work.plan, busy=self.work.busy, deliver=self.work.deliver,
                                    configured_secrets=config.get('secrets', ()),
                                    issued_secrets=backend.issued_redaction_values)
        self.intake.work = self.work
        policy = config.get('dispatch_policy') or {}
        env = {'ANPAI_DISPATCH_' + key.upper(): str(policy[key])
               for key in ('policy_dir', 'policy_repo', 'policy_subdir', 'policy_path') if policy.get(key)}
        self.host = ServicePluginHost(plugin_env={'dispatch': env},
                                      authorize=self.authorize, emit=self.emit, panel=self.panel,
                                      project=self.project, gate=self.action_gate.plugin_gate)
        self.bindings = ThreadBindings(self)
        self.plans = ScheduleLedger(backend.store)
        self.graph_builtin = None
        self._graph_task = None
        self._halt = asyncio.Event()   # Asks the poll loops to leave between rounds.
        self._graph_lock = asyncio.Lock()
        self.schedule_builtin = None
        self.schedule_override = None
        self.workspace_builtin = None
        self._workspace_lock = asyncio.Lock()
        self._schedule_lock = asyncio.Lock()
        self._schedule_task = None
        # Scan progress in memory, tagged with the plan revision it was made under.
        self._schedule_through = {}
        self._schedule_through_revision = {}
        self._schedule_expected = {}
        self._schedule_receipts = []
        self.loop = self.thread = None
        self._loop_lock = threading.Lock()
        # Background coroutines this runtime submitted to its loop. close() cancels
        # only these. It never cancels asyncio.all_tasks(): that would also hit
        # asyncio's own subprocess pipe tasks, whose teardown cannot be interrupted.
        self._work = set()
        self._launching = set()
        self.started = False

    def audit_limit_denial(self, who=None):
        import uuid
        audit = {'code': 'FORBIDDEN', 'caller': who, 'operation': 'limits.reset'}
        self.backend.store.execute_idempotent('@anpai-limits', 'INTERNAL', '/limits/reset/denied',
            uuid.uuid4().hex, audit, lambda: (403, audit))

    def authorize(self, plugin_id):
        try:
            access = self.backend.store.get_plugin_access(plugin_id)
            declared = set(access['declared_permissions'] or ())
            if plugin_id == 'dispatch' and (
                    (self.config.get('dispatch_policy') or {}).get('enabled') is not True
                    or 'dispatch.advise' not in declared.intersection(access['grants'])):
                return Authorization()
            sources = set(self.config.get('plugin_sources', {}).get(plugin_id, ())) - {'graph'}
            if (plugin_id == 'graph' and self.graph_builtin is not None
                    and self.host.connections.get(plugin_id) is self.graph_builtin):
                sources = {'graph'}
            if plugin_id == 'schedule' and self.is_schedule_builtin():
                sources = ('schedule',)
            return Authorization(access['enabled'], frozenset(access['grants']) & declared,
                                 frozenset(sources), 'external')
        except (StoreError, TypeError):
            return Authorization()

    def start(self):
        if self.started:
            return
        directory = Path(self.config.get('plugin_dir', self.backend.data_dir / 'plugins'))
        if directory.is_symlink():
            raise ValueError('插件根目录必须是非链接目录')
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        bundled = Path(__file__).resolve().parents[2] / 'plugins'
        dispatch_root = graph_root = schedule_root = workspace_root = None
        if 'plugin_dir' not in self.config and bundled.is_dir():
            for source in bundled.iterdir():
                if source.is_symlink():
                    raise ValueError('内置插件源必须是非链接目录')
                if source.is_dir() and (source / 'manifest.json').is_file():
                    destination = directory / source.name
                    _copy_plugin_release(source, destination)
                    if source.name == 'schedule' and _stage_schedule(source, destination):
                        schedule_root = destination.resolve()
                    if source.name == 'graph' and _stage_graph(source, destination):
                        graph_root = destination.resolve()
                    if source.name == 'dispatch' and all(
                            not (destination / name).is_symlink() and (destination / name).is_file()
                            and (source / name).is_file()
                            and (destination / name).read_bytes() == (source / name).read_bytes()
                            for name in ('manifest.json', 'plugin.py', 'policy_adapter.py')):
                        dispatch_root = destination.resolve()
                    if source.name == _WORKSPACE:
                        installed = destination / 'manifest.json'
                        if not installed.is_symlink() and installed.is_file() and installed.read_bytes() == (
                                source / 'manifest.json').read_bytes():
                            workspace_root = destination.resolve()
        self.host.discover(directory)
        for plugin_id, connection in self.host.connections.items():
            manifest = connection.cwd / 'manifest.json'
            digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
            workspace_builtin = plugin_id == _WORKSPACE and connection.cwd == workspace_root
            first_install = False
            try:
                access = self.backend.store.get_plugin_access(plugin_id)
                enabled = access['enabled']
                previous = access['manifest_hash']
                if (plugin_id == 'graph' and connection.cwd == graph_root and previous != digest
                        and previous in (_LEGACY_GRAPH['manifest.json'], _PREVIOUS_GRAPH['manifest.json'],
                                         _CURRENT_GRAPH['manifest.json'])):
                    self.backend.store.upgrade_bundled_plugin(
                        plugin_id, previous, digest, connection.manifest['permissions'])
            except StoreError as error:
                if error.code != 'NOT_FOUND':
                    raise
                first_install = True
                enabled = workspace_builtin
            try:
                with atomic(self.backend.store):
                    access = self.backend.store.register_plugin(plugin_id, digest, enabled=enabled,
                        declared_permissions=connection.manifest['permissions'])
                    if first_install and workspace_builtin and access['revision'] == 1:
                        self.backend.store.update_plugin_access(plugin_id, expected_revision=1,
                                                                grants=[_WORKSPACE_PERMISSION])
                    principal = 'plugin:' + plugin_id
                    existing = rows(self.backend.store, 'SELECT kind,via FROM principals WHERE id=?', principal)
                    if existing and existing[0] != {'kind': 'plugin', 'via': 'stdio'}:
                        raise StoreError('CONFLICT')
                    if not existing:
                        self.backend.store.register_principal(principal, 'plugin', 'stdio')
            except StoreError:
                connection.load_error = True
            if plugin_id == 'dispatch' and connection.cwd == dispatch_root and not connection.load_error:
                connection.manifest['run'][0] = sys.executable
            if plugin_id == 'graph':
                if connection.cwd != graph_root:
                    connection.load_error = True
                elif not connection.load_error:
                    self.graph_builtin = connection
                    controller = bundled.parent / 'project-control' / 'projectctl.py'
                    workspace = getattr(self.backend.connectors.get('claude-code'), 'workspace', None)
                    connection.manifest['run'] = [
                        sys.executable, '-I', '-B', 'plugin.py', str(controller),
                        str(workspace or self.backend.data_dir.resolve()),
                    ]
            if plugin_id == _WORKSPACE:
                if not workspace_builtin:
                    connection.load_error = True
                elif not connection.load_error:
                    self.workspace_builtin = connection
                    entry = bundled / _WORKSPACE / 'plugin.py'
                    connection.manifest['run'] = [sys.executable, '-I', '-B', str(entry)]
                    if self.config.get('catalog') is None:
                        for descriptor in connection.manifest['actions']:
                            key = ('plugin', _WORKSPACE, descriptor['id'])
                            self.action_gate.catalog[key] = {
                                'effect': descriptor['effect'], 'outcome': 'allow', 'parameters': descriptor['parameters'],
                            }
            if plugin_id == 'schedule' and connection.cwd == schedule_root and not connection.load_error:
                self.schedule_builtin = connection
                connection.manifest['run'][:1] = ['/usr/bin/env', 'TZ=UTC', sys.executable]
        backfill(self)
        with atomic(self.backend.store):
            self.bindings.reconcile()
        self.bindings.recover()
        self.plans.recover_attempts()
        pending = self.intake.recover()
        self.started = True
        self.work.recover()
        if any('startup' in c.manifest['activation'] and self.authorize(pid).enabled
               for pid, c in self.host.connections.items()):
            self._ensure_loop()
            self._spawn(self.host.activate('startup'), launch=True)
        if self.graph_builtin is not None and self.authorize('graph').enabled:
            self.loop.call_soon_threadsafe(self._start_graph_poll)
        if self.is_schedule_builtin() and self.authorize('schedule').enabled:
            self.loop.call_soon_threadsafe(self._start_schedule_poll)
        for event in pending:
            if event.get('processing', {}).get('status') == 'pending':
                if event.get('route') == 'wake':
                    for link in event.get('links', []):
                        if link.get('bot_id'):
                            self.turn_finished(link['bot_id'])
                else:
                    self.schedule(event['id'])

    def _ensure_loop(self):
        with self._loop_lock:
            if self.loop is None and not self.backend.closing.is_set():
                self.loop = asyncio.new_event_loop()
                self.thread = threading.Thread(target=self.loop.run_forever, name='anpai-m3', daemon=True)
                self.thread.start()

    def _spawn(self, coro, *, launch=False):
        """Submit a background coroutine. `launch` marks one that may be forking a
        plugin: close() waits for it instead of cancelling it."""
        bucket = self._launching if launch else self._work
        loop = self.loop
        if loop is None:  # Closing, or never started: nothing may be submitted.
            coro.close()
            future = concurrent.futures.Future()
            future.cancel()
            return future

        async def run():
            task = asyncio.ensure_future(coro)
            bucket.add(task)
            try:
                return await task
            finally:
                bucket.discard(task)

        future = asyncio.run_coroutine_threadsafe(run(), loop)
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return future

    def deliver_workspace_action(self, invocation_id):
        """Claim a queued action and return the verified stdio receipt to its caller.

        The caller owns HTTP idempotency and finalizes the action after saving its
        content Ref. A delivery with uncertain effects cannot be started again.
        """
        if not isinstance(invocation_id, str) or not re.fullmatch('[a-f0-9]{32}', invocation_id):
            raise PluginError('invalid workspace invocation')
        if not self.started or self.backend.closing.is_set():
            raise PluginError('workspace runtime unavailable')
        if self.workspace_builtin is None or self.host.connections.get(_WORKSPACE) is not self.workspace_builtin:
            raise PluginError('workspace builtin unavailable')
        self.host._auth(self.workspace_builtin, 'action.invoke')
        self.sync_plugin(_WORKSPACE)
        future = self._spawn(self._deliver_workspace_action(invocation_id))
        try:
            return future.result(timeout=35)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise PluginError('workspace delivery timed out') from None

    async def _deliver_workspace_action(self, invocation_id):
        async with self._workspace_lock:
            connection = self.workspace_builtin
            if connection is None or self.host.connections.get(_WORKSPACE) is not connection:
                raise PluginError('workspace builtin unavailable')
            self.host._auth(connection, 'action.invoke')
            if connection.state != 'running':
                raise PluginError('workspace runtime unavailable')

            gate, store = self.action_gate, self.backend.store
            directory = connection.cwd / 'action-receipts'
            directory.mkdir(mode=0o700, exist_ok=True)
            dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            name = invocation_id + '.json'
            try:
                with atomic(store):
                    saved = store.get_action_invocation(invocation_id)
                    if (saved['target_kind'], saved['plugin_id'], saved['principal']) != ('plugin', _WORKSPACE, 'local'):
                        raise PluginError('invalid workspace action binding')
                    action = saved['action']
                    request = {'target': {'kind': 'plugin', 'plugin_id': _WORKSPACE},
                               'action': action, 'arguments': saved['arguments']}
                    verdict = gate.evaluate(request, path=(_WORKSPACE, action), declared_effect='local')
                    if (verdict['outcome'] != 'allow' or gate.filter_request(request) != request
                            or any(not value or '\x00' in value for value in request['arguments'].values()
                                   if isinstance(value, str))):
                        raise PluginError('workspace action denied')
                    self.host._auth(connection, 'action.invoke')
                    store.start_local_action(invocation_id)
                packet = {'invocation_id': invocation_id, 'action': action, 'arguments': request['arguments']}
                gate.arm_local(packet)
                try:
                    response = await self.host.request(_WORKSPACE, 'action.invoke', packet)
                    ref = response['output_ref']
                    if ref['path'] != 'action-receipts/' + name:
                        raise PluginError('invalid workspace receipt path')
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
                    with os.fdopen(fd, 'rb') as stream:
                        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                            raise PluginError('invalid workspace receipt')
                        data = stream.read(_MAX_WORKSPACE_RECEIPT + 1)
                    if len(data) > _MAX_WORKSPACE_RECEIPT or hashlib.sha256(data).hexdigest() != ref['sha256']:
                        raise PluginError('invalid workspace receipt digest')
                    result = loads(data)
                    if not isinstance(result, dict):
                        raise PluginError('invalid workspace receipt body')
                    os.unlink(name, dir_fd=dir_fd)
                    return result
                except (Exception, asyncio.CancelledError):
                    store.record_gate_check(invocation_id, 'allow', shadow=False, status='unknown')
                    raise
                finally:
                    gate.disarm_local(packet)
            finally:
                os.close(dir_fd)

    async def emit(self, plugin_id, params, authorization):
        if (not authorization.enabled or params.get('source') not in authorization.sources
                or 'events.emit' not in authorization.grants
                or not {'source', 'sender_id', 'dedupe_key', 'raw_text'} <= params.keys()
                or set(params) - {'source', 'sender_id', 'dedupe_key', 'raw_text', 'group_id', 'thread_id'}):
            raise StoreError('FORBIDDEN')
        if plugin_id == 'schedule' or params['source'] == 'schedule':
            return await self._emit_schedule(plugin_id, params)
        receipt = partial(self.bindings.record_source, plugin_id)
        event = await asyncio.to_thread(self.intake.receive, **params, source_receipt=receipt,
                                        principal='plugin:' + plugin_id, trust=authorization.trust)
        self.schedule(event['id'])
        return {'accepted': True}

    def is_schedule_builtin(self):
        c = self.host.connections.get('schedule')
        return c is not None and c is self.schedule_builtin and not c.load_error

    def schedule_now(self):
        return self.schedule_override or datetime.now(UTC)

    def _start_schedule_poll(self):
        if self._schedule_task is None:
            self._schedule_task = asyncio.create_task(self._schedule_poll())

    async def _idle(self, seconds):
        """Sleep one poll interval. Returns True when close() asked the loop to stop.

        The poll loops launch plugins, and a task cancelled while it is forking one
        deadlocks asyncio's own subprocess teardown (see close()). So they are never
        cancelled: they finish the round they are in and leave at this safe point."""
        sleep = asyncio.ensure_future(asyncio.sleep(seconds))
        halt = asyncio.ensure_future(self._halt.wait())
        try:
            await asyncio.wait((sleep, halt), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pending in (sleep, halt):
                pending.cancel()
            await asyncio.gather(sleep, halt, return_exceptions=True)
        return self._halt.is_set()

    async def _schedule_poll(self):
        while True:
            through = datetime.now(UTC)
            if self.schedule_override is None:
                try:
                    if not await self.scan_schedules(through):
                        _LOG.warning('schedule scan did not complete')
                except (PluginError, StoreError):
                    _LOG.warning('schedule scan did not complete')
            basis = min(through, datetime.now(UTC))
            wake = basis.replace(second=0, microsecond=0) + timedelta(minutes=1)
            retry = self.plans.next_retry(basis)
            if retry is not None:
                wake = min(wake, retry)
            if await self._idle(max(0, (wake - datetime.now(UTC)).total_seconds())):
                return

    async def scan_schedules(self, through, *, manual=False):
        async with self._schedule_lock:
            if not manual and self.schedule_override is not None:
                return True
            auth = self.authorize('schedule')
            if not self.is_schedule_builtin() or not auth.enabled or 'events.emit' not in auth.grants:
                return True
            c = self.schedule_builtin
            if c.state == 'initializing':
                return False
            self.plans.recover_attempts()
            utc = schedule_rules.utc_stamp(through)
            clock = (lambda: through) if manual else self.schedule_now
            items = {item['id']: item for item in self.plans.scan_plans()}
            complete = True
            for plan_id, nominal in self.plans.due_retries(through):
                accepted = await self._attempt_schedule(items[plan_id], schedule_rules.parse_utc(nominal),
                                                        clock, retry=True)
                complete = complete and accepted
            for plan_id, item in items.items():
                cutoff = item['after_utc']
                # Progress belongs to the definition that was scanned. A changed plan
                # starts over from its change, exactly as it does after a restart.
                if self._schedule_through_revision.get(plan_id, item['revision']) == item['revision']:
                    cutoff = max(cutoff, self._schedule_through.get(plan_id, ''))
                if utc <= cutoff:
                    continue
                plan = schedule_rules.Plan.parse({key: item[key] for key in schedule_rules.PLAN_FIELDS})
                nominal = await asyncio.to_thread(plan.latest, schedule_rules.parse_utc(cutoff), through)
                if nominal is not None:
                    accepted = await self._attempt_schedule(item, nominal, clock, retry=False)
                    complete = complete and accepted
                self._schedule_through[plan_id] = utc
                self._schedule_through_revision[plan_id] = item['revision']
            return complete

    async def _attempt_schedule(self, item, nominal, clock, *, retry):
        # Close already asked this round to stop. Claiming now would spend a delivery
        # chance on a slot that was never sent.
        if self._halt.is_set():
            return False
        slot = schedule_rules.utc_stamp(nominal)
        # A scan that read the definition before a change never claims or retries the
        # old slot, and a retry never carries a definition newer than its own attempt.
        seq = self.plans.claim_attempt(item['id'], slot, clock(), retry=retry,
                                       revision=item.get('revision'))
        if seq is None:
            return True
        plan = schedule_rules.Plan.parse({key: item[key] for key in schedule_rules.PLAN_FIELDS})
        event = plan.event(nominal)
        window = {key: item[key] for key in schedule_rules.PLAN_FIELDS}
        window['after_utc'] = schedule_rules.utc_stamp(nominal - timedelta(seconds=1))
        c = self.schedule_builtin
        accepted = False
        self._schedule_expected = {event['dedupe_key']: event}
        try:
            # Rotate before reaching the host's per-process RPC budget.
            if len(c.used) > 3800:
                await self.host.stop('schedule')
            if c.state != 'running':
                await self.host.start('schedule')
            result = await self.host.scan_schedule(c, {'utc': slot, 'plans': [window]})
            accepted = result['accepted']
        except PluginError:
            pass  # A failed RPC still consumes this persisted attempt.
        finally:
            # Close this attempt to new receipts, then drain writes that outlived the RPC.
            self._schedule_expected.clear()
            receipts, self._schedule_receipts = self._schedule_receipts, []
            received = await asyncio.gather(*receipts, return_exceptions=True)
        if c.cleanup is not None:
            await asyncio.shield(c.cleanup)
        acked_event_id = None
        if accepted:
            acked_event_id = next((value for value in received if isinstance(value, str)), None)
        return self.plans.finish_attempt(seq, acked_event_id)

    async def _emit_schedule(self, plugin_id, params):
        if (plugin_id != 'schedule' or not self.is_schedule_builtin()
                or params.keys() != {'source', 'sender_id', 'dedupe_key', 'raw_text'}
                or params['source'] != 'schedule' or params['sender_id'] != 'schedule'):
            raise StoreError('FORBIDDEN')
        expected = self._schedule_expected.get(params['dedupe_key'])
        receipt = asyncio.get_running_loop().run_in_executor(None, self._receive_schedule, params, expected)
        if expected is not None:
            self._schedule_receipts.append(receipt)
            await asyncio.shield(receipt)
        else:
            await receipt
        return {'accepted': True}

    def _receive_schedule(self, params, expected):
        fresh = False

        def receipt(event, inserted):
            nonlocal fresh
            if not self.is_schedule_builtin():
                raise StoreError('FORBIDDEN')
            self.bindings.record_source('schedule', event, inserted)
            if (event['sender_id'] != params['sender_id'] or event['trust'] != 'external'
                    or 'group_id' in event or 'thread_id' in event
                    or self.intake.files.read(event['raw_ref']) != params['raw_text']):
                raise StoreError('INVALID_REQUEST' if inserted else 'CONFLICT')
            fresh = inserted

        with self.backend.store._lock:
            event = self.plans.event_by_key(params['dedupe_key'])
            if event is not None:
                receipt(event, False)

        if expected is None:
            if event is not None:
                return event['id']
            raise StoreError('FORBIDDEN')
        body = json.loads(expected['raw_text'])
        try:
            if loads(params['raw_text']) != body:
                raise ValueError
        except (ValueError, RecursionError):
            raise StoreError('INVALID_REQUEST') from None
        if event is None:
            event = self.intake.receive(**params, principal='plugin:schedule',
                                        trust='external', source_receipt=receipt)
        if fresh:
            self.schedule(event['id'])
        consume_schedule(self, event, body)
        weekly_review.consume_schedule(self, event, body)
        return event['id']

    async def panel(self, plugin_id, params, authorization):
        if not authorization.enabled or 'panels.update' not in authorization.grants:
            raise StoreError('FORBIDDEN')
        try:
            panel = self.action_gate._filter(params)
        except ValueError:
            raise StoreError('INVALID_REQUEST') from None
        if panel.get('id') != params.get('id') or not valid(SCHEMAS['Panel'], panel):
            raise StoreError('INVALID_REQUEST')

        def commit():
            store = self.backend.store
            with atomic(store):
                live = self.authorize(plugin_id)
                connection = self.host.connections.get(plugin_id)
                if (connection is None or getattr(connection, 'load_error', False)
                        or not live.enabled or 'panels.update' not in live.grants):
                    raise StoreError('FORBIDDEN')
                store.append_stream_event('panel.updated', {'plugin_id': plugin_id, 'panel': panel})

        await asyncio.to_thread(commit)
        return {'accepted': True}

    def _start_graph_poll(self):
        if self._graph_task is None:
            self._graph_task = asyncio.create_task(self._graph_poll())

    async def _graph_poll(self):
        connection = self.graph_builtin
        while True:
            try:
                async with self._graph_lock:
                    await asyncio.to_thread(self._refresh_graph_bindings)
                    if self.authorize('graph').enabled:
                        # The stdio host bounds lifetime requests. Reconnect before
                        # normal polling would use up the connection budget.
                        if len(connection.used) >= 3500 and connection.state == 'running':
                            await self.host.stop('graph')
                        if connection.state not in ('running', 'initializing', 'stopping'):
                            await self.host.start('graph')
                        if connection.state == 'running':
                            self._graph_health(connection)
            except (OSError, PluginError, StoreError):
                if connection.state == 'running':
                    connection.reason = 'Graph 投影来源不可用'
            if await self._idle(1):
                return

    def _refresh_graph_bindings(self):
        # This private handoff exposes only the references owned by the built-in
        # Graph. It gives the plugin neither a ledger path nor general Task access.
        store = self.backend.store
        rerouted = []
        with atomic(store):
            access = self.authorize('graph')
            connection = self.graph_builtin
            enabled = (connection is not None and connection is self.host.connections.get('graph')
                       and not connection.load_error and access.enabled and 'tasks.project' in access.grants)
            panel_enabled = (connection is not None and connection is self.host.connections.get('graph')
                             and not connection.load_error and access.enabled and 'panels.update' in access.grants)
            bindings = store.graph_projection.bindings('graph') if enabled else {}
            confirmed = store.graph_projection.confirmed('graph', bindings) if enabled else {}
            for task_id, (params, applied) in confirmed.items():
                if not applied:
                    _, updated = store.graph_projection.apply(task_id, params['source_revision'])
                    if updated and updated['state'] in ('done', 'dropped'):
                        rerouted.extend(self.bindings.reconcile(task_id=task_id))
            receipts = {task_id: params for task_id, (params, _) in confirmed.items()}
        for event_id in rerouted:
            self.schedule(event_id)
        # These files are a retryable handoff, not part of the ledger commit.
        for name, contents in (('task-bindings.json', bindings), ('task-receipts.json', receipts),
                               ('panel-access.json', {'enabled': panel_enabled})):
            path = connection.cwd / name
            data = json.dumps(contents, sort_keys=True).encode()
            if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
                _atomic_file(path, data)

    @staticmethod
    def _graph_health(connection):
        try:
            path = connection.cwd / 'scan-status.json'
            if path.is_symlink() or not path.is_file():
                raise ValueError
            status = json.loads(path.read_bytes())
            if (status.get('pid') != connection.process.pid
                    or time.monotonic_ns() - status['started_ns'] > 60_000_000_000):
                raise ValueError
            unavailable = ('unavailable' in status['projects'].values()
                           or 'unavailable' in status.get('projections', {}).values())
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            unavailable = True
        connection.reason = 'Graph 投影来源不可用' if unavailable else None

    async def project(self, plugin_id, params, authorization):
        connection = self.host.connections.get(plugin_id)

        def check_access():
            live = self.authorize(plugin_id)
            if (connection is None or connection is not self.graph_builtin
                    or connection is not self.host.connections.get(plugin_id)
                    or connection.load_error or connection.state != 'running'
                    or not live.enabled or 'tasks.project' not in live.grants):
                raise StoreError('FORBIDDEN')

        if not authorization.enabled or 'tasks.project' not in authorization.grants:
            raise StoreError('FORBIDDEN')

        def commit():
            store = self.backend.store
            graph = store.graph_projection
            with atomic(store):
                check_access()
                graph.observe(plugin_id, params)
            task_id = params['task_id']
            with atomic(store):
                check_access()
                applied, updated = graph.apply(task_id, params['source_revision'])
                rerouted = (self.bindings.reconcile(task_id=task_id)
                            if updated and updated['state'] in ('done', 'dropped') else [])
            for event_id in rerouted:
                self.schedule(event_id)
            return {'projection': 'applied' if applied else 'pending',
                    'reason': None if applied else 'REVIEW_REQUIRED'}

        return await asyncio.to_thread(commit)

    def schedule(self, event_id):
        if self.started and not self.backend.closing.is_set():
            self._ensure_loop()
            self._spawn(self.process(event_id))

    async def process(self, event_id):
        store = self.backend.store
        event = store.get_event(event_id)
        state = event.get('processing', {})
        if event['route'] is not None or state.get('status') == 'failed':
            return
        retry = state.get('reason') == 'TRIAGE_RETRY_REQUESTED'
        delivery = self.bindings.ledger.delivery(event_id)
        rerouted = delivery and delivery['state'] == 'rerouted'
        if not retry and not rerouted and self.bindings.route_followup(event_id):
            return
        if not self.bindings.may_triage(event_id):
            return
        text = self.intake.event_text(event)
        matched = []
        for row in rows(store, 'SELECT id FROM bots ORDER BY rowid'):
            bot = store.get_bot(row['id'])
            for rule in bot['definition']['listen']['rules']:
                if all(value in text if key == 'text_contains' else event[key] == value
                       for key, value in rule['match'].items()):
                    matched.append(bot['id'])
                    break
        if retry and len(matched) == 1 and matched[0] != event['links'][0]['bot_id']:
            matched = []
        if len(matched) == 1:
            bot_id = matched[0]
            from core.intake import match_route
            bot = store.get_bot(bot_id)
            route = match_route(bot['definition']['listen'], event, text)
            if self.intake.triage is None:
                store.route_event(event_id, 'list', links=[{'bot_id': bot_id}], processing={
                    'stage': 'routed', 'status': 'limited', 'reason': '未配置分诊，已放入列表'})
                return
            reason = self.work.restriction(bot) if route == 'wake' else None
            if reason:
                store.route_event(event_id, 'list', links=[{'bot_id': bot_id}], processing={
                    'stage': 'routed', 'status': 'limited', 'reason': reason})
                return
            await self.intake.process(event_id, matched[0])
        else:
            reason = 'MULTIPLE_BOTS_OWNER_CONFIRMATION' if matched else 'NO_LISTENER'
            store.route_event(event_id, 'list', processing={'stage': 'routed', 'status': 'recovered', 'reason': reason})

    def turn_finished(self, bot_id):
        if self.started and not self.backend.closing.is_set():
            self._ensure_loop()
            self._spawn(self.intake.turn_finished(bot_id))

    def set_probe(self, probe):
        self.intake.probe = probe
        self.quota.probe = self.action_gate.probe = _SyncProbe(probe) if probe is not None else None

    def sync_plugin(self, plugin_id):
        if not self.started:
            return
        if self.loop is None and not self.authorize(plugin_id).enabled:
            return
        self._ensure_loop()
        async def sync():
            connection = self.host.connections[plugin_id]
            try:
                if not self.authorize(plugin_id).enabled:
                    await self.host.stop(plugin_id)
                elif connection.state not in ('running', 'initializing'):
                    await self.host.start(plugin_id)
            except PluginError as error:
                connection.reason = str(error)
        async def sync_schedule():
            async with self._schedule_lock:
                await sync()
                if self.is_schedule_builtin() and self.authorize('schedule').enabled:
                    self._start_schedule_poll()

        async def sync_graph():
            async with self._graph_lock:
                await asyncio.to_thread(self._refresh_graph_bindings)
                await sync()
                if self.authorize('graph').enabled:
                    self._start_graph_poll()

        async def sync_workspace():
            async with self._workspace_lock:
                await sync()

        if plugin_id == 'graph' and self.graph_builtin is not None:
            operation = sync_graph
        elif plugin_id == _WORKSPACE:
            operation = sync_workspace
        else:
            operation = sync_schedule if plugin_id == 'schedule' else sync
        self._spawn(operation(), launch=True).result(timeout=35)

    def close(self):
        """Stop the runtime within CLOSE_TIMEOUT and never leave a plugin process behind.

        Cancellation is a request, not a guarantee. A task that is forking a plugin
        cannot be interrupted: asyncio's subprocess teardown waits on pipe tasks that
        only finish if they are allowed to run, so cancelling it deadlocks. Anything
        that may be forking is therefore never cancelled: the poll loops leave at a
        safe point between rounds (see _idle), and a launch already under way is
        given LAUNCH_GRACE to land. close() then stops every plugin through the host
        (which kills and reaps what does not answer). If even that does not finish,
        the remaining process groups are killed synchronously and reported, and
        close() returns instead of raising, so the caller is never left with an
        unknown process state.
        """
        if self.loop is None:
            return
        loop, thread = self.loop, self.thread
        self.loop = None  # No new work may be submitted from here on.

        def live():
            return [c for c in self.host.connections.values()
                    if c.process is not None and c.process.returncode is None]

        def reap(c):
            """Collect a killed process. Only for the caller's thread: the loop's child
            watcher fills returncode, so waiting inside the loop would wait on itself.
            We waitpid only if the watcher has not, so we never race it for the status."""
            deadline = time.monotonic() + KILL_GRACE
            while time.monotonic() < deadline and c.process.returncode is None:
                time.sleep(.01)
            if c.process.returncode is None:
                try:
                    os.waitpid(c.process.pid, os.WNOHANG)
                except ChildProcessError:
                    pass  # The watcher got there first.

        def kill_all(*, collect=False):
            """SIGKILL what is left, and collect it too when asked. Synchronous syscalls
            only, so it works even when the loop is stuck. Never raises: it is the last
            line of defence. Collecting waits for the loop's child watcher, so only the
            caller's thread may do it; on the loop that would wait on itself."""
            left = [c for c in live()]
            for c in left:
                try:
                    os.killpg(c.process.pid, signal.SIGKILL)
                except OSError:
                    pass  # Already gone, or not ours to signal; reported either way.
            for c in left:
                if collect:
                    try:
                        reap(c)
                    except OSError:
                        pass
            return [c.manifest['id'] for c in left]

        async def stop():
            began = time.monotonic()

            def left():
                return max(0.0, CLOSE_TIMEOUT - KILL_GRACE - (time.monotonic() - began))

            # The poll loops are asked to leave, never cancelled: one may be forking.
            self._halt.set()
            for task in self._work:
                task.cancel()   # Plain work: nothing here forks, so a cancel is safe.
            # Waits that may be given up: a poll loop finishing its round, or a launch
            # landing so its connection owns the process. host.close() below rejects new
            # starts, fails initializing RPCs, and reaps every registered connection.
            polls = [t for t in (self._graph_task, self._schedule_task) if t is not None]
            try:
                if polls or self._work:
                    async with asyncio.timeout(LAUNCH_GRACE):
                        await asyncio.wait([*polls, *self._work])
                if self._launching:   # No new one can arrive: the loop is already closed to work.
                    async with asyncio.timeout(LAUNCH_GRACE):
                        await asyncio.wait(list(self._launching))
            except TimeoutError:
                pass
            unsettled = sorted(c.manifest['id'] for c in self.host.connections.values()
                               if c.state in ('initializing', 'running'))
            if self._launching or any(not t.done() for t in polls):
                _LOG.warning('Plugin launch did not settle before close: %s', unsettled)
            # Stopping the plugins is the one step that must happen, so it gets the rest
            # of the budget rather than being skipped when the waits above ran out.
            try:
                async with asyncio.timeout(left()):
                    await self.host.close()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # Out of budget, or a plugin's teardown failed. Say why here, with the
                # traceback, then kill; the caller's thread collects what is left, since
                # only it can wait on the loop.
                _LOG.warning('Plugin shutdown did not finish (%s); killing: %s',
                             type(error).__name__, kill_all(), exc_info=not isinstance(error, TimeoutError))
                raise CloseIncomplete from error
        try:
            asyncio.run_coroutine_threadsafe(stop(), loop).result(timeout=CLOSE_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Last resort: the loop did not finish stop(). Kill and collect from here,
            # and record what was left, rather than raise and leave the caller an
            # unknown process state.
            _LOG.warning('Plugin runtime close did not finish (%s); killed: %s',
                         type(error).__name__, kill_all(collect=True))
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=CLOSE_TIMEOUT)
            if not thread.is_alive():
                loop.close()
            self.thread = None
