"""Prove the OpenCode build agent's tool policy without starting a model session."""
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import MappingProxyType

from ._environment import child_environment
from ._supervisor_launch import SUPERVISOR_CAPABILITIES, TOOL_SERVER
from ._supervisor_tools import COMMANDS, WORKSPACE_READ_ARG
from .supervisor import WORKSPACE_READ_TOOLS
from .mcp_catalog import is_valid_mcp_name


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
_WORKSPACE_ACTIONS = frozenset('anpai_' + name for name in WORKSPACE_READ_TOOLS)
DANGEROUS_MCP_DENY_ACTIONS = ('*_browser_run_code_unsafe',)
_DENY = dict(action='*', resource='*', effect='deny')


@dataclass(frozen=True)
class _Launch:
    command: tuple[str, ...]
    env: Mapping[str, str] = field(repr=False)


def supervisor_mcp_servers(callback_env, *, workspace_read=False):
    """The three callback values belong only in the private ACP new/load frame."""
    env = []
    for name in _CALLBACK:
        value = callback_env.get(name) if isinstance(callback_env, Mapping) else None
        if not isinstance(value, str) or not value.strip() or '\0' in value:
            raise ValueError('OpenCode 主管回调凭据不完整。')
        env.append(dict(name=name, value=value))
    args = ['-I', '-B', str(TOOL_SERVER)]
    if workspace_read:
        args.append(WORKSPACE_READ_ARG)
    return [dict(name='anpai', command=sys.executable, args=args, env=env)]


class _Refused(ValueError):
    """Only fixed diagnostics may leave the probe."""


def _validate_allowed_mcps(allowed_mcps):
    if isinstance(allowed_mcps, (str, bytes)):
        raise _Refused('OpenCode 主管 MCP 白名单格式无效。')
    names = []
    seen = set()
    for name in allowed_mcps:
        if not is_valid_mcp_name(name):
            raise _Refused('OpenCode 主管 MCP 白名单包含非法或保留名称。')
        if name not in seen:
            seen.add(name)
            names.append(name)
    if len(names) > 32:
        raise _Refused('OpenCode 主管 MCP 白名单超出上限。')
    return tuple(sorted(names))


def _identity(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise _Refused('OpenCode 启动文件或配置文件不是普通文件。')
    return path, info.st_mtime_ns, info.st_size, info.st_dev, info.st_ino, info.st_ctime_ns


def _user_config(env):
    """Select one provider document by metadata only. OpenCode reads it itself."""
    explicit = os.environ.get('OPENCODE_CONFIG')
    if explicit:
        return _identity(Path(explicit).expanduser().resolve(strict=True))
    base = env.get('XDG_CONFIG_HOME') or Path.home() / '.config'
    for filename in ('opencode.jsonc', 'opencode.json'):
        candidate = Path(base) / 'opencode' / filename
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        return _identity(candidate.resolve(strict=True))
    return None


def _check_directory(root):
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_uid != os.getuid() or root.resolve(strict=True) != root):
        raise _Refused('OpenCode 隔离目录已改变。')
    # The CLI may create empty directories. Never follow links or ignore read errors.
    for entry in root.iterdir():
        if not stat.S_ISDIR(entry.lstat().st_mode) or any(entry.iterdir()):
            raise _Refused('OpenCode 隔离目录含文件、链接或非空目录。')
    return info.st_dev, info.st_ino


class _IsolatedEnv(Mapping):
    """Read-only overrides bound to the temporary directory owned by one fresh proof."""

    def __init__(self, overrides, directory, directory_id, key):
        self._values = MappingProxyType(overrides)
        self._directory = directory
        self._directory_id = directory_id
        self._key = key

    def __getitem__(self, name):
        return self._values[name]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    @property
    def workspace_read(self):
        return self._key[-1]

    def verify(self, command, env):
        binary, config, runtime = self._key[:3]
        if (command != (str(binary[0]),) or _identity(binary[0]) != binary
                or tuple(sorted(env.items())) != runtime or _user_config(env) != config
                or _check_directory(Path(self['XDG_CONFIG_HOME'])) != self._directory_id):
            raise _Refused('OpenCode 可执行文件、配置或隔离目录在核验期间已改变。')

    def cleanup(self):
        # Only remove a directory we created, never a path supplied by a caller.
        self._directory.cleanup()


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON field')
    return result


