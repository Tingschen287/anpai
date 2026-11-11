"""Fixed executable lookup and account home for external CLI policy."""
import os
import json
import plistlib
from pathlib import Path
import pwd
import stat
import sys
from dataclasses import dataclass


def account_home():
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def claude_executable():
    home = account_home()
    candidates = (home / '.local/bin/claude', Path('/usr/local/bin/claude'),
                  Path('/opt/homebrew/bin/claude'), Path('/usr/bin/claude'), Path('/bin/claude'))
    return str(next((path for path in candidates if path.is_file() and os.access(path, os.X_OK)), candidates[0]))


@dataclass(frozen=True)
class ManagedSettings:
    documents: tuple = ()
    uncertain: bool = False


def check_managed_settings(settings, isolated_dir):
    """Pure, conservative check of already parsed managed settings."""
    if not isinstance(settings, ManagedSettings) or not isinstance(settings.documents, tuple):
        return False, '无法确认托管策略，外部会话不启动'
    for document in settings.documents:
        if not isinstance(document, dict):
            return False, '无法解析托管策略，外部会话不启动'
        hooks = document.get('hooks', {})
        if not isinstance(hooks, dict):
            return False, '无法确认托管钩子，外部会话不启动'
        if hooks:
            return False, '托管策略含钩子，外部会话不启动'
        for key in ('policyHelper', 'apiKeyHelper', 'awsAuthRefresh', 'awsCredentialExport',
                    'gcpAuthRefresh', 'otelHeadersHelper', 'proxyAuthHelper', 'statusLine',
                    'subagentStatusLine', 'fileSuggestion'):
            if key in document and document[key] not in (None, '', {}):
                return False, '托管策略含辅助命令，外部会话不启动'
        permissions = document.get('permissions', {})
        if not isinstance(permissions, dict):
            return False, '无法确认托管目录，外部会话不启动'
        directories = permissions.get('additionalDirectories', [])
        if not isinstance(directories, list) or any(not isinstance(d, str) or not d for d in directories):
            return False, '无法确认托管目录，外部会话不启动'
        if any(not os.path.isabs(d) or os.path.normpath(d) != os.path.normpath(str(isolated_dir))
               for d in directories):
            return False, '托管策略含额外目录，外部会话不启动'
        # Unknown settings may introduce execution or affect the CLI's environment.
        if (set(document) - {'$schema', 'hooks', 'permissions', 'disableAllHooks'} or
                set(permissions) - {'additionalDirectories'}):
            return False, '无法确认托管策略的影响，外部会话不启动'
    if settings.uncertain:
        return False, '无法确认最终托管策略，外部会话不启动'
    return True, ''


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate managed setting')
        result[key] = value
    return result


def read_managed_settings():
    """Read only published policy locations, never login or credential files.

    A server policy can change while Claude starts or runs. Its final value cannot
    be established by inspecting the local cache, so real launches fail closed.
    """
    if sys.platform == 'darwin':
        base = Path('/Library/Application Support/ClaudeCode')
        user = pwd.getpwuid(os.getuid()).pw_name
        plists = (Path('/Library/Managed Preferences/com.anthropic.claudecode.plist'),
                  Path('/Library/Managed Preferences') / user / 'com.anthropic.claudecode.plist')
    elif sys.platform.startswith('linux'):
        base, plists = Path('/etc/claude-code'), ()
    else:
        return ManagedSettings(uncertain=True)
    # A cached remote document is not proof of the final server policy.
    return read_managed_files(base, account_home() / '.claude/remote-settings.json', plists, uncertain=True)


def read_managed_files(base, remote_cache, plists=(), *, uncertain=False):
    """Read the file-based sources; errors remain distinguishable from absence."""
    documents = []

    def read(path, plist=False):
        try:
            if path.is_symlink() or path.parent.is_symlink():
                raise ValueError('managed settings symlink cannot be verified')
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
            descriptor = os.open(path, flags)
            with os.fdopen(descriptor, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError('managed settings is not a regular file')
                content = stream.read(1024 * 1024 + 1)
        except FileNotFoundError:
            if path.is_symlink():
                raise ValueError('dangling managed settings') from None
            return
        if len(content) > 1024 * 1024:
            raise ValueError('managed settings too large')
        value = (plistlib.loads(content) if plist else
                 json.loads(content.decode('utf-8'), object_pairs_hook=_no_duplicates))
        if not isinstance(value, dict):
            raise ValueError('managed settings must be an object')
        documents.append(value)

    try:
        if base.is_symlink():
            raise ValueError('managed settings directory is a symlink')
        read(base / 'managed-settings.json')
        dropins = base / 'managed-settings.d'
        try:
            if dropins.is_symlink():
                raise ValueError('managed settings directory is a symlink')
            entries = sorted(dropins.iterdir())
        except FileNotFoundError:
            if dropins.is_symlink():
                raise ValueError('dangling managed settings directory') from None
            entries = []
        for path in entries:
            if not path.name.startswith('.') and path.name.endswith('.json'):
                read(path)
        for path in plists:
            read(path, plist=True)
        read(remote_cache)
    except (OSError, ValueError, UnicodeError, plistlib.InvalidFileException):
        return ManagedSettings(tuple(documents), uncertain=True)
    return ManagedSettings(tuple(documents), uncertain=uncertain)


def external_policy_decision(isolated_dir):
    try:
        return check_managed_settings(read_managed_settings(), isolated_dir)
    except Exception:  # An unavailable or malformed policy source must fail closed.
        return False, '无法确认最终托管策略，外部会话不启动'
