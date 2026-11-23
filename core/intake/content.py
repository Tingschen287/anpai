"""Filtered immutable content; no credentials or original-text hashes are retained."""
import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

from core.backend.redact import redact
from core.store import StoreError


class ContentFiles:
    def __init__(self, directory, *, secrets=(), issued_secrets=tuple):
        self.root = Path(directory).resolve()
        self._issued_secrets = issued_secrets
        self.secrets = secrets

    @property
    def secrets(self):
        return self._configured_secrets + self._issued_secrets()

    @secrets.setter
    def secrets(self, values):
        self._configured_secrets = tuple(sorted((s for s in values if s), key=len, reverse=True))

    def filter(self, text):
        if not isinstance(text, str) or len(text) > 1048576:
            raise StoreError('INVALID_REQUEST')
        return redact(text, secrets=self.secrets)

    def _directory(self, digest, *, sync_parents=False):
        # Reject symlinks in every content path component, including existing dirs.
        path = self.root
        for name in ('content', digest[:2]):
            path = path / name
            created = False
            try:
                path.mkdir(mode=0o700)
                created = True
            except FileExistsError:
                pass
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise StoreError('CONFLICT')
            if created or sync_parents:
                self._sync(path.parent)
        return path

    @staticmethod
    def _sync(path):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def save(self, text):
        data = self.filter(text).encode('utf-8')
        digest = hashlib.sha256(data).hexdigest()
        directory = self._directory(digest, sync_parents=True)
        ref = {'path': f'content/{digest[:2]}/{digest}.txt', 'sha256': digest}
        path = self.root / ref['path']
        if path.exists() or path.is_symlink():
            self.read(ref)
            self._sync(directory)
            return ref
        fd, tmp = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
            self._sync(directory)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return ref

    def read(self, ref):
        if (not isinstance(ref, dict) or set(ref) != {'path', 'sha256'}
                or not isinstance(ref['sha256'], str)
                or not re.fullmatch('[a-f0-9]{64}', ref['sha256'])):
            raise StoreError('INVALID_REQUEST')
        digest = ref['sha256']
        if ref['path'] != f'content/{digest[:2]}/{digest}.txt':
            raise StoreError('INVALID_REQUEST')
        try:
            directory = self._directory(digest)
            fd = os.open(directory / f'{digest}.txt', os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise StoreError('CONFLICT')
                data = stream.read(4194305)
            if hashlib.sha256(data).hexdigest() != digest:
                raise StoreError('CONFLICT')
            return data.decode('utf-8')
        except (OSError, UnicodeError):
            raise StoreError('CONFLICT') from None
