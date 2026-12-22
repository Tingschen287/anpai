"""Prove the OpenCode build agent's tool policy without starting a model session."""
from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import MappingProxyType

from ._environment import child_environment
from ._supervisor_launch import SUPERVISOR_CAPABILITIES, TOOL_SERVER
from ._supervisor_tools import COMMANDS


ISOLATION_ENV = MappingProxyType({
    'OPENCODE_DISABLE_PROJECT_CONFIG': '1',
    'OPENCODE_CONFIG_PROJECT_DISABLE': '1',
    'OPENCODE_DISABLE_CLAUDE_CODE': '1',
    'OPENCODE_DISABLE_CLAUDE_CODE_PROMPT': '1',
    'OPENCODE_DISABLE_CLAUDE_CODE_SKILLS': '1',
    'OPENCODE_DISABLE_AUTOUPDATE': '1',
    'OPENCODE_DISABLE_FILEWATCHER': '1',
})
_CALLBACK = ('ANPAI_BASE_URL', 'ANPAI_SESSION', 'ANPAI_SESSION_AUTH')
_ACTIONS = tuple('anpai_' + name for name in COMMANDS)
_DENY = dict(action='*', resource='*', effect='deny')


@dataclass(frozen=True)
class _Launch:
    command: tuple[str, ...]
    env: Mapping[str, str] = field(repr=False)


def supervisor_mcp_servers(callback_env):
    """The three callback values belong only in the private ACP new/load frame."""
    env = []
    for name in _CALLBACK:
        value = callback_env.get(name) if isinstance(callback_env, Mapping) else None
        if not isinstance(value, str) or not value.strip() or '\0' in value:
            raise ValueError('OpenCode 主管回调凭据不完整。')
        env.append(dict(name=name, value=value))
    return [dict(name='anpai', command=sys.executable, args=['-I', '-B', str(TOOL_SERVER)], env=env)]


class _Refused(ValueError):
    """Only fixed diagnostics may leave the probe."""


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON field')
    return result


def _server_names(sources):
    names = set()
    for source in sources:
        # v2.6.6 also lists directory markers without a configuration document.
        if (isinstance(source, dict) and source.keys() == {'type', 'path'}
                and source['type'] == 'directory' and isinstance(source['path'], str) and source['path']):
            continue
        if not isinstance(source, dict) or not isinstance(source.get('info'), dict):
            raise _Refused('OpenCode debug config 的配置来源无效。')
        info = source['info']
        if any(info.get(key) not in (None, '', [], {}) for key in ('plugin', 'plugins', 'instructions')):
            raise _Refused('OpenCode debug config 检出插件或附加指令，无法隔离主管。')
        mcp = info.get('mcp', {})
        if not isinstance(mcp, dict):
            raise _Refused('OpenCode debug config 的 MCP 配置无效。')
        servers = mcp.get('servers') if mcp else {}
        if not isinstance(servers, dict) or any(
                not name.strip() or '\0' in name or not isinstance(server, dict)
                for name, server in servers.items()):
            raise _Refused('OpenCode debug config 的 MCP 服务配置无效。')
        if 'anpai' in servers:
            raise _Refused('OpenCode 用户 MCP 已占用 anpai 名称。')
        names.update(servers)
    return names


def _config(names):
    permissions = [_DENY, *(dict(action=name, resource='*', effect='allow') for name in _ACTIONS)]
    servers = {name: dict(type='local', command=['false'], disabled=True) for name in sorted(names)}
    return dict(permissions=permissions, mcp=dict(servers=servers))


def restricted_launch(env, servers):
    """Validate and snapshot the two overrides before the ACP reader thread starts."""
    try:
        if not isinstance(env, Mapping) or not isinstance(servers, (tuple, list)):
            raise ValueError
        overrides = dict(env)
        content = overrides.pop('OPENCODE_CONFIG_CONTENT')
        if overrides != ISOLATION_ENV or not isinstance(content, str):
            raise ValueError
        config = json.loads(content, object_pairs_hook=_unique_fields)
        expected = _config(_server_names([{'info': config}]))
        if config != expected:
            raise ValueError
        server, = servers
        private = supervisor_mcp_servers({item['name']: item['value'] for item in server['env']})
        if private != [server]:
            raise ValueError
    except (KeyError, ValueError, TypeError, RecursionError):
        raise ValueError('OpenCode 主管启动配置无效。') from None
    return {**overrides, 'OPENCODE_CONFIG_CONTENT': content}, tuple(private)


