"""Trace successful filesystem calls in the test service's private fixture."""
import builtins
from contextlib import ExitStack
import fcntl
from functools import wraps
import io
import json
import os
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch


class FileOperations:
    def __init__(self, root, data_dir, journal):
        self.root = root
        self.temp = Path('/tmp').resolve()
        self.data_dir = Path(data_dir).resolve()
        self.journal = journal
        self.lock = threading.Lock()
        self.patches = ExitStack()
        self.journal_open = builtins.open

    def start(self):
        for module, name in ((builtins, 'open'), (io, 'open'), (os, 'open')):
            self._patch(module, name, self._open(module is os))
        for name, operation in (('mkdir', 'mkdir'), ('rmdir', 'rmdir'),
                                ('listdir', 'read'), ('scandir', 'read'),
                                ('remove', 'delete'), ('unlink', 'delete'),
                                ('chmod', 'chmod'), ('link', 'create'), ('symlink', 'create'),
                                ('rename', 'move'), ('replace', 'replace')):
            self._patch(os, name, self._effect(name, operation))

    def close(self):
        self.patches.close()

    def _patch(self, module, name, instrument):
        original = getattr(module, name)

        @wraps(original)
        def observed(*args, **kwargs):
            return instrument(original, *args, **kwargs)

        self.patches.enter_context(patch.object(module, name, observed))

    def _path(self, value, dir_fd=None):
        if not isinstance(value, (str, bytes, os.PathLike)):
            return None  # An already-open descriptor has no path argument.
        path = Path(os.fsdecode(value))
        if dir_fd is not None and not path.is_absolute():
            try:
                if hasattr(fcntl, 'F_GETPATH'):
                    directory = fcntl.fcntl(dir_fd, fcntl.F_GETPATH, bytes(1024)).split(b'\0', 1)[0]
                    path = Path(os.fsdecode(directory)) / path
                else:
                    path = Path(os.readlink(f'/proc/self/fd/{dir_fd}')) / path
            except OSError:
                return None
        path = Path(os.path.abspath(path))
        if path.is_relative_to('/tmp'):
            path = self.temp / path.relative_to('/tmp')
        if not path.is_relative_to(self.root) or path.is_relative_to(self.data_dir):
            return None
        return path

    def _open(self, descriptor):
        def call(original, file=None, mode=None, *args, **kwargs):
            # os.open has keyword names path and flags, unlike builtins.open.
            if descriptor:
                file = kwargs.pop('path', file)
                mode = kwargs.pop('flags', mode)
            path = self._path(file, kwargs.get('dir_fd'))
            if mode is None:
                mode = 'r'
            if path is not None and kwargs.get('opener') is None:
                if descriptor:
                    writing = mode & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
                    creates = mode & os.O_CREAT and (mode & os.O_EXCL or not os.path.lexists(path))
                else:
                    writing = any(flag in mode for flag in 'wax+')
                    creates = 'x' in mode or any(flag in mode for flag in 'wa') and not os.path.lexists(path)
                operation = 'create' if creates else 'write' if writing else 'read'
            result = original(file, mode, *args, **kwargs)
            if path is not None and kwargs.get('opener') is None:
                self._record(operation, path)
            return result
        return call

    def _effect(self, name, operation):
        def call(original, *args, **kwargs):
            other = None
            if name in ('rename', 'replace', 'link', 'symlink'):
                destination = args[1] if len(args) > 1 else kwargs.get('dst')
                path = self._path(destination, kwargs.get('dst_dir_fd', kwargs.get('dir_fd')))
                if name in ('rename', 'replace'):
                    other = self._path(args[0] if args else kwargs.get('src'), kwargs.get('src_dir_fd'))
            else:
                path = self._path(args[0] if args else kwargs.get('path'), kwargs.get('dir_fd'))
            result = original(*args, **kwargs)
            self._record(operation, path, other)
            return result
        return call

    def _record(self, operation, destination, source=None):
        if destination is None and source is None:
            return
        row = {'op': operation}
        for key, path in (('destination', destination), ('source', source)):
            if path is not None:
                row[key] = str(path.relative_to(self.root))
        with self.lock, self.journal_open(self.journal, 'ab', buffering=0) as stream:
            stream.write((json.dumps(row) + '\n').encode('ascii'))

    def observe(self, root):
        with self.lock:
            try:
                with self.journal_open(self.journal, 'rb') as stream:
                    entries = [json.loads(line) for line in stream]
            except FileNotFoundError:
                return []
        records = []
        for entry in entries:
            paths = {key: self.root / entry[key] for key in ('destination', 'source') if key in entry}
            within = {key: str(path.relative_to(root)) for key, path in paths.items() if path.is_relative_to(root)}
            if within:
                path = within.get('destination', within.get('source'))
                row = {'op': entry['op'], 'path': path}
                if len(within) == 2:
                    row['source'] = within['source']
                if any(part.startswith(('.anpai-view-', '.anpai-probe-', '.anpai-dist-')) for part in Path(path).parts):
                    row['temporary'] = True
                records.append(row)
        return records

    def probe(self, root):
        with tempfile.TemporaryDirectory(prefix='.anpai-probe-', dir=root) as directory:
            folder = Path(directory)
            original, target, moved = (folder / name for name in ('original', 'target', 'moved'))
            original.write_bytes(b'new')
            target.write_bytes(b'old')
            os.replace(original, target)
            target.rename(moved)
            if moved.read_bytes() != b'new':
                raise ValueError('filesystem probe read back different bytes')
            moved.unlink()
        operations = {row['op'] for row in self.observe(root)
                      if Path(row['path']).parts[:1] == (folder.name,)}
        return {'hit': {'mkdir', 'create', 'replace', 'move', 'read', 'delete', 'rmdir'} <= operations}