def _server_names(sources, root, allow_slash_commands=False):
    names = set()
    for source in sources:
        if isinstance(source, dict) and source.get('type') == 'directory':
            path = source.get('path')
            if source.keys() != {'type', 'path'} or not isinstance(path, str) or not Path(path).is_absolute():
                raise _Refused('OpenCode debug config 的目录来源无效。')
            directory = Path(path).resolve()
            # A config directory can also contribute commands/ or agent files, so only
            # the empty directory this probe just created is an acceptable source.
            if directory.parent != root or (directory != root / 'opencode' and not directory.is_dir()):
                raise _Refused('OpenCode debug config 检出隔离目录以外的配置来源。')
            continue
        if not isinstance(source, dict) or not isinstance(source.get('info'), dict):
            raise _Refused('OpenCode debug config 的配置来源无效。')
        info = source['info']
        if any(info.get(key) not in (None, '', [], {}) for key in ('plugin', 'plugins', 'instructions')):
            raise _Refused('OpenCode debug config 检出插件或附加指令，无法隔离主管。')
        # User slash commands run inside the supervisor turn; refuse any non-empty definition
        # unless explicitly enabled for an owner human supervisor.
        if not allow_slash_commands and any(info.get(key) not in (None, '', [], {}) for key in ('command', 'commands')):
            raise _Refused('OpenCode debug config 检出用户自定义命令，无法隔离主管。')
        # Agent documents can replace the build prompt, so they cannot be isolated either.
        if any(info.get(key) not in (None, '', [], {}) for key in ('agent', 'agents')):
            raise _Refused('OpenCode debug config 检出用户自定义代理或系统提示，无法隔离主管。')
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


def _actions(workspace_read):
    return tuple(name for name in _ACTIONS if workspace_read or name not in _WORKSPACE_ACTIONS)


def _config(names, allowed_mcps=(), *, workspace_read=False):
    allowed = set(_validate_allowed_mcps(allowed_mcps))
    name_set = set(names)
    granted = sorted(name_set & allowed)
    disabled = sorted(name_set - allowed)
    permissions = [
        _DENY,
        *(dict(action=name, resource='*', effect='allow') for name in _actions(workspace_read)),
        *(dict(action=f'{name}_*', resource='*', effect='allow') for name in granted),
        *(dict(action=action, resource='*', effect='deny')
          for action in DANGEROUS_MCP_DENY_ACTIONS),
    ]
    servers = {name: dict(type='local', command=['false'], disabled=True) for name in disabled}
    return dict(permissions=permissions, mcp=dict(servers=servers))


def restricted_launch(env, servers, command, runtime):
    """Validate and snapshot the two overrides before the ACP reader thread starts."""
    try:
        if not isinstance(env, _IsolatedEnv) or not isinstance(servers, (tuple, list)):
            raise ValueError
        env.verify(command, runtime)
        server, = servers
        private = supervisor_mcp_servers({item['name']: item['value'] for item in server['env']},
                                         workspace_read=env.workspace_read)
        if private != [server]:
            raise ValueError
    except (KeyError, ValueError, TypeError, OSError, RuntimeError):
        raise ValueError('OpenCode 主管启动配置无效。') from None
    return dict(env), tuple(private)


def _verify_build(agents, allowed_mcps=(), *, workspace_read=False):
    allowed_names = _validate_allowed_mcps(allowed_mcps)
    permitted_mcps = {f'{name}_*' for name in allowed_names}
    actions = set(_actions(workspace_read))
    permitted = actions | permitted_mcps
    if any(not isinstance(agent, dict) or not isinstance(agent.get('id'), str) for agent in agents):
        raise _Refused('OpenCode debug agents 的代理列表无效。')
    builds = [agent for agent in agents if agent['id'] == 'build']
    if len(builds) != 1:
        raise _Refused('OpenCode debug agents 未找到唯一的 build 代理。')
    build = builds[0]
    # A user prompt would be injected into every supervisor turn.
    if any(build.get(key) not in (None, '', [], {}) for key in ('system', 'prompt')):
        raise _Refused('OpenCode build 代理含自定义系统提示，无法隔离主管。')
    rules = build.get('permissions')
    if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
        raise _Refused('OpenCode build 权限列表无效。')
    # Only the suffix after the last deny-all can grant access.
    last = max((i for i, rule in enumerate(rules) if rule == _DENY), default=-1)
    if last < 0:
        raise _Refused('OpenCode build 缺少 deny * 规则。')
    allowed = set()
    denials = set()
    for rule in rules[last + 1:]:
        if (rule.get('effect') == 'deny' and isinstance(rule.get('action'), str)
                and isinstance(rule.get('resource'), str)):
            # Even a resource-specific denial breaks an unrestricted grant.
            allowed.difference_update(name for name in actions if fnmatchcase(name, rule['action']))
            allowed.difference_update(name for name in permitted_mcps
                                      if name == rule['action'] or fnmatchcase(name, rule['action']))
            if rule['resource'] == '*':
                denials.add(rule['action'])
            continue
        action = rule.get('action')
        if action not in permitted or rule != dict(action=action, resource='*', effect='allow'):
            raise _Refused('OpenCode build 存在主管白名单以外的权限。')
        allowed.add(action)
    if not actions <= allowed:
        raise _Refused('OpenCode build 的 deny * 后缺少有效的主管工具授权。')
    missing_denials = set(DANGEROUS_MCP_DENY_ACTIONS) - denials
    if missing_denials:
        raise _Refused('OpenCode build 缺少危险 MCP 操作的拒绝规则。')


