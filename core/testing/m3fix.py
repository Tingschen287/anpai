"""M3 control-socket fixtures. Imported only by explicit test mode.

owner 2026-11-11 已定 1A–4A：额度启动时读文件，熔断仅手动解除；
监听沿用现有字段与首条命中；单一默认分诊失败停下，无自动重试；
群/thread 标识由受信来源插件提供，每条仍先分诊。这里只注入测试配置，不实现产品规则。
"""
import ast
import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from .fake_claude import write_private

PLUGIN = Path(__file__).with_name('synthetic_plugin.py')
M3_BOUNDARIES = ('intake_raw_before', 'intake_raw_saved', 'intake_event_before',
                 'intake_event_saved', 'intake_triage_saved', 'intake_route_saved',
                 'intake_delivery_before', 'intake_delivery_saved', 'quota_before_commit',
                 'quota_committed', 'draft_committed')
TEXT = {'boundary:' + n: '未实现入口: 提交挂点 ' + n for n in M3_BOUNDARIES}


def missing(entry):
    raise ValueError(str(entry) if str(entry).startswith('未实现入口:') else '未实现入口: ' + str(entry))


def product_scan():
    # Recognize actual calls, including B/E helper calls; comments never count.
    found = set()
    for path in Path(__file__).resolve().parents[1].rglob('*.py'):
        if 'testing' in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ('reached', '_reached', '_checkpoint', '_boundary')
                    and node.args and isinstance(node.args[0], ast.Constant)):
                found.add(node.args[0].value)
    return {'reached': found}


def parse_config(value):
    if not isinstance(value, dict) or set(value) - {'timezone', 'limits', 'triage', 'rules', 'clock'}:
        raise ValueError('test config: unknown m3 field')
    if 'timezone' in value:
        ZoneInfo(value['timezone'])
    if 'limits' in value:
        from core.limits import Quota
        Quota(None, value['limits'], tz=value.get('timezone', 'UTC'))
    if 'clock' in value:
        try:
            at = datetime.fromisoformat(value['clock'])
            if at.utcoffset() is None:
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError('clock needs timezone') from None
    if 'triage' in value:
        spec = value['triage']
        if (not isinstance(spec, dict) or set(spec) - {'mode', 'result'}
                or spec.get('mode') not in ('fixed', 'invalid', 'timeout', 'off')):
            raise ValueError('invalid m3 triage mode')
        result = spec.get('result')
        if spec['mode'] == 'fixed' and (not isinstance(result, dict)
                or set(result) != {'category', 'urgency', 'summary'}
                or result['urgency'] not in ('low', 'normal', 'high')
                or any(not isinstance(v, str) or not v for v in result.values())):
            raise ValueError('invalid fixed triage')
    if 'rules' in value and (not isinstance(value['rules'], list) or any(
            set(r) != {'key', 'outcome'} or len(r['key']) != 3
            or r['outcome'] not in ('allow', 'decision', 'deny') for r in value['rules'])):
        raise ValueError('invalid m3 rule')
    return value


