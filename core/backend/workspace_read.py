"""Server-side file access for an owner supervisor's registered workspace."""
import heapq
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from io import StringIO
from itertools import islice
from pathlib import Path

from core.api import APIError
from core.store import StoreError
from core.store.sqlite import SUPERVISOR_TYPES

from .briefs import workspace
from .redact import redact

MAX_BYTES = 65_536
MAX_LINES = 400
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 200
_DENIED = re.compile(
    r'\.env(?:\..*)?|.*\.(?:pem|key|p12|pfx|sqlite.*|db(?:-(?:wal|shm|journal))?|token)|'
    r'(?:id_rsa|id_ed25519|credentials).*|token|\.git', re.IGNORECASE | re.DOTALL,
)
_LINE_ENDING = re.compile(r'(\r\n|\r|\n)')
_WORKSPACE_DENIED = '此会话无权访问已登记的工作区。'
_PATH_DENIED = '工作区路径不可访问。'
_PROTECTED = '受保护的敏感或内部文件不允许读取。'
_NOT_TEXT = '仅支持 UTF-8 文本文件。'


def _root_path(backend, session):
    if session is None or session['origin'] != 'human' or session['state'] in ('ended', 'unknown'):
        raise APIError(403, 'FORBIDDEN', _WORKSPACE_DENIED)
    try:
        with backend.store._lock:
            current = backend.store.get_bot(session['bot_id'])
            locked = backend.store._session_bot_definition(session, current)
            definition = current['definition']
        if not isinstance(locked, dict) or not isinstance(definition, dict):
            raise ValueError
        configured = locked.get('workspace')
        if (locked.get('type') not in SUPERVISOR_TYPES or definition.get('type') != locked['type']
                or locked.get('trust') != 'owner' or definition.get('trust') != 'owner'
                or not isinstance(configured, str) or not configured.strip()
                or configured != definition.get('workspace') or '\x00' in configured or '\\' in configured):
            raise ValueError
        root = Path(configured)
        if not root.is_absolute():
            root = workspace(backend, session['cli']) / root
        if root == Path(root.anchor) or '..' in root.parts or any(_DENIED.fullmatch(p) for p in root.parts):
            raise ValueError
        # POSIX platforms may preserve a leading double slash. Use one spelling.
        return Path('/', *root.parts[1:])
    except (StoreError, OSError, ValueError, RuntimeError):
        raise APIError(403, 'FORBIDDEN', _WORKSPACE_DENIED) from None


@contextmanager
def authorized_root(backend, session):
    root = _root_path(backend, session)
    with ExitStack() as handles:
        try:
            if not {os.open, os.stat} <= os.supports_dir_fd or os.scandir not in os.supports_fd:
                raise ValueError
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_DIRECTORY
            # Pin the configured root from the filesystem root, without following its ancestors' links.
            fd = os.open(root.anchor, flags)
            handles.callback(os.close, fd)
            for part in root.parts[1:]:
                fd = os.open(part, flags, dir_fd=fd)
                handles.callback(os.close, fd)
            _verify_path(root, root, fd, fd)
        except (AttributeError, OSError, ValueError, RuntimeError):
            raise APIError(403, 'FORBIDDEN', _WORKSPACE_DENIED) from None
        yield root, fd, flags


def available(backend, session):
    """Limit discovery and the native allowlist. The request also checks independently."""
    try:
        with authorized_root(backend, session):
            return True
    except APIError:
        return False


def _relative_parts(value):
    if value.startswith('/') or '\x00' in value or '\\' in value or '..' in value.split('/'):
        raise APIError(400, 'INVALID_REQUEST', 'path 必须是工作区内的相对路径。')
    parts = Path(value).parts
    if any(_DENIED.fullmatch(part) for part in parts):
        raise APIError(403, 'FORBIDDEN', _PROTECTED)
    return parts


def _verify_path(root, target, root_fd, target_fd):
    """Check that names still resolve to the opened objects and remain inside the jail."""
    resolved = target.resolve(strict=True)
    if resolved != target or not resolved.is_relative_to(root):
        raise ValueError
    if (not os.path.samestat(root.lstat(), os.fstat(root_fd))
            or not os.path.samestat(resolved.lstat(), os.fstat(target_fd))):
        raise ValueError


