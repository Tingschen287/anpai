"""Read a CLI memory cache for migration preview. Reads only; symlinks are never followed."""
import os
import stat
from pathlib import Path

MAX_FILE_BYTES = 65536  # one memory item is a short note; larger files are not migrated
MAX_FILES = 5000


class Entry:
    """One Markdown file: path is relative to the scanned root; text is None when unreadable."""
    __slots__ = ('path', 'text')

    def __init__(self, path, text):
        self.path, self.text = path, text


def check_root(path, *, forbidden=()):
    """Accept an existing directory that contains none of the forbidden trees (service data, home)."""
    if not isinstance(path, str) or not path:
        raise ValueError('source must be a path')
    given = Path(path)
    if not given.is_absolute() or not given.is_dir():
        raise ValueError('source must be an existing directory')
    root = given.resolve()
    if len(root.parts) < 3 or any(Path(item).resolve().is_relative_to(root) for item in forbidden):
        raise ValueError('source is too broad')
    return root


def scan(root):
    """Markdown files under root in path order. Hidden names and other file types are not memory."""
    entries = []
    for directory, subdirs, files in os.walk(root, followlinks=False):
        subdirs[:] = sorted(name for name in subdirs if not name.startswith('.'))
        for name in sorted(files):
            path = Path(directory) / name
            if name.startswith('.') or path.suffix != '.md':
                continue
            if len(entries) >= MAX_FILES:
                raise ValueError('too many files')
            entries.append(Entry(path.relative_to(root).as_posix(), _read(path)))
    return entries


def _read(path):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            return None
        return path.read_bytes().decode('utf-8')
    except (OSError, UnicodeError):
        return None