class M3:
    def __init__(self, testmode):
        self.tm = testmode
        self.release = threading.Event()
        self.release.set()
        self.records = {}
        self.saved = {}
        self.record_event_saved = None

    def bind(self):
        self.root = self.tm.state / 'm3'
        self.plugins = self.root / 'p'
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.plugins.mkdir(mode=0o700, exist_ok=True)
        b = self.tm.backend
        original = self.tm.probe.reached
        def reached(name):
            if self.tm.probe.armed == (name, 'exit'):
                from .recovery_fix import durable_snapshot
                durable_snapshot(self, name)
            write_private(self.root / 'boundary.json', json.dumps({'boundary': name}))
            original(name)
        self.tm.probe.reached = reached
        self.policy_saved = (dict(b.quota.limits), b.quota.zone, b.quota.clock, copy.deepcopy(b.action_gate.catalog))
        for name in ('intake', 'quota', 'action_gate'):
            obj = getattr(b, name, None)
            if obj is not None:
                obj.probe = self.tm.probe
        self.saved = {name: getattr(b.intake, name) for name in ('triage', 'timeout', 'busy')}
        self.delivery_paused = False
        b.intake.busy = lambda bot: self.delivery_paused or self.saved['busy'](bot)
        spec = self.tm.config.get('m3') or {}
        if 'triage' in spec:
            self.f2({'action': 'triage', 'triage': spec['triage']})
        if set(spec) - {'triage'}:
            self.f4(spec)

    def reset(self):
        self.release.set()
        if self.saved:
            b = self.tm.backend
            b.quota.limits, b.quota.zone, b.quota.clock, b.action_gate.catalog = copy.copy(self.policy_saved)
            b.quota.limits = dict(b.quota.limits)
            b.action_gate.catalog = copy.deepcopy(b.action_gate.catalog)
            for name, value in self.saved.items():
                setattr(self.tm.backend.intake, name, value)
            if self.record_event_saved is not None:
                b.store.record_event = self.record_event_saved
                self.record_event_saved = None

    def runtime(self):
        rt = getattr(self.tm.backend, 'm3', None)
        if rt is None or not hasattr(rt, 'host'):
            missing('backend.m3.host（服务真实插件宿主）')
        return rt

    def submit(self, make_coro):
        rt = self.runtime()
        rt._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(make_coro(), rt.loop)
        try:
            return future.result(timeout=40)
        except TimeoutError:
            future.cancel()
            raise ValueError('M3 fixture operation timed out') from None

    def handle(self, r):
        cmd = r.get('cmd')
        if cmd in ('wake', 'recovery'):
            from importlib import import_module
            return import_module('core.testing.' + cmd + '_fix').handle(self, r)
        if cmd == 'hooks':
            return {'boundaries': sorted(product_scan()['reached']),
                    'operations': sorted(self.tm.backend.operations)}
        if cmd == 'f1':
            return self.f1(r)
        if cmd == 'f2':
            return self.f2(r)
        if cmd == 'f4':
            return self.f4(r)
        if cmd == 'f5':
            return self.f5(r)
        if cmd == 'f6':
            if not getattr(self.tm.backend, 'm3', None):
                missing('F6 实际外部会话启动观测')
            from .wake_fix import handle
            return handle(self, {'action': 'observe'})
        missing('M3 控制命令 ' + str(cmd))

    def directory(self, name):
        if not isinstance(name, str) or not name.isidentifier():
            raise ValueError('invalid fixture directory')
        return self.plugins / name

    def f1(self, r):
        action = r['action']
        if action in ('request', 'observe', 'activate'):
            from .protocol_fix import control
            return control(self, r)
        if action == 'install':
            for s in r['plugins']:
                home = self.directory(s.get('dir', s.get('id')))
                home.mkdir(mode=0o700, exist_ok=True)
                manifest = s.get('raw')
                if manifest is None:
                    manifest = dict(id=s['id'], name='Synthetic', version='1',
                        run=['/usr/bin/env', 'LC_ALL=C', sys.executable, '-I', '-B', str(PLUGIN), '--home', str(home)] + s.get('extra_args', []),
                        activation=['startup'], events=s.get('events', ['S', 'T', 'synthetic']),
                        panels=[], actions=[], subscriptions=[], permissions=s.get('permissions', ['events.emit']))
                if 'raw' not in s:
                    manifest.update(s.get('manifest', {}))
                write_private(home / 'manifest.json', json.dumps(manifest))
                write_private(home / 'cmd.json', json.dumps(s.get('behavior', {})))
            return {'installed': True}
        rt = self.runtime()
        pid = r.get('id')
        if action == 'discover':
            before = set(rt.host.connections)
            rejected = rt.host.discover(self.plugins)
            # Same trusted registration entry points used by service discovery.
            for key, c in rt.host.connections.items():
                if key in before:
                    continue
                digest = hashlib.sha256((c.cwd / 'manifest.json').read_bytes()).hexdigest()
                from core.store import StoreError
                try:
                    enabled = self.tm.backend.store.get_plugin_access(key)['enabled']
                except StoreError as error:
                    if error.code != 'NOT_FOUND':
                        raise
                    enabled = False
                self.tm.backend.store.register_plugin(key, digest, enabled=enabled,
                    declared_permissions=c.manifest['permissions'])
                with self.tm.backend.store._lock:
                    existing = self.tm.backend.store._conn.execute(
                        'SELECT kind,via FROM principals WHERE id=?', ('plugin:' + key,)).fetchone()
                    if existing is None:
                        self.tm.backend.store.register_principal('plugin:' + key, 'plugin', 'stdio')
                    elif tuple(existing) != ('plugin', 'stdio'):
                        raise ValueError('plugin principal mismatch')
                rt.config.setdefault('plugin_sources', {})[key] = list(c.manifest['events'])
            return {'rejected': rejected, 'ids': sorted(rt.host.connections)}
        if action in ('start', 'stop'):
            try:
                self.submit(lambda: getattr(rt.host, action)(pid))
            except Exception as exc:
                return {'error_type': type(exc).__name__, 'status': rt.host.status(pid)}
            return {'status': rt.host.status(pid)}
        if action == 'status':
            return {'status': rt.host.status(pid)}
        home = self.directory(pid)
        if action == 'audit':
            path = home / 'audit.jsonl'
            return {'items': [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []}
        if action == 'kick':
            cfg = json.loads((home / 'cmd.json').read_text())
            cfg.pop('emits', None)
            cfg.update(r['patch'])
            cfg['emit_seq'] = cfg.get('emit_seq', 0) + 1
            write_private(home / 'cmd.json', json.dumps(cfg))
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.sendto(b'1', str(home / 'kick.sock'))
            return {'kicked': True}
        missing('F1 ' + str(action))

    def f2(self, r):
        intake = getattr(self.tm.backend, 'intake', None)
        if intake is None:
            missing('backend.intake 分诊注入')
        action = r['action']
        if action == 'delivery':
            self.delivery_paused = bool(r['paused'])
            return {'paused': self.delivery_paused}
        if action in ('process', 'drain'):
            return {'result': self.submit(lambda: intake.process(r['event_id'], r['bot_id'], retry=r.get('retry', False))
                    if action == 'process' else intake.drain(r['bot_id']))}
        if action == 'pause':
            (self.release.clear if r['paused'] else self.release.set)()
            return {'paused': not self.release.is_set()}
        if action == 'triage':
            spec = parse_config({'triage': r['triage']})['triage']
            async def triage(data):
                row = self.records.setdefault(data['event_id'], {'attempts': 0, 'completed': 0})
                row['attempts'] += 1
                while not self.release.is_set():
                    await asyncio.sleep(.01)
                if spec['mode'] == 'timeout':
                    await asyncio.sleep(120)
                value = spec.get('result') if spec['mode'] != 'off' else None
                row['completed'] += 1
                return value
            intake.triage, intake.timeout = triage, r.get('timeout', 30)
            return {'retry': False}
        if action == 'record':
            event = self.tm.backend.store.get_event(r['event_id'])
            return {**self.records.get(r['event_id'], {}), 'links': event.get('links', []),
                    'starts': sum(x.get('id') in {l.get('session_id') for l in event.get('links', [])}
                                  for x in self.tm.backend.connectors['fake'].external_starts)}
        missing('F2 ' + str(action))

    def f4(self, r):
        # owner 2026-11-11 1A：沿用启动额度形状；此测试注入不加配置 API、不解除熔断。
        b = self.tm.backend
        if 'limits' in r:
            from core.limits import Quota
            q = Quota(b.store, r['limits'], tz=r.get('timezone', 'UTC'), probe=self.tm.probe)
            b.quota.limits, b.quota.zone = q.limits, q.zone
        if 'clock' in r:
            at = datetime.fromisoformat(r['clock'])
            if at.utcoffset() is None:
                raise ValueError('clock needs timezone')
            b.quota.clock = lambda: at
            if self.record_event_saved is None:
                # The F4 clock is also the receipt clock, without changing lease
                # or other service clocks. This wrapper exists only in test mode.
                self.record_event_saved = b.store.record_event
                def record_event(*args, **kwargs):
                    kwargs.setdefault('received_at', b.quota.clock().isoformat())
                    return self.record_event_saved(*args, **kwargs)
                b.store.record_event = record_event
        if 'rules' in r:
            for rule in r['rules']:
                b.action_gate.set_outcome(tuple(rule['key']), rule['outcome'])
        return {'retry': False}

    def f5(self, r):
        if r['action'] == 'lose_ack':
            from .recovery_fix import lose_ack
            return lose_ack(self, r)
        rt = self.runtime()
        peer = rt.host.connections.get(r.get('id'))
        if peer is None:
            missing('F5 已发现的离线来源插件')
        home = peer.cwd
        action = r['action']
        if action == 'install':
            rt.config.setdefault('plugin_sources', {})[r['id']] = list(peer.manifest['events'])
            write_private(home / 'synthetic.ndjson', '')
            return {'installed': True}
        if action in ('push', 'catchup'):
            messages = [r['message']] if action == 'push' else r['messages']
            with (home / 'synthetic.ndjson').open('a') as stream:
                for message in messages:
                    stream.write(json.dumps(message, ensure_ascii=False) + '\n')
            return {'appended': len(messages)}
        if action == 'cursor':
            path = home / 'data/cursor.json'
            return {'cursor': json.loads(path.read_text()) if path.exists() else None}
        if action == 'disconnect':
            return self.f1({'action': 'stop', 'id': r['id']})
        missing('F5 持久化后丢确认控制' if action == 'lose_ack' else 'F5 ' + str(action))
