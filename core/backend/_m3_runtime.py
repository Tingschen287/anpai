"""Service-owned event loop and conservative M3 component wiring."""
import asyncio
import hashlib
import json
import shutil
import threading
from functools import partial
from pathlib import Path

from core.gate import ActionGate, bind_gate
from core.limits import Quota, load_config
from core.plugin_host import Authorization, PluginError
from core.plugin_host.schema import valid
from core.store import StoreError

from .binding import ThreadBindings
from .events import atomic, rows
from ._external import EventStore, ExternalWork, ServiceIntake
from ._plugin_host import ServicePluginHost
from .registry import SCHEMAS

_PLUGIN_RELEASE_FILES = frozenset({
    'manifest.json', 'mapping.py', 'plugin.py', 'upstream.py', 'synthetic.ndjson', 'cron.py',
})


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
        self.host = ServicePluginHost(authorize=self.authorize, emit=self.emit, panel=self.panel,
                                      project=self.project, gate=self.action_gate.plugin_gate)
        self.bindings = ThreadBindings(self)
        self.loop = self.thread = None
        self._loop_lock = threading.Lock()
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
            sources = self.config.get('plugin_sources', {}).get(plugin_id, ())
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
        if 'plugin_dir' not in self.config and bundled.is_dir():
            for source in bundled.iterdir():
                if source.is_symlink():
                    raise ValueError('内置插件源必须是非链接目录')
                if source.is_dir() and (source / 'manifest.json').is_file():
                    _copy_plugin_release(source, directory / source.name)
        self.host.discover(directory)
        for plugin_id, connection in self.host.connections.items():
            manifest = connection.cwd / 'manifest.json'
            digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
            try:
                enabled = self.backend.store.get_plugin_access(plugin_id)['enabled']
            except StoreError as error:
                if error.code != 'NOT_FOUND':
                    raise
                enabled = False
            try:
                self.backend.store.register_plugin(plugin_id, digest, enabled=enabled,
                    declared_permissions=connection.manifest['permissions'])
                with self.backend.store._lock:
                    principal = 'plugin:' + plugin_id
                    existing = rows(self.backend.store, 'SELECT kind,via FROM principals WHERE id=?', principal)
                    if existing and existing[0] != {'kind': 'plugin', 'via': 'stdio'}:
                        raise StoreError('CONFLICT')
                    if not existing:
                        self.backend.store.register_principal(principal, 'plugin', 'stdio')
            except StoreError:
                connection.load_error = True
        with atomic(self.backend.store):
            self.bindings.reconcile()
        self.bindings.recover()
        pending = self.intake.recover()
        self.started = True
        self.work.recover()
        if any('startup' in c.manifest['activation'] and self.authorize(pid).enabled
               for pid, c in self.host.connections.items()):
            self._ensure_loop()
            asyncio.run_coroutine_threadsafe(self.host.activate('startup'), self.loop)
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
            if self.loop is None:
                self.loop = asyncio.new_event_loop()
                self.thread = threading.Thread(target=self.loop.run_forever, name='anpai-m3', daemon=True)
                self.thread.start()

    async def emit(self, plugin_id, params, authorization):
        if (not authorization.enabled or params.get('source') not in authorization.sources
                or 'events.emit' not in authorization.grants
                or not {'source', 'sender_id', 'dedupe_key', 'raw_text'} <= params.keys()
                or set(params) - {'source', 'sender_id', 'dedupe_key', 'raw_text', 'group_id', 'thread_id'}):
            raise StoreError('FORBIDDEN')
        receipt = partial(self.bindings.record_source, plugin_id)
        event = await asyncio.to_thread(self.intake.receive, **params, source_receipt=receipt,
                                        principal='plugin:' + plugin_id, trust=authorization.trust)
        self.schedule(event['id'])
        return {'accepted': True}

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

    async def project(self, plugin_id, params, authorization):
        # Store exposes only get_task_projection; no public writer can bind/record
        # a projection while preserving its ownership and revision constraints.
        raise StoreError('NOT_IMPLEMENTED')

    def schedule(self, event_id):
        if self.started and not self.backend.closing.is_set():
            self._ensure_loop()
            future = asyncio.run_coroutine_threadsafe(self.process(event_id), self.loop)
            future.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)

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
            asyncio.run_coroutine_threadsafe(self.intake.turn_finished(bot_id), self.loop)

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
        asyncio.run_coroutine_threadsafe(sync(), self.loop).result(timeout=35)

    def close(self):
        if self.loop is None:
            return
        async def stop():
            current = asyncio.current_task()
            pending = [task for task in asyncio.all_tasks() if task is not current]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await self.host.close()
        try:
            asyncio.run_coroutine_threadsafe(stop(), self.loop).result(timeout=5)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=5)
            if not self.thread.is_alive():
                self.loop.close()
            self.loop = None