class OpenCodeSupervisorProbe:
    """Cache both outcomes briefly. A binary or runtime change invalidates the proof."""
    capabilities = SUPERVISOR_CAPABILITIES

    def __init__(self, *, timeout=10, ttl=60):
        self.timeout, self.ttl = timeout, ttl
        self.lock = threading.Lock()
        self.cached = None

    def check(self, command, *, fresh=False, allowed_mcps=(), allow_slash_commands=False,
              workspace_read=False):
        if not command or len(command) != 1:
            return None, 'OpenCode 主管必须使用不带额外参数的 CLI。'
        with self.lock:
            try:
                normalized_mcps = _validate_allowed_mcps(allowed_mcps)
                if not isinstance(allow_slash_commands, bool):
                    raise _Refused('OpenCode 主管斜杠指令开关必须为布尔值。')
                if not isinstance(workspace_read, bool):
                    raise _Refused('OpenCode 主管工作区只读开关必须为布尔值。')
                env = child_environment('opencode')
                found = shutil.which(command[0], path=env.get('PATH', os.defpath))
                if not found or not TOOL_SERVER.is_file():
                    return None, '找不到可执行的 OpenCode CLI 或主管工具适配器。'
                path = Path(found).resolve(strict=True)
                config = _user_config(env)
                key = (_identity(path), config, tuple(sorted(env.items())), normalized_mcps, allow_slash_commands,
                       workspace_read)
            except _Refused as exc:
                return None, str(exc)
            except (OSError, RuntimeError, TypeError, ValueError):
                return None, '无法确认 OpenCode 主管启动路径或配置文件。'
            if not fresh and self.cached and self.cached[0] == key and time.monotonic() < self.cached[1]:
                return self.cached[2]
            try:
                result = self._prove(
                    str(path), env, key, fresh,
                    allowed_mcps=normalized_mcps,
                    allow_slash_commands=allow_slash_commands,
                    workspace_read=workspace_read,
                ), None
            except _Refused as exc:
                result = None, str(exc)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                result = None, '无法完成 OpenCode 主管限权核验。'
            if not fresh:
                self.cached = key, time.monotonic() + self.ttl, result
            elif result[0] is None:
                self.cached = None
            return result

    def _prove(self, executable, env, key, fresh, allowed_mcps=(), allow_slash_commands=False, *,
               workspace_read=False):
        with ExitStack() as pending:
            directory = tempfile.TemporaryDirectory(prefix='anpai-opencode-xdg-')
            pending.callback(directory.cleanup)
            root = Path(directory.name).resolve(strict=True)
            directory_id = _check_directory(root)
            overrides = {**ISOLATION_ENV, 'XDG_CONFIG_HOME': str(root)}
            if allow_slash_commands:
                overrides.pop('OPENCODE_DISABLE_CLAUDE_CODE_SKILLS', None)
            config = key[1]
            if config is not None:
                overrides['OPENCODE_CONFIG'] = str(config[0])
            # Discover server names before constructing the deny-by-default overlay.
            sources = self._debug(executable, 'config', {**env, **overrides})
            names = _server_names(sources, root, allow_slash_commands=allow_slash_commands)
            granted = tuple(sorted(names & set(allowed_mcps)))
            overrides['OPENCODE_CONFIG_CONTENT'] = json.dumps(
                _config(names, allowed_mcps=allowed_mcps, workspace_read=workspace_read), separators=(',', ':')
            )
            isolated = _IsolatedEnv(overrides, directory, directory_id, key)
            command = (executable,)
            isolated.verify(command, child_environment('opencode'))
            _verify_build(self._debug(executable, 'agents', {**env, **isolated}), allowed_mcps=granted,
                          workspace_read=workspace_read)
            isolated.verify(command, child_environment('opencode'))
            if fresh:
                pending.pop_all()  # The caller now owns the directory until ACP drains.
                return _Launch(command, isolated)
            # Status checks never retain a live directory or a reusable launch grant.
            return _Launch(command, MappingProxyType(overrides))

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
