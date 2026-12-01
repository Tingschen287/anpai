"""Pin a destination under its registered root and replace it atomically.

Directories are opened relative to pinned descriptors with O_NOFOLLOW, so a
renamed or linked parent cannot move the write outside the root between the
check and the write. Every refusal raises Rejected before anything is created;
the temporary sibling keeps the replaced file's mode and leaves nothing behind."""
from contextlib import ExitStack, suppress
import errno
import os
import secrets
import stat

from . import TEMP_PREFIX, Corrupt, Rejected

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
MAX_FILE = 8 * 1024 * 1024
_REASONS = {errno.ELOOP: 'link_escape', errno.ENOTDIR: 'not_a_file'}


def _call(function, *args, **kwargs):
    """Run one filesystem call, turning the errors that name a refusal into that refusal."""
    try:
        return function(*args, **kwargs)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise Rejected('read_only') from None
        if error.errno in _REASONS:
            raise Rejected(_REASONS[error.errno]) from None
        raise


def _directory(name, dir_fd=None):
    """A pinned descriptor, or None when the directory is absent."""
    try:
        return _call(os.open, name, _DIRECTORY, dir_fd=dir_fd)
    except FileNotFoundError:
        return None


def _writable(name, dir_fd, mode=os.W_OK | os.X_OK):
    if not os.access(name, mode, dir_fd=dir_fd, follow_symlinks=False):
        raise Rejected('read_only')


class Target:
    """One destination file, validated up front; `write` replaces it or leaves it."""

    def __init__(self, root, relative):
        parts = relative.split('/')
        if relative.startswith('/') or any(part in ('', '.', '..') for part in parts):
            raise ValueError('adapter path must stay inside the CLI root')
        self.name, self.relative, self.existing, self.mode = parts[-1], relative, None, 0o644
        self._handles = ExitStack()
        try:
            directory = _directory(root)
            if directory is None:
                raise Rejected('unregistered')
            for part in parts[:-1]:
                self._handles.callback(os.close, directory)
                directory = self._descend(part, directory)
            self._handles.callback(os.close, directory)
            self.parent = directory
            self._inspect()
        except BaseException:
            self.close()
            raise

    def _descend(self, part, directory):
        """Open the next component, creating it only inside a writable parent."""
        below = _directory(part, directory)
        if below is None:
            _writable('.', directory)
            _call(os.mkdir, part, 0o755, dir_fd=directory)
            below = _call(os.open, part, _DIRECTORY, dir_fd=directory)
        return below

    def _inspect(self):
        try:
            info = _call(os.stat, self.name, dir_fd=self.parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode):
            raise Rejected('link_escape')
        if not stat.S_ISREG(info.st_mode):
            raise Rejected('not_a_file')
        self.mode = stat.S_IMODE(info.st_mode)
        fd = _call(os.open, self.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.parent)
        with os.fdopen(fd, 'rb') as source:
            self.existing = source.read(MAX_FILE + 1)
        if len(self.existing) > MAX_FILE:
            raise Corrupt('target larger than 8 MiB')

    def write(self, data):
        """Replace the file with `data`; False when it already holds exactly that."""
        if data == self.existing:
            return False
        _writable('.', self.parent)
        if self.existing is not None:
            _writable(self.name, self.parent, os.W_OK)
        temporary = TEMP_PREFIX + secrets.token_hex(8)
        fd = _call(os.open, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                   dir_fd=self.parent)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
                os.fchmod(out.fileno(), self.mode)
            _call(os.replace, temporary, self.name, src_dir_fd=self.parent, dst_dir_fd=self.parent)
        except BaseException:
            with suppress(OSError):
                os.unlink(temporary, dir_fd=self.parent)
            raise
        os.fsync(self.parent)
        self.existing = data
        return True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._handles.close()