def _verify_build(agents):
    if any(not isinstance(agent, dict) or not isinstance(agent.get('id'), str) for agent in agents):
        raise _Refused('OpenCode debug agents 的代理列表无效。')
    builds = [agent for agent in agents if agent['id'] == 'build']
    if len(builds) != 1:
        raise _Refused('OpenCode debug agents 未找到唯一的 build 代理。')
    rules = builds[0].get('permissions')
    if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
        raise _Refused('OpenCode build 权限列表无效。')
    # Only the suffix after the last deny-all can grant access.
    allowed = set()
    for rule in reversed(rules):
        if rule == _DENY:
            if allowed != set(_ACTIONS):
                raise _Refused('OpenCode build 的 deny * 后缺少主管工具授权。')
            return
        if (rule.get('effect') == 'deny' and isinstance(rule.get('action'), str)
                and isinstance(rule.get('resource'), str)):
            continue
        action = rule.get('action')
        if action not in _ACTIONS or rule != dict(action=action, resource='*', effect='allow'):
            raise _Refused('OpenCode build 存在主管白名单以外的权限。')
        allowed.add(action)
    raise _Refused('OpenCode build 缺少 deny * 规则。')


class OpenCodeSupervisorProbe:
    """Cache both outcomes briefly. A binary or runtime change invalidates the proof."""
    capabilities = SUPERVISOR_CAPABILITIES

    def __init__(self, *, timeout=10, ttl=60):
        self.timeout, self.ttl = timeout, ttl
        self.lock = threading.Lock()
        self.cached = None

    @staticmethod
    def _identity(path):
        info = path.stat()
        return path, info.st_mtime_ns, info.st_size, info.st_ino, info.st_ctime_ns

    def check(self, command):
        if not command or len(command) != 1:
            return None, 'OpenCode 主管必须使用不带额外参数的 CLI。'
        with self.lock:
            try:
                env = child_environment('opencode')
                found = shutil.which(command[0], path=env.get('PATH', os.defpath))
                if not found or not TOOL_SERVER.is_file():
                    return None, '找不到可执行的 OpenCode CLI 或主管工具适配器。'
                path = Path(found).resolve(strict=True)
                key = (self._identity(path), tuple(sorted(env.items())))
            except (OSError, RuntimeError, TypeError, ValueError):
                return None, '无法确认 OpenCode 主管启动路径。'
            if self.cached and self.cached[0] == key and time.monotonic() < self.cached[1]:
                return self.cached[2]
            try:
                isolated = {**env, **ISOLATION_ENV}
                sources = self._debug(str(path), 'config', isolated)
                content = json.dumps(_config(_server_names(sources)), separators=(',', ':'))
                overrides = {**ISOLATION_ENV, 'OPENCODE_CONFIG_CONTENT': content}
                agents = self._debug(str(path), 'agents', {**env, **overrides})
                _verify_build(agents)
                if self._identity(path) != key[0]:
                    raise _Refused('OpenCode CLI 在核验期间已改变。')
                result = _Launch((str(path),), MappingProxyType(overrides)), None
            except _Refused as exc:
                result = None, str(exc)
            except (OSError, ValueError, subprocess.SubprocessError):
                result = None, '无法完成 OpenCode 主管限权核验。'
            self.cached = key, time.monotonic() + self.ttl, result
            return result

    def _debug(self, executable, kind, env):
        prefix = f'OpenCode debug {kind}'
        try:
            with tempfile.TemporaryDirectory(prefix='anpai-opencode-') as cwd:
                proc = subprocess.run([executable, '--standalone', 'debug', kind], cwd=cwd, env=env,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise _Refused(f'{prefix} 核验超时。') from None
        except OSError:
            raise _Refused(f'{prefix} 无法在临时目录运行。') from None
        if proc.returncode:
            raise _Refused(f'{prefix} 退出异常，无法证明主管限权。')
        try:
            data = json.loads(proc.stdout, object_pairs_hook=_unique_fields)
        except (ValueError, TypeError, RecursionError):
            raise _Refused(f'{prefix} 未返回有效 JSON。') from None
        if not isinstance(data, list):
            raise _Refused(f'{prefix} 未返回配置数组。')
        return data
