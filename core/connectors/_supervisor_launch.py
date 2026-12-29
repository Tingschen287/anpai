"""The restricted Claude Code launch for supervisor sessions, proven against the CLI's own --help.

A supervisor session uses no built-in tools and a local MCP adapter for `anpai`. This holds while the
installed CLI accepts every switch below, so the service asks `claude --help` (no model call, no
configuration change) and refuses the supervisor whenever a switch is missing or the answer is
unreadable. The capability is never assumed; it is the result of that check.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from ._environment import child_environment
from ._supervisor_tools import COMMANDS, WORKSPACE_READ_ARG
from .mcp_catalog import MAX_FILE_BYTES, _read_safe_file, is_valid_mcp_name
from .policy import check_managed_settings, managed_settings_locations, read_managed_files
from .supervisor import WORKSPACE_READ_TOOLS

SUPERVISOR_TOOLS = ()
SUPERVISOR_ALLOWED = tuple(f'mcp__anpai__{name}' for name in COMMANDS if name not in WORKSPACE_READ_TOOLS)
WORKSPACE_ALLOWED = tuple(f'mcp__anpai__{name}' for name in WORKSPACE_READ_TOOLS)
TOOL_SERVER = Path(__file__).with_name('_supervisor_tools.py').resolve()
_ANPAI_MCP_SERVER = {
    'type': 'stdio', 'command': sys.executable, 'args': ['-I', '-B', str(TOOL_SERVER)], 'alwaysLoad': True,
    'env': {'ANPAI_BASE_URL': '${ANPAI_BASE_URL}', 'ANPAI_SESSION': '${ANPAI_SESSION}'},
}
MCP_CONFIG = json.dumps({'mcpServers': {'anpai': _ANPAI_MCP_SERVER}}, separators=(',', ':'))
# `includeGitInstructions` and env.CLAUDE_CODE_DISABLE_FILE_MENTIONS are settings keys that --help
# does not describe. They stop the CLI from adding git context and from expanding `@file` mentions on
# its own, with no built-in tool involved. Both were verified with synthetic files against the real
# CLI and a local fake model (2.1.337, 2.1.339). A CLI that stops honouring them loses this
# hardening only; the empty tool set above is still proven by --help on every launch.
SETTINGS = '{"disableAllHooks":true,"disableClaudeAiConnectors":true,"autoMemoryEnabled":false,"includeGitInstructions":false,"env":{"CLAUDE_CODE_DISABLE_FILE_MENTIONS":"1"}}'
# Each switch must head an option in the CLI's --help. Validate named choices there too.
SUPERVISOR_SWITCHES = (
    ('--tools', ','.join(SUPERVISOR_TOOLS), r'""\s+for\s+none\b'),
    ('--allowedTools', ','.join(SUPERVISOR_ALLOWED), None),
    ('--permission-mode', 'manual', r'\bmanual\b'),
    ('--permission-prompts', 'none', r'\bnone\b'),
    ('--strict-mcp-config', None, None),
    ('--mcp-config', MCP_CONFIG, None),
    ('--settings', SETTINGS, None),
    ('--disable-slash-commands', None, None),
    ('--restricted', None, None),
    ('--no-chrome', None, None),
)
REQUIRED_SWITCHES = frozenset(switch for switch, _, _ in SUPERVISOR_SWITCHES)
# What a proven launch gives the service gate to narrow per request.
SUPERVISOR_CAPABILITIES = frozenset({'conversation', 'decision', 'task', 'dispatch', 'ledger_read_once',
                                     'workspace_read'})
_OPTION = re.compile(r'^  (?! )')


def supervisor_allowed(workspace_read=False):
    return (*SUPERVISOR_ALLOWED, *WORKSPACE_ALLOWED) if workspace_read else SUPERVISOR_ALLOWED


def _anpai_mcp_server(workspace_read):
    if workspace_read:
        return {**_ANPAI_MCP_SERVER, 'args': [*_ANPAI_MCP_SERVER['args'], WORKSPACE_READ_ARG]}
    return _ANPAI_MCP_SERVER


def supervisor_arguments(*, workspace_read=False):
    """The launch arguments in order; a variadic switch is always followed by another switch."""
    argv = []
    for switch, value, _ in SUPERVISOR_SWITCHES:
        if switch == '--allowedTools':
            value = ','.join(supervisor_allowed(workspace_read))
        elif switch == '--mcp-config' and workspace_read:
            value = json.dumps({'mcpServers': {'anpai': _anpai_mcp_server(True)}}, separators=(',', ':'))
        argv.append(switch)
        if value is not None:
            argv.append(value)
    return argv


def _noop_cleanup():
    return None


def _normalize_allowed_mcps(allowed_mcps):
    if isinstance(allowed_mcps, (str, bytes)):
        raise ValueError('allowed_mcps must be a sequence of MCP server names')
    names = []
    seen = set()
    for name in allowed_mcps:
        if not is_valid_mcp_name(name):
            raise ValueError(f'invalid or reserved MCP server name: {name!r}')
        if name not in seen:
            seen.add(name)
            names.append(name)
    if len(names) > 32:
        raise ValueError('allowed_mcps exceeds maximum of 32 items')
    return tuple(sorted(names))


def _load_claude_allowed_servers(claude_config_path, allowed_names):
    path = Path(claude_config_path) if claude_config_path is not None else Path.home() / '.claude.json'
    data = _read_safe_file(path, MAX_FILE_BYTES)
    if data is None:
        return {}
    try:
        doc = json.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
        return {}
    if not isinstance(doc, dict):
        return {}
    servers = doc.get('mcpServers')
    if not isinstance(servers, dict):
        return {}
    matched = {}
    for name in allowed_names:
        entry = servers.get(name)
        if isinstance(entry, dict):
            matched[name] = entry
    return matched


def owner_supervisor_launch_args(allowed_mcps=(), allow_slash_commands=False, claude_config_path=None,
                                 *, workspace_read=False):
    """Build restricted launch args for an owner human supervisor with optional MCP whitelist / slash commands.

    Returns `(argv_list, cleanup_callable)`. Never mutates `~/.claude.json`; when whitelisted MCP
    servers are matched, merges only those entries with `anpai` into a 0600 temporary JSON file
    for `--mcp-config` and returns a cleanup callable that safely removes it.
    """
    if not isinstance(allow_slash_commands, bool):
        raise ValueError('allow_slash_commands must be a boolean')
    normalized = _normalize_allowed_mcps(allowed_mcps)
    if not normalized and not allow_slash_commands:
        return supervisor_arguments(workspace_read=workspace_read), _noop_cleanup

    matched = _load_claude_allowed_servers(claude_config_path, normalized) if normalized else {}
    temp_path = None
    cleanup = _noop_cleanup
    if matched:
        merged = {'mcpServers': {'anpai': _anpai_mcp_server(workspace_read), **matched}}
        payload = json.dumps(merged, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        fd, raw_path = tempfile.mkstemp(prefix='anpai-mcp-', suffix='.json')
        temp_path = Path(raw_path)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                written += os.write(fd, view[written:])
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        else:
            os.close(fd)

        def _cleanup(target=temp_path):
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass

        cleanup = _cleanup

    matched_names = tuple(sorted(matched))
    argv = supervisor_arguments(workspace_read=workspace_read)
    if matched_names:
        allowed_tools = (*supervisor_allowed(workspace_read), *(f'mcp__{name}__*' for name in matched_names))
        argv[argv.index('--allowedTools') + 1] = ','.join(allowed_tools)
    if temp_path is not None:
        argv[argv.index('--mcp-config') + 1] = str(temp_path)
    if allow_slash_commands:
        argv.remove('--disable-slash-commands')
    return argv, cleanup


def option_blocks(help_text):
    """Map each long switch in the Options section to its description block.

    One option per two-space-indented line; aliases share the line (`--allowedTools, --allowed-tools
    <tools...>`), the value placeholder and description follow. Only leading flags count, so a
    switch merely mentioned inside another description never qualifies. Description lines are
    indented deeper than two spaces and belong to the option above them.
    """
    blocks, current = {}, None
    for line in help_text.splitlines():
        if _OPTION.match(line):
            current = None
            if not line.startswith('-', 2):
                continue
            current = [line]
            for token in line[2:].split():
                if not token.startswith('-'):
                    break
                if token.startswith('--'):
                    blocks[token.rstrip(',')] = current
        elif current is not None and line[:1].isspace():
            current.append(line)
        else:
            current = None
    return blocks


def unproven_switches(help_text):
    """Switches the help text does not list, or lists without the expected evidence."""
    blocks = option_blocks(help_text)
    missing = []
    for switch, _value, evidence in SUPERVISOR_SWITCHES:
        block = '\n'.join(blocks.get(switch, ()))
        if not block or (evidence and not re.search(evidence, block)):
            missing.append(switch)
    return missing


class SwitchProbe:
    """Ask the CLI's own --help whether every supervisor switch exists.

    The answer is kept per executable identity (path, inode, size, modification and change time)
    and launch environment, so a CLI upgrade is asked again. A failed check is retried after
    `retry` seconds: a slow start must not disable the supervisor for the life of the service.
    """

    def __init__(self, *, executable='claude', timeout=5, retry=60):
        self.executable, self.timeout, self.retry = executable, timeout, retry
        self.lock = threading.Lock()
        self.cached = None  # (key, expires or None, (executable, reason))

    def check(self, command):
        """Return the verified absolute executable and a refusal reason on failure."""
        if len(command) > 1:
            return None, 'Claude Code 主管不能使用带额外参数的启动命令。'
        try:
            env = child_environment('claude')
        except ValueError as exc:
            return None, getattr(exc, 'reason', None) or str(exc)
        found = shutil.which(command[0], path=env.get('PATH', os.defpath)) if command and command[0] else None
        if not found:
            return None, f'{self.executable} CLI executable not found or not executable'
        try:
            found = str(Path(found).resolve(strict=True))
            info = os.stat(found)
        except (OSError, RuntimeError):
            return None, f'{self.executable} CLI executable not found or not executable'
        key = (command, found, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
               tuple(sorted(env.items())))
        with self.lock:
            if self.cached is not None and self.cached[0] == key and (
                    self.cached[1] is None or time.monotonic() < self.cached[1]):
                return self.cached[2]
            supported, reason = self._prove([found, '--help'], env)
            result = (found if supported else None, reason)
            self.cached = (key, None if supported else time.monotonic() + self.retry, result)
            return result

    def _prove(self, argv, env):
        prefix = f'{self.executable} CLI --help'
        try:
            result = subprocess.run(argv, env=env, timeout=self.timeout, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return False, f'{prefix} timed out'
        except Exception as exc:  # noqa: BLE001 - an unusable CLI proves nothing
            return False, f'{prefix} could not start ({type(exc).__name__})'
        if result.returncode:
            return False, f'{prefix} exited with status {result.returncode}'
        text = result.stdout.decode('utf-8', 'replace')
        if not text.strip():
            return False, f'{prefix} produced no help output'
        missing = unproven_switches(text)
        if missing:
            return False, ('Claude Code 当前版本的 --help 缺少主管限权所需开关：' + '、'.join(missing)
                           + '。不能证明工具白名单，拒绝启动主管；请升级 Claude Code 后重试。')
        return True, None


def supervisor_managed_policy_reason():
    """Reject local or cached managed policy that can override the supervisor launch."""
    if not TOOL_SERVER.is_file():
        return 'Claude Code 主管工具适配器不可用。'
    try:
        locations = managed_settings_locations()
        if locations is not None:
            base, _, plists = locations
            try:
                (base / 'managed-mcp.json').lstat()
            except FileNotFoundError:
                pass
            else:
                return 'Claude Code 托管 MCP 覆盖了主管工具白名单。'
            settings = read_managed_files(base, Path.home() / '.claude/remote-settings.json', plists)
            allowed, _ = check_managed_settings(settings, None)  # no additional directories
            if allowed and not any(doc.get('allowManagedPermissionRulesOnly') for doc in settings.documents):
                return None
    except (OSError, RuntimeError, KeyError, ValueError):
        pass
    return '无法证明 Claude Code 托管策略与主管白名单兼容。'