def invoke(backend, session, operation, body, jail):
    from .registry import validate

    directory = operation == 'workspace_list_dir'
    validate('WorkspaceListInput' if directory else 'WorkspaceReadInput', body)
    parts = _relative_parts(body.get('path', '.'))
    if not directory and not parts:
        raise APIError(400, 'INVALID_REQUEST', 'path 必须指向工作区内的文件。')
    root, root_fd, dir_flags = jail
    target = root.joinpath(*parts)
    with ExitStack() as handles:
        try:
            fd = root_fd
            directory_parts = parts if directory else parts[:-1]
            for part in directory_parts:
                fd = os.open(part, dir_flags, dir_fd=fd)
                handles.callback(os.close, fd)
            if not directory:
                _require_file(os.stat(parts[-1], dir_fd=fd, follow_symlinks=False))
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd)
                handles.callback(os.close, fd)
                _require_file(os.fstat(fd))
            _verify_path(root, target, root_fd, fd)
            result = _list_dir(fd) if directory else _read_file(backend, fd, body)
            _verify_path(root, target, root_fd, fd)
            if not directory:
                _require_file(os.fstat(fd))
        except (OSError, ValueError, RuntimeError):
            raise APIError(403, 'FORBIDDEN', _PATH_DENIED) from None
    # A revocation or workspace change while I/O was in progress also suppresses the result.
    try:
        live = backend.store.get_session(session['id'])
    except StoreError:
        raise APIError(403, 'FORBIDDEN', _WORKSPACE_DENIED) from None
    if _root_path(backend, live) != root:
        raise APIError(403, 'FORBIDDEN', _WORKSPACE_DENIED)
    return 200, {'path': '/'.join(parts) or '.', **result}


def _require_file(info):
    # An alias with another hard link could otherwise mask a protected filename.
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    if info.st_size > MAX_FILE_BYTES:
        raise APIError(400, 'INVALID_REQUEST', '文件超过 2 MiB。')


def _redact_text(text, secrets):
    # Keep the source line numbers when a configured value spans physical lines.
    multiline = (secret for secret in secrets if '\n' in secret or '\r' in secret)
    for secret in sorted(multiline, key=len, reverse=True):
        pieces = _LINE_ENDING.split(secret)
        replacement = ''.join(part if index % 2 or not part else '[REDACTED]'
                              for index, part in enumerate(pieces))
        text = text.replace(secret, replacement)
    return redact(text, secrets=secrets, exact_only=True)


def _read_file(backend, fd, body):
    start = body.get('start_line', 1)
    end = body.get('end_line')
    if end is not None and end < start:
        raise APIError(400, 'INVALID_REQUEST', 'end_line 必须大于或等于 start_line。')
    with os.fdopen(fd, 'rb', closefd=False) as file:
        data = file.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise APIError(400, 'INVALID_REQUEST', '文件超过 2 MiB。')
    if b'\0' in data:
        raise APIError(400, 'INVALID_REQUEST', _NOT_TEXT)
    try:
        text = data.decode('utf-8')
    except UnicodeError:
        raise APIError(400, 'INVALID_REQUEST', _NOT_TEXT) from None

    # Mask before either cap so a line or byte boundary cannot expose part of a known value.
    text = _redact_text(text, backend.redaction_values())
    total = text.count('\n') + text.count('\r') - text.count('\r\n')
    total += bool(text and not text.endswith(('\n', '\r')))
    last_requested = total if end is None else min(end, total)
    last_allowed = min(last_requested, start + MAX_LINES - 1)
    output = bytearray()
    last = start - 1
    truncated = last_allowed < last_requested
    if start <= last_allowed:
        for text_line in islice(StringIO(text, newline=''), start - 1, last_allowed):
            line = text_line.encode('utf-8')
            remaining = MAX_BYTES - len(output)
            if not remaining:
                truncated = True
                break
            output.extend(line[:remaining])
            if len(line) <= remaining:
                last += 1
                continue
            truncated = True
            # Include the partial line only if a complete UTF-8 character fits.
            last += bool(line[:remaining].decode('utf-8', errors='ignore'))
            break
    return {'start_line': start, 'end_line': last, 'total_lines': total,
            'truncated': truncated, 'content': output.decode('utf-8', errors='ignore')}


def _visible_entries(entries):
    for entry in entries:
        name = entry.name
        if _DENIED.fullmatch(name):
            continue
        try:
            name.encode('utf-8')
            info = entry.stat(follow_symlinks=False)
        except (UnicodeError, FileNotFoundError):
            continue
        if stat.S_ISLNK(info.st_mode):
            kind, size = 'symlink', None
        elif stat.S_ISDIR(info.st_mode):
            kind, size = 'dir', None
        elif stat.S_ISREG(info.st_mode):
            kind, size = 'file', info.st_size
        else:
            continue
        yield {'name': name, 'kind': kind, 'size': size}


def _list_dir(fd):
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        raise ValueError
    with os.scandir(fd) as entries:
        visible = heapq.nsmallest(MAX_ENTRIES + 1, _visible_entries(entries), key=lambda entry: entry['name'])
    return {'entries': visible[:MAX_ENTRIES], 'truncated': len(visible) > MAX_ENTRIES}
