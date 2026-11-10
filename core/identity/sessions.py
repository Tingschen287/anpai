"""Persistent ANPAI_SESSION issuance records; ledger state still controls session rights."""
import hashlib
import json
import os
import secrets
import stat
import threading
from pathlib import Path


def _key(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class SessionIdentities:
    def __init__(self, path=None):
        self._lock = threading.Lock()
        self._tokens, self._identities = {}, {}
        self.path = Path(path) if path is not None else None
        if self.path is not None:
            self._load()

    def _load(self):
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
        try:
            fd = os.open(self.path, flags)
        except FileNotFoundError:
            return
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.geteuid() or info.st_nlink != 1):
                raise ValueError('unsafe session identity file')
            raw = os.read(fd, 4 * 1024 * 1024 + 1)
        finally:
            os.close(fd)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError('session identity file is too large')
        data = json.loads(raw.decode('utf-8'))
        records = data.get('sessions') if isinstance(data, dict) and data.get('version') == 1 else None
        if not isinstance(records, dict):
            raise ValueError('invalid session identity file')
        for session_id, record in records.items():
            identity = record.get('identity') if isinstance(record, dict) else None
            if (not isinstance(record, dict) or set(record) != {'token', 'identity'}
                    or not isinstance(identity, dict)):
                raise ValueError('invalid session identity record')
            if (set(identity) != {'principal', 'role', 'session_id', 'bot_id'}
                    or identity['session_id'] != session_id or identity['principal'] != 'session:' + session_id
                    or identity['role'] not in ('owner', 'external')
                    or not all(isinstance(value, str) and value for value in identity.values())):
                raise ValueError('invalid session identity record')
            token = record['token']
            if not isinstance(token, str) or not token or _key(token) in self._identities:
                raise ValueError('invalid session identity token')
            self._tokens[session_id] = token
            self._identities[_key(token)] = dict(identity)

    def _save(self):
        if self.path is None:
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        records = {sid: {'token': token, 'identity': self._identities[_key(token)]}
                   for sid, token in self._tokens.items()}
        data = json.dumps({'version': 1, 'sessions': records}, ensure_ascii=False,
                          sort_keys=True, separators=(',', ':')).encode('utf-8')
        tmp = self.path.with_name('.' + self.path.name + '.' + secrets.token_hex(8) + '.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def issue(self, session_id, bot_id, role):
        """One stable value per session; a bot principal never carries a human identity."""
        if role not in ('owner', 'external'):
            raise ValueError('role must be owner or external')
        with self._lock:
            token = self._tokens.get(session_id)
            if token is None:
                token = secrets.token_urlsafe(32)
                identity = {'principal': 'session:' + session_id, 'role': role,
                            'session_id': session_id, 'bot_id': bot_id}
                self._tokens[session_id] = token
                self._identities[_key(token)] = identity
                try:
                    self._save()
                except Exception:
                    self._tokens.pop(session_id, None)
                    self._identities.pop(_key(token), None)
                    raise
            return token

    def token(self, session_id):
        with self._lock:
            return self._tokens.get(session_id)

    def authenticate(self, token):
        if not isinstance(token, str) or not token:
            return None
        with self._lock:
            identity = self._identities.get(_key(token))
        return dict(identity) if identity else None
