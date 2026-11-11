"""Fixed executable lookup and account home for external CLI policy."""
import os
import json
import plistlib
from pathlib import Path
import pwd
import stat
import sys
from dataclasses import dataclass
from xml.parsers.expat import ExpatError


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
        for key in ('$schema', 'model', 'language'):
            if key in document and not isinstance(document[key], str):
                return False, '无法解析托管策略，外部会话不启动'
        for key in ('disableAllHooks', 'alwaysThinkingEnabled', 'allowManagedPermissionRulesOnly'):
            if key in document and type(document[key]) is not bool:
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
        deny = permissions.get('deny', [])
        if not isinstance(deny, list) or any(not isinstance(rule, str) for rule in deny):
            return False, '无法解析托管策略，外部会话不启动'
        if ('disableBypassPermissionsMode' in permissions and
                permissions['disableBypassPermissionsMode'] != 'disable'):
            return False, '无法解析托管策略，外部会话不启动'
        directories = permissions.get('additionalDirectories', [])
        if not isinstance(directories, list) or any(not isinstance(d, str) or not d for d in directories):
            return False, '无法确认托管目录，外部会话不启动'
        if directories:
            root = os.path.normpath(str(isolated_dir))
            if not os.path.isabs(root):
                return False, '无法确认托管目录，外部会话不启动'
            for directory in directories:
                if (not os.path.isabs(directory) or
                        os.path.commonpath((root, os.path.normpath(directory))) != root):
                    return False, '托管策略含额外目录，外部会话不启动'
        # Unknown settings may introduce execution or affect the CLI's environment.
        if (set(document) - {'$schema', 'hooks', 'permissions', 'disableAllHooks', 'model',
                             'language', 'alwaysThinkingEnabled', 'allowManagedPermissionRulesOnly'} or
                set(permissions) - {'additionalDirectories', 'deny', 'disableBypassPermissionsMode'}):
            return False, '无法确认托管策略的影响，外部会话不启动'
    if settings.uncertain:
        return False, '无法确认当前托管策略，外部会话不启动'
    return True, ''


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate managed setting')
        result[key] = value
    return result


class _UniqueKeysDict(dict):
    def __setitem__(self, key, value):
        if key in self:
            raise ValueError('duplicate managed setting')
        super().__setitem__(key, value)


def managed_settings_locations():
    """Return the policy locations for this account, never credential files."""
    if sys.platform == 'darwin':
        base = Path('/Library/Application Support/ClaudeCode')
        user = pwd.getpwuid(os.getuid()).pw_name
        plists = (Path('/Library/Managed Preferences/com.anthropic.claudecode.plist'),
                  Path('/Library/Managed Preferences') / user / 'com.anthropic.claudecode.plist')
    elif sys.platform.startswith('linux'):
        base, plists = Path('/etc/claude-code'), ()
    else:
        return None
    return base, account_home() / '.claude/remote-settings.json', plists


def read_managed_settings():
    """Read the currently available local and cached policy on each launch.

    Policy delivered or refreshed after this check is outside its scope.
    """
    locations = managed_settings_locations()
    if locations is None:
        return ManagedSettings(uncertain=True)
    return read_managed_files(*locations)


def _no_symlink_components(path):
    """Check every existing component, including ancestors of a missing file."""
    path = Path(path).absolute()
    for component in reversed((path, *path.parents)):
        try:
            info = component.lstat()
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(info.st_mode):
            raise ValueError('managed settings path contains a symlink')
    return True


def external_directory_identity(path):
    """Check an empty private directory and return its filesystem identity."""
    path = Path(path)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or path.resolve(strict=True) != path):
        raise ValueError('external directory is not a private real directory')
    with os.scandir(path) as entries:
        if next(entries, None) is not None:
            raise ValueError('external directory is not empty')
    return info.st_dev, info.st_ino


def verified_external_directory(path, created_identity):
    """Recheck the service-created directory immediately before launch."""
    identity = external_directory_identity(path)
    if not isinstance(created_identity, tuple) or identity != created_identity:
        raise ValueError('external directory identity changed')
    return str(path)


def read_managed_files(base, remote_cache, plists=(), *, uncertain=False):
    """Read the file-based sources; errors remain distinguishable from absence."""
    documents = []

    def read(path, plist=False):
        try:
            if not _no_symlink_components(path):
                return
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
            descriptor = os.open(path, flags)
            with os.fdopen(descriptor, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError('managed settings is not a regular file')
                content = stream.read(1024 * 1024 + 1)
        except FileNotFoundError:
            _no_symlink_components(path)
            return
        if len(content) > 1024 * 1024:
            raise ValueError('managed settings too large')
        value = (plistlib.loads(content, dict_type=_UniqueKeysDict) if plist else
                 json.loads(content.decode('utf-8'), object_pairs_hook=_no_duplicates))
        if not isinstance(value, dict):
            raise ValueError('managed settings must be an object')
        documents.append(value)

    try:
        read(base / 'managed-settings.json')
        dropins = base / 'managed-settings.d'
        try:
            entries = sorted(dropins.iterdir()) if _no_symlink_components(dropins) else []
        except FileNotFoundError:
            _no_symlink_components(dropins)
            entries = []
        for path in entries:
            if not path.name.startswith('.') and path.name.endswith('.json'):
                read(path)
        for path in plists:
            read(path, plist=True)
        read(remote_cache)
    except (OSError, ValueError, UnicodeError, plistlib.InvalidFileException, ExpatError):
        return ManagedSettings(tuple(documents), uncertain=True)
    return ManagedSettings(tuple(documents), uncertain=uncertain)


def external_policy_decision(isolated_dir):
    try:
        return check_managed_settings(read_managed_settings(), isolated_dir)
    except Exception:  # An unavailable or malformed policy source must fail closed.
        return False, '无法确认当前托管策略，外部会话不启动'
