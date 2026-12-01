"""The restricted Claude Code launch for supervisor sessions, proven against the CLI's own --help.

A supervisor session may only run `anpai` through Bash and read files. That holds only while the
installed CLI accepts every switch below, so the service asks `claude --help` (no model call, no
configuration change) and refuses the supervisor whenever a switch is missing or the answer is
unreadable. The capability is never assumed; it is the result of that check.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

from ._environment import child_environment
from .policy import check_managed_settings, managed_settings_locations, read_managed_files

SUPERVISOR_TOOLS = ('Bash', 'Read', 'Glob', 'Grep')
# `run` implements the existing legacy dispatch route. `wait` remains prohibited.
SUPERVISOR_ALLOWED = tuple(f'Bash(anpai {name}:*)' for name in ('status', 'ask', 'task', 'dispatch', 'run'))
# (switch, value or None, evidence or None). Each switch must head an option of the CLI's --help
# before any supervisor starts; `evidence` must additionally match that option's description.
SUPERVISOR_SWITCHES = (
    ('--tools', ','.join(SUPERVISOR_TOOLS), None),
    ('--allowedTools', ','.join(SUPERVISOR_ALLOWED), None),
    ('--permission-prompts', 'none', r'\bnone\b'),  # anything that would prompt is denied, never asked
    ('--strict-mcp-config', None, None),  # no MCP server: none is passed
    ('--disable-slash-commands', None, None),  # no skills or custom commands
    ('--restricted', None, None),  # ignores user/project/local settings; code tools only as --tools names
    ('--safe-mode', None, None),  # no hooks, plugins, CLAUDE.md, agents or output styles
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
        return True, None


def supervisor_managed_policy_reason():
    """Reject local or cached managed policy that can override the supervisor launch."""
    try:
        locations = managed_settings_locations()
        if locations is not None:
            base, _, plists = locations
            settings = read_managed_files(base, Path.home() / '.claude/remote-settings.json', plists)
            allowed, _ = check_managed_settings(settings, None)  # no additional directories
            if allowed and not any(doc.get('allowManagedPermissionRulesOnly') for doc in settings.documents):
                return None
    except (OSError, RuntimeError, KeyError, ValueError):
        pass
    return '无法证明 Claude Code 托管策略与主管白名单兼容。'
