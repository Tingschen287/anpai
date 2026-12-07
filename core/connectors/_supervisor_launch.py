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
import threading
import time

from ._environment import child_environment
from ._supervisor_tools import COMMANDS
from .policy import check_managed_settings, managed_settings_locations, read_managed_files

# File-mention suppression is not described by --help; only an empirically tested CLI version
# may claim supervisor capability. Add a version after the headless synthetic-file probe passes.
FILE_MENTION_GUARD_VERSIONS = frozenset({'2.1.337'})
SUPERVISOR_TOOLS = ()
SUPERVISOR_ALLOWED = tuple(f'mcp__anpai__{name}' for name in COMMANDS)
TOOL_SERVER = Path(__file__).with_name('_supervisor_tools.py').resolve()
MCP_CONFIG = json.dumps({'mcpServers': {'anpai': {
    'type': 'stdio', 'command': sys.executable, 'args': ['-I', '-B', str(TOOL_SERVER)], 'alwaysLoad': True,
    'env': {'ANPAI_BASE_URL': '${ANPAI_BASE_URL}', 'ANPAI_SESSION': '${ANPAI_SESSION}'},
}}}, separators=(',', ':'))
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
SUPERVISOR_CAPABILITIES = frozenset({'conversation', 'decision', 'task', 'dispatch', 'ledger_read_once'})
_OPTION = re.compile(r'^  (?! )')


def supervisor_arguments():
    """The launch arguments in order; a variadic switch is always followed by another switch."""
    argv = []
    for switch, value, _ in SUPERVISOR_SWITCHES:
        argv.append(switch)
        if value is not None:
            argv.append(value)
    return argv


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
        # --help does not describe the setting that suppresses @file expansion. Refuse versions
        # whose behaviour has not been tested with synthetic files, including a failed probe.
        try:
            version = subprocess.run([argv[0], '--version'], env=env, timeout=self.timeout,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
            words = version.stdout.decode('utf-8', 'replace').split()
            proven = version.returncode == 0 and words and words[0] in FILE_MENTION_GUARD_VERSIONS
        except Exception:  # noqa: BLE001 - an unreadable version cannot prove this guard
            proven = False
        if not proven:
            return False, 'Claude Code 当前版本的 @文件 自动读取限制尚未验证，拒绝启动主管。'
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
