"""M3 test-mode fixtures F1–F6. Control-socket only. Not a public product API.

Production never imports this module. Each command drives a hook the product has
already left (`backend.plugin_host`, `probe.reached`, `probe.m3_*`, …). A hook
that is not there raises ``未实现入口``. 待 owner 确认: 额度怎么配与熔断恢复、
监听规则的群/类型/优先级、分诊失败是否重试、来源上下文与 thread 额度映射。
这里一律用现有字段、数组顺序、测试配置注入，失败后停下，不自动重试。
"""
import ast
import asyncio
import json
import os
import re
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

from core.plugin_host import validate_manifest

from .fake_claude import write_private

PLUGIN = Path(__file__).with_name('synthetic_plugin.py')
M3_BOUNDARIES = ('raw_saved', 'event_committed', 'triage_committed', 'route_committed',
                 'quota_committed', 'draft_committed')
PAIRS = {'bot': {'tokens', 'runs'}, 'source': {'wakeups'}, 'global': {'tokens', 'runs', 'wakeups'},
         'thread': {'turns', 'hops'}}
PERIOD = {'bot': 'day', 'source': 'day', 'global': 'day', 'thread': 'thread'}
REACHED = re.compile(r"reached\(\s*(?:[A-Za-z_][A-Za-z0-9_]*\s*,\s*)?['\"]([a-z_]+)['\"]")
_SCAN = None

TEXT = {
    'get_events': '未实现入口: GET /v1/events（消息中心列表）',
    'post_events': '未实现入口: POST /v1/events（HTTP 投递）',
    'get_plugins': '未实现入口: GET /v1/plugins',
    'get_v1_plugins_id': '未实现入口: GET /v1/plugins/{id}',
    'patch_v1_plugins_id': '未实现入口: PATCH /v1/plugins/{id}',
    'post_actions': '未实现入口: POST /v1/actions',
    'post_plugins_id_actions_action': '未实现入口: POST /v1/plugins/{id}/actions/{action}',
    'get_limits': '未实现入口: GET /v1/limits',
    'get_action_invocations': '未实现入口: GET /v1/action-invocations',
    'get_core_actions': '未实现入口: GET /v1/actions（动作目录）',
    'plugin_host': '未实现入口: backend.plugin_host（F 单把 PluginHost 接到服务）',
    'plugin_loop': '未实现入口: backend.plugin_loop（F 单运行中的 asyncio 循环）',
    'dingtalk_feed': '未实现入口: backend.dingtalk_feed（D 单钉钉合成上游：推送、断连、补拉、游标、确认丢失；不联网、不要账号）',
    'side_probe': '未实现入口: backend.side_probe（隔离与副作用探针；假外部动作只计数，不连接外部）',
    'snapshot_events': '未实现入口: snapshot.events（M3 快照应含授权范围内的事件）',
    'm3_triage': '未实现入口: backend.probe.m3_triage（分诊控制。待 owner 确认：失败后停下，不自动重试）',
    'm3_pause': '未实现入口: backend.probe.m3_pause（暂停分诊或排队投递）',
    'm3_limits': '未实现入口: backend.probe.m3_limits（额度测试配置。待 owner 确认：额度怎么配、熔断如何恢复）',
    'm3_clock': '未实现入口: backend.probe.m3_clock（额度受控时钟）',
    'm3_rules': '未实现入口: backend.probe.m3_rules（闸门规则测试配置，数组顺序）',
    'intake.record': '未实现入口: backend.intake.record（按事件的分诊尝试、完成和消息关联）',
    'restore_backup': '未实现入口: 备份恢复换 epoch',
    'm3_flood': '未实现入口: 慢消费者 4408（没有可灌满套接字的事件源）',
}
for _name in M3_BOUNDARIES:
    TEXT['boundary:' + _name] = f'未实现入口: 提交边界 {_name}（产品未调用 probe.reached）'


def missing(entry):
    raise ValueError(entry if str(entry).startswith('未实现入口:') else '未实现入口: ' + str(entry))


def product_scan():
    """Which M3 probe names the product source already calls. core/testing is excluded."""
    global _SCAN
    if _SCAN is not None:
        return _SCAN
    root = Path(__file__).resolve().parents[1]
    reached, blob = set(), []
    for path in root.rglob('*.py'):
        if 'testing' in path.parts:
            continue
        text = path.read_text(encoding='utf-8', errors='replace')
        blob.append(text)
        reached.update(REACHED.findall(text))
    joined = '\n'.join(blob)
    tokens = {name: name in joined for name in (
        'm3_triage', 'm3_pause', 'm3_limits', 'm3_clock', 'm3_rules', 'restore_backup', 'm3_flood')}
    _SCAN = {'reached': reached, 'tokens': tokens}
    return _SCAN


def _clock(value):
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError('m3 clock needs a timezone')
    return at.astimezone(timezone.utc)


def _limits(value):
    """Existing Limit dimensions only. 待 owner 确认: 不发明额度配置 API，不自动解除熔断。"""
    if not isinstance(value, list) or not value:
        raise ValueError('m3 limits must be a non-empty list')
    out = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError('m3 limit must be an object')
        scope, metric = item.get('scope'), item.get('metric')
        if scope not in PAIRS or metric not in PAIRS[scope] or item.get('period', PERIOD[scope]) != PERIOD[scope]:
            raise ValueError('m3 limit does not match the Limit contract')
        key, maximum = item.get('key'), item.get('maximum')
        if scope == 'global':
            key = '*'
        if not isinstance(key, str) or not key or type(maximum) is not int or maximum < 0:
            raise ValueError('m3 limit key or maximum')
        zone = item.get('timezone', 'Asia/Shanghai')
        if not isinstance(zone, str) or not zone:
            raise ValueError('m3 limit timezone')
        out.append({'scope': scope, 'key': key, 'metric': metric, 'period': PERIOD[scope],
                    'timezone': zone, 'maximum': maximum})
    return out


def _triage(value):
    """Fixed fields only. 待 owner 确认: 坏结果或超时后停下，不自动重试，不发明模型配置。"""
    if not isinstance(value, dict) or value.get('mode') not in ('fixed', 'invalid', 'timeout', 'off'):
        raise ValueError('m3 triage mode')
    mode, result = value['mode'], value.get('result')
    if mode == 'fixed':
        if (not isinstance(result, dict) or set(result) != {'category', 'urgency', 'summary'}
                or result['urgency'] not in ('low', 'normal', 'high')
                or any(not isinstance(result[k], str) or not result[k] for k in ('category', 'summary'))):
            raise ValueError('m3 triage result')
    elif mode == 'invalid' and result not in ('bad_json', 'missing', 'extra'):
        raise ValueError('m3 invalid triage')
    elif mode != 'fixed':
        result = result if mode == 'invalid' else None
    return {'mode': mode, 'result': result, 'retry': False}


def _rules(value):
    if not isinstance(value, list):
        raise ValueError('m3 rules')
    out = []
    for item in value:
        if (not isinstance(item, dict) or not isinstance(item.get('action'), str)
                or item.get('effect') not in ('local', 'external')
                or item.get('outcome') not in ('allow', 'decision', 'deny')):
            raise ValueError('m3 rule')
        out.append({'action': item['action'], 'effect': item['effect'], 'outcome': item['outcome']})
    return out


def parse_config(value):
    """Optional `m3` object on the test config. Unknown keys refuse to start."""
    if not isinstance(value, dict) or set(value) - {'timezone', 'limits', 'triage', 'rules'}:
        raise ValueError('test config: unknown m3 field')
    out = {}
    if 'timezone' in value:
        if not isinstance(value['timezone'], str) or not value['timezone']:
            raise ValueError('m3 timezone')
        out['timezone'] = value['timezone']
    if 'limits' in value:
        out['limits'] = _limits(value['limits'])
    if 'triage' in value:
        out['triage'] = _triage(value['triage'])
    if 'rules' in value:
        out['rules'] = _rules(value['rules'])
    return out


def _action():
    return {'id': 'echo', 'title': 'Echo', 'effect': 'local', 'parameters': {
        'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}}


class M3:
    def __init__(self, testmode):
        self.tm = testmode
        self.root = None
        self.tcp = 0  # fixture never opens a network socket; the counter stays 0

    def bind(self):
        if self.tm.state is None:
            raise RuntimeError('test mode has no state directory')
        self.root = self.tm.state / 'm3'
        self.plugins = self.root / 'plugins'
        self.plugins.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        spec = self.tm.config.get('m3') or {}
        # Stored for a product that already reads the probe. Not applied by this package.
        if spec.get('limits') is not None:
            self.tm.probe.m3_limits = spec['limits']
        if spec.get('triage') is not None:
            self.tm.probe.m3_triage = spec['triage']
        if spec.get('rules') is not None:
            self.tm.probe.m3_rules = spec['rules']
        if spec.get('timezone'):
            self.tm.probe.m3_timezone = spec['timezone']
        self.tm.probe.m3_retry = False

    def reset(self):
        probe = self.tm.probe
        probe.m3_triage = probe.m3_pause = probe.m3_limits = probe.m3_clock = probe.m3_rules = None
        probe.m3_timezone = None
        probe.m3_retry = False

    def handle(self, request):
        cmd = request.get('cmd')
        if cmd == 'hooks':
            return self.hooks()
        action = request.get('action')
        if cmd == 'f1':
            return self.f1(action, request)
        if cmd == 'f2':
            return self.f2(action, request)
        if cmd == 'f4':
            return self.f4(request)
        if cmd == 'f5':
            return self.f5(action, request)
        if cmd == 'f6':
            return self.f6()
        raise ValueError(f'unknown m3 cmd {cmd!r}')

    def hooks(self):
        backend, scan = self.tm.backend, product_scan()
        ops = set(backend.operations)
        present = {name: name in ops for name in (
            'get_events', 'post_events', 'get_plugins', 'get_v1_plugins_id', 'patch_v1_plugins_id',
            'post_actions', 'post_plugins_id_actions_action', 'get_limits', 'get_action_invocations',
            'get_core_actions')}
        present['plugin_host'] = getattr(backend, 'plugin_host', None) is not None
        present['plugin_loop'] = getattr(backend, 'plugin_loop', None) is not None
        present['dingtalk_feed'] = getattr(backend, 'dingtalk_feed', None) is not None
        present['side_probe'] = getattr(backend, 'side_probe', None) is not None
        present['snapshot_events'] = 'events' in getattr(backend.events, 'loaders', {})
        intake = getattr(backend, 'intake', None)
        present['intake.record'] = intake is not None and callable(getattr(intake, 'record', None))
        for token, key in scan['tokens'].items():
            present[token] = key or (token in ('m3_triage', 'm3_pause') and intake is not None)
        for name in M3_BOUNDARIES:
            present['boundary:' + name] = name in scan['reached']
        missing_text = {key: TEXT[key] for key, ok in present.items() if not ok and key in TEXT}
        return {'present': present, 'missing': missing_text, 'fixture_tcp': self.tcp, 'retry': False}

    def _wired(self, key):
        if not self.hooks()['present'].get(key):
            missing(TEXT[key])

    def _host(self):
        self._wired('plugin_host')
        self._wired('plugin_loop')
        loop = self.tm.backend.plugin_loop
        if not isinstance(loop, asyncio.AbstractEventLoop) or not loop.is_running():
            missing(TEXT['plugin_loop'])
        return self.tm.backend.plugin_host, loop

    def _submit(self, coro):
        _host, loop = self._host()
        try:
            return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=120)
        except Exception as exc:
            if '未实现入口' in str(exc):
                raise
            return {'started': False, 'error': type(exc).__name__, 'reason': str(exc)[:200]}

    def _dir(self, name):
        path = self.plugins / name
        if not name.isidentifier():
            raise ValueError('plugin directory name')
        return path

    def f1(self, action, request):
        if action == 'install':
            return self._install(request.get('plugins') or [])
        if action == 'discover':
            host, _loop = self._host()
            rejected = host.discover(self.plugins)
            return {'rejected': {str(k): str(v) for k, v in rejected.items()},
                    'ids': sorted(host.connections)}
        if action == 'start':
            host, _loop = self._host()
            result = self._submit(host.start(request['id']))
            status = host.status(request['id'])
            if isinstance(result, dict) and result.get('started') is False:
                return {**result, 'status': _public_status(status)}
            return {'started': True, 'status': _public_status(status)}
        if action == 'stop':
            host, _loop = self._host()
            self._submit(host.stop(request['id']))
            return {'status': _public_status(host.status(request['id']))}
        if action == 'status':
            host, _loop = self._host()
            return {'status': _public_status(host.status(request['id']))}
        if action == 'kick':
            return self._kick(request['id'], request.get('patch') or {})
        if action == 'audit':
            return {'items': _jsonl(self._dir(request['id']) / 'audit.jsonl')}
        if action == 'argv':
            path = self._dir(request['id']) / 'argv.json'
            if not path.is_file():
                missing('合成插件 argv 记录（插件未按清单 argv 启动）')
            return {'argv': json.loads(path.read_text(encoding='utf-8'))}
        raise ValueError(f'unknown f1 action {action!r}')

    def _install(self, plugins):
        ids = []
        for spec in plugins:
            if not isinstance(spec, dict):
                raise ValueError('plugin spec')
            directory = self._dir(spec.get('dir') or spec.get('id') or 'p')
            directory.mkdir(mode=0o700, exist_ok=True)
            kick = directory / 'kick.sock'
            if len(os.fsencode(kick)) >= 104:
                raise ValueError('unix socket path exceeds 104 bytes')
            if 'raw' in spec:
                write_private(directory / 'manifest.json', json.dumps(spec['raw']))
                ids.append(spec.get('dir') or 'raw')
                continue
            pid = spec['id']
            # Contract permission names are event.emit and tasks.project. The host's
            # default map still looks up events.emit; F aligns that map. 待 owner 确认.
            run = [sys.executable, '-I', '-B', str(PLUGIN), '--home', str(directory)]
            extra = spec.get('extra_args') or []
            if not isinstance(extra, list) or not all(isinstance(a, str) and a for a in extra):
                raise ValueError('extra_args')
            manifest = {'id': pid, 'name': spec.get('name', 'Synthetic'), 'version': '1', 'run': run + extra,
                        'activation': spec.get('activation', ['startup']),
                        'events': spec.get('events', ['synthetic']), 'panels': [], 'subscriptions': [],
                        'permissions': spec.get('permissions', ['event.emit']), 'actions': [_action()]}
            validate_manifest(manifest)
            write_private(directory / 'manifest.json', json.dumps(manifest))
            cmd = {'on_initialize': spec.get('on_initialize', 'ok'), 'on_request': spec.get('on_request', 'ok'),
                   'on_shutdown': spec.get('on_shutdown', 'ok'), 'bad': spec.get('bad'),
                   'emit_after_init': bool(spec.get('emit_after_init', False)), 'emit_seq': 0, 'emits': [],
                   'record_argv': bool(spec.get('record_argv', False)), 'split': bool(spec.get('split', False))}
            write_private(directory / 'cmd.json', json.dumps(cmd))
            ids.append(pid)
        return {'ids': ids}

    def _kick(self, pid, patch):
        home = self._dir(pid)
        if not (home / 'pid').is_file():
            missing('合成插件进程（backend.plugin_host 未拉起）')
        cmd = json.loads((home / 'cmd.json').read_text(encoding='utf-8'))
        allowed = {'on_initialize', 'on_request', 'on_shutdown', 'bad', 'emits', 'split', 'emit_after_init'}
        if set(patch) - allowed:
            raise ValueError('unknown kick field')
        cmd.update(patch)
        if 'emits' in patch:
            cmd['emit_seq'] = cmd.get('emit_seq', 0) + 1
        write_private(home / 'cmd.json', json.dumps(cmd))
        sock_path = home / 'kick.sock'
        if not sock_path.exists():
            missing('合成插件控制口（插件未完成启动）')
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
            client.sendto(b'1', str(sock_path))
        return {'kicked': True, 'retry': False}

    def f2(self, action, request):
        probe, intake = self.tm.probe, getattr(self.tm.backend, 'intake', None)
        if action == 'pause':
            self._wired('m3_pause')
            pause = request.get('pause') or {}
            if set(pause) - {'triage', 'delivery'} or not all(isinstance(v, bool) for v in pause.values()):
                raise ValueError('pause')
            probe.m3_pause = {'triage': bool(pause.get('triage')), 'delivery': bool(pause.get('delivery'))}
            if intake is not None:
                if not callable(getattr(intake, 'pause_triage', None)) or not callable(getattr(intake, 'pause_delivery', None)):
                    missing(TEXT['m3_pause'])
                intake.pause_triage(probe.m3_pause['triage'])
                intake.pause_delivery(probe.m3_pause['delivery'])
            return {'pause': probe.m3_pause, 'retry': False}
        if action == 'triage':
            self._wired('m3_triage')
            probe.m3_triage = _triage(request.get('triage') or {})
            probe.m3_retry = False
            if intake is not None and hasattr(intake, 'set_triage'):
                intake.set_triage(probe.m3_triage['mode'], probe.m3_triage['result'])
            return {'mode': probe.m3_triage['mode'], 'retry': False}
        if action == 'record':
            if intake is None or not hasattr(intake, 'record'):
                missing(TEXT['intake.record'])
            value = intake.record(request['event_id'])
            if not isinstance(value, dict):
                raise ValueError('intake.record')
            return {k: value.get(k) for k in ('attempts', 'done', 'message_id', 'starts')}
        raise ValueError(f'unknown f2 action {action!r}')

    def f4(self, request):
        """Test-config injection. 待 owner 确认: 不提供额度写入或熔断恢复的公开 API。"""
        probe = self.tm.probe
        if 'limits' in request:
            self._wired('m3_limits')
            probe.m3_limits = _limits(request['limits'])
        if 'clock' in request:
            self._wired('m3_clock')
            probe.m3_clock = _clock(request['clock'])
            if request.get('timezone'):
                probe.m3_timezone = request['timezone']
        if 'rules' in request:
            self._wired('m3_rules')
            probe.m3_rules = _rules(request['rules'])
        probe.m3_retry = False
        return {'retry': False, 'armed': bool(probe.m3_limits or probe.m3_clock or probe.m3_rules)}

    def f5(self, action, request):
        feed = getattr(self.tm.backend, 'dingtalk_feed', None)
        if feed is None:
            missing(TEXT['dingtalk_feed'])
        if action == 'push':
            feed.push(request.get('message') or {})
        elif action == 'disconnect':
            feed.disconnect()
        elif action == 'catchup':
            feed.catchup(request.get('overlap') or [])
        elif action == 'lose_ack':
            feed.lose_ack()
        elif action == 'cursor':
            return {'cursor': feed.cursor()}
        else:
            raise ValueError(f'unknown f5 action {action!r}')
        return {'retry': False}

    def f6(self):
        probe = getattr(self.tm.backend, 'side_probe', None)
        if probe is None:
            missing(TEXT['side_probe'])
        calls = getattr(probe, 'external_calls', None)
        if type(calls) is not int:
            missing('backend.side_probe.external_calls')
        for name in ('tool_allowed', 'workspace_writable', 'memory_readable', 'send_credentials'):
            if not callable(getattr(probe, name, None)):
                missing('backend.side_probe.' + name)
        return {'external_calls': calls, 'fixture_tcp': self.tcp,
                'tool_allowed': bool(probe.tool_allowed('Bash(anpai:*)')),
                'workspace_writable': bool(probe.workspace_writable('outside')),
                'memory_readable': bool(probe.memory_readable()),
                'send_credentials': bool(probe.send_credentials())}


def _public_status(status):
    return {k: status.get(k) for k in ('state', 'reason', 'attempts', 'pid')}


def _jsonl(path):
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line]


def core_imports_plugin(root):
    """True when a core module imports plugins or dingtalk. Used by the acceptance script."""
    found = []
    for path in Path(root).rglob('*.py'):
        if 'testing' in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding='utf-8'))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                head = name.split('.')[0]
                if head in ('plugins', 'dingtalk') or name.startswith('plugins.'):
                    found.append(f'{path.name}:{name}')
    return found
