"""Durable, independently readable session identities; the ledger controls rights."""
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import threading
from pathlib import Path


LOG = logging.getLogger(__name__)
_DIGEST = re.compile(r'^[0-9a-f]{64}$')
_TEMP_SHARD = re.compile(r'^\.[0-9a-f]{64}\.[0-9a-f]{16}\.tmp$')
_TEMP_MARKER = re.compile(r'^\.migration-complete(?:-v2)?\.[0-9a-f]{16}\.tmp$')


def _key(value):
    try:
        return hashlib.sha256(value.encode('utf-8')).hexdigest()
    except UnicodeError:
        raise ValueError('invalid session identity') from None


def _warn():
    # Never include file contents, token values, session identifiers, or exceptions.
    LOG.warning('A session identity record could not be read; it will be treated as missing')


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir(path):
    """Create each missing directory and persist its entry in its parent."""
    if path.exists():
        return
    _mkdir(path.parent)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _sync_dir(path.parent)


def _open_private(path):
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    fd = os.open(path, flags)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid() or info.st_nlink != 1):
        os.close(fd)
        raise ValueError('unsafe identity file')
    return os.fdopen(fd, 'rb')


def _atomic_write(path, data):
    """Publish one complete private file and persist the rename."""
    tmp = path.with_name('.' + path.name + '.' + secrets.token_hex(8) + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        _sync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _valid(sid, record):
    if not isinstance(sid, str) or not sid or not isinstance(record, dict):
        return False
    if set(record) != {'token', 'identity'} or not isinstance(record['token'], str) or not record['token']:
        return False
    identity = record['identity']
    if not (isinstance(identity, dict)
            and set(identity) == {'principal', 'role', 'session_id', 'bot_id'}
            and all(isinstance(value, str) and value for value in identity.values())
            and identity['session_id'] == sid and identity['principal'] == 'session:' + sid
            and identity['role'] in ('owner', 'external')):
        return False
    try:
        for value in (sid, record['token'], *identity.values()):
            value.encode('utf-8')
    except UnicodeError:
        return False
    return True


def _check_directory(directory):
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('unsafe identity directory')


class SessionIdentities:
    def __init__(self, path=None):
        self._lock = threading.Lock()
        self._tokens, self._identities = {}, {}  # only used by the in-memory variant
        self._migration_records = None
        self.path = Path(path) if path is not None else None
        self._redaction_tokens = set()
        self._redaction_loaded = self.path is None
        self.reclamation_ready = self.path is None
        if self.path is not None:
            self.directory = self.path.with_name(self.path.name + '.d')
            self.records = self.directory / 'records'
            self.sessions = self.directory / 'sessions'
            self.backup = self.path.with_name(self.path.name + '.bak')
            self.marker = self.directory / 'migration-complete-v2'
            with self._lock:
                self.reclamation_ready = self._migrate()

    def _prepare(self):
        _mkdir(self.path.parent)
        _sync_dir(self.path.parent.parent)
        for directory in (self.directory, self.records, self.sessions):
            _mkdir(directory)
            _check_directory(directory)
            _sync_dir(directory.parent)

    def _read(self, path):
        try:
            for directory in (self.directory, path.parent):
                _check_directory(directory)
            with _open_private(path) as source:
                return source.read()
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            _warn()
            return None

    def _pointer(self, sid):
        raw = self._read(self.sessions / _key(sid))
        if raw is None:
            return None
        try:
            digest = raw.decode('ascii')
        except UnicodeError:
            digest = ''
        if not _DIGEST.fullmatch(digest):
            _warn()
            return None
        return digest

    def _record(self, digest):
        raw = self._read(self.records / digest)
        if raw is None:
            return None
        try:
            record = json.loads(raw)
            body = record
            if isinstance(record, dict) and record.get('issued') is True:
                body = {key: value for key, value in record.items() if key != 'issued'}
            identity = body.get('identity') if isinstance(body, dict) else None
            sid = identity.get('session_id') if isinstance(identity, dict) else None
            if not _valid(sid, body) or _key(body['token']) != digest:
                raise ValueError('invalid identity')
            return record
        except (ValueError, TypeError, UnicodeError, RecursionError):
            _warn()
            return None

    def _verified(self, record):
        if self._migration_records is None or record.get('issued') is True:
            return True
        return self._migration_records.get(record['identity']['session_id']) == record

    def _put(self, sid, record, *, migrating=False):
        """Record first, index second: incomplete writes never authenticate."""
        self._prepare()
        digest = _key(record['token'])
        pointer_path = self.sessions / _key(sid)
        current = self._pointer(sid)
        if current is None and os.path.lexists(pointer_path):
            _warn()
            return False
        if not migrating and current is not None and current != digest:
            _warn()
            return False
        record_path = self.records / digest
        existing = self._record(digest)
        if existing is not None and existing != record and (not migrating or existing.get('issued') is True):
            _warn()
            return False
        if existing != record:
            if existing is None and os.path.lexists(record_path):
                _warn()
                return False
            data = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
            _atomic_write(record_path, data)
        else:
            # A previous rename may have succeeded before its directory fsync failed.
            _sync_dir(self.records)
        if current != digest:
            _atomic_write(pointer_path, digest.encode('ascii'))
        else:
            _sync_dir(self.sessions)
        return True

    def _clean_temporary(self):
        """Only remove private files made by our atomic writer in our own directories."""
        for directory, pattern in ((self.directory, _TEMP_MARKER), (self.records, _TEMP_SHARD),
                                   (self.sessions, _TEMP_SHARD)):
            removed = False
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not pattern.fullmatch(entry.name):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600:
                        os.unlink(entry.path)
                        removed = True
            if removed:
                _sync_dir(directory)

    def _migrate(self):
        """Validate one complete legacy snapshot before publishing any of it."""
        has_primary = os.path.lexists(self.path)
        has_backup = os.path.lexists(self.backup)
        source = self.backup if has_backup else self.path
        if has_primary or has_backup:
            # Shards from an interrupted older migration must prove they came from this snapshot.
            self._migration_records = {}
        location = str(source)
        reason = '读写或同步失败，坏记录数未知'
        try:
            if os.path.lexists(self.marker):
                location = str(self.marker)
                reason = '完成标记不可用，坏记录数未知'
                _check_directory(self.directory)
                with _open_private(self.marker) as marker:
                    if marker.read(2) != b'1':
                        raise ValueError('invalid migration marker')
                self._migration_records = None
                self._prepare()
                self._clean_temporary()
                # The prior rename may have completed before its directory sync failed.
                _sync_dir(self.directory)
                return True

            if self._migration_records is not None:
                if has_primary and has_backup:
                    location = f'{self.path} 与 {self.backup}'
                    reason = '旧文件来源冲突或无法核对，坏记录数未知'
                with _open_private(source) as old:
                    raw = old.read()
                if has_primary and has_backup:
                    with _open_private(self.path) as primary:
                        if primary.read() != raw:
                            raise ValueError('conflicting migration sources')
                location = str(source)
                reason = '旧文件无法整份读取，坏记录数未知'
                data = json.loads(raw.decode('utf-8'))
                records = data.get('sessions') if isinstance(data, dict) and data.get('version') == 1 else None
                if not isinstance(records, dict):
                    raise ValueError('invalid legacy file')
                seen, bad = set(), 0
                for sid, record in records.items():
                    if not _valid(sid, record) or _key(record['token']) in seen:
                        bad += 1
                    else:
                        seen.add(_key(record['token']))
                if bad:
                    reason = f'{bad} 条坏记录'
                    raise ValueError('invalid legacy records')
                self._migration_records = records

            reason = '写入或同步失败，0 条坏记录'
            self._prepare()
            self._clean_temporary()
            if self._migration_records is not None:
                if not has_backup:
                    os.replace(self.path, self.backup)
                    location = str(self.backup)
                _sync_dir(self.path.parent)
                for sid, record in self._migration_records.items():
                    if not self._put(sid, record, migrating=True):
                        raise ValueError('could not publish legacy identity')
                # Remove only unverified leftovers, after the winning indices are in place.
                for shard in self.records.iterdir():
                    if _DIGEST.fullmatch(shard.name):
                        record = self._record(shard.name)
                        if record and not self._verified(record):
                            self._discard_record(record['identity']['session_id'], shard.name)
                _sync_dir(self.sessions)
                _sync_dir(self.records)
            _atomic_write(self.marker, b'1')
            self._migration_records = None
            return True
        except (OSError, ValueError, RecursionError):
            if os.path.lexists(self.directory / 'migration-complete'):
                reason += '；已忽略旧完成标记'
            LOG.warning('会话身份待迁移（%s）：%s。见 core/identity/README.md「迁移停在待迁移时怎么办」',
                        reason, location)
            return False

    def issue(self, session_id, bot_id, role):
        """One stable value per session; a bot principal never carries a human identity."""
        if role not in ('owner', 'external'):
            raise ValueError('role must be owner or external')
        if not isinstance(session_id, str) or not session_id or not isinstance(bot_id, str) or not bot_id:
            raise ValueError('invalid session identity')
        try:
            session_id.encode('utf-8')
            bot_id.encode('utf-8')
        except UnicodeError:
            raise ValueError('invalid session identity') from None
        with self._lock:
            if self.path is None:
                token = self._tokens.get(session_id)
                if token is None:
                    token = secrets.token_urlsafe(32)
                    self._tokens[session_id] = token
                    self._identities[_key(token)] = {'principal': 'session:' + session_id, 'role': role,
                                                    'session_id': session_id, 'bot_id': bot_id}
                self._redaction_tokens.add(token)
                return token
            digest = self._pointer(session_id)
            if digest is not None:
                record = self._record(digest)
                if record and record['identity']['session_id'] == session_id and self._verified(record):
                    _sync_dir(self.records)
                    _sync_dir(self.sessions)
                    self._redaction_tokens.add(record['token'])
                    return record['token']
                raise ValueError('unreadable session identity')
            if os.path.lexists(self.sessions / _key(session_id)):
                raise ValueError('unreadable session identity')
            token = secrets.token_urlsafe(32)
            record = {'token': token, 'identity': {'principal': 'session:' + session_id, 'role': role,
                                                    'session_id': session_id, 'bot_id': bot_id}}
            if self._migration_records is not None:
                # Keep identities newly issued during recovery distinguishable on the next restart.
                record['issued'] = True
            if not self._put(session_id, record):
                raise ValueError('unreadable session identity')
            self._redaction_tokens.add(token)
            return token

    def redaction_values(self):
        """Exact issued values, retained in memory to cover late output after revocation."""
        with self._lock:
            if not self._redaction_loaded:
                # Still valid after a service restart, even before the next connector launch.
                try:
                    with os.scandir(self.records) as entries:
                        for entry in entries:
                            if not _DIGEST.fullmatch(entry.name):
                                continue
                            record = self._record(entry.name)
                            if record and self._verified(record) and self._pointer(
                                    record['identity']['session_id']) == entry.name:
                                self._redaction_tokens.add(record['token'])
                except OSError:
                    _warn()
                else:
                    self._redaction_loaded = True
            return tuple(self._redaction_tokens)

    def token(self, session_id):
        if not isinstance(session_id, str) or not session_id:
            return None
        try:
            _key(session_id)
        except ValueError:
            return None
        with self._lock:
            if self.path is None:
                return self._tokens.get(session_id)
            digest = self._pointer(session_id)
            record = self._record(digest) if digest else None
            if digest and not record:
                _warn()
            if record and record['identity']['session_id'] == session_id and self._verified(record):
                return record['token']
            return None

    def authenticate(self, token):
        if not isinstance(token, str) or not token:
            return None
        try:
            digest = _key(token)
        except ValueError:
            return None
        with self._lock:
            if self.path is None:
                identity = self._identities.get(digest)
            else:
                record = self._record(digest)
                identity = record['identity'] if record and self._verified(record) else None
                if identity and self._pointer(identity['session_id']) != digest:
                    _warn()
                    identity = None
            return dict(identity) if identity else None

    def entries(self):
        """Read one record at a time for garbage collection."""
        if self.path is None:
            with self._lock:
                items = [(sid, _key(token)) for sid, token in self._tokens.items()]
            yield from items
            return
        try:
            with os.scandir(self.records) as directory:
                for item in directory:
                    if not _DIGEST.fullmatch(item.name):
                        continue
                    with self._lock:
                        record = self._record(item.name)
                        if record and self._pointer(record['identity']['session_id']) != item.name:
                            _warn()
                    if record:
                        yield record['identity']['session_id'], item.name
        except FileNotFoundError:
            return
        except OSError:
            _warn()

    def discard(self, sid, digest):
        """Remove an expired record, revoking the index before deleting the record."""
        with self._lock:
            if self.path is None:
                token = self._tokens.get(sid)
                if token and _key(token) == digest:
                    self._tokens.pop(sid, None)
                    self._identities.pop(digest, None)
                return
            record = self._record(digest)
            if not record or record['identity']['session_id'] != sid:
                return
            self._discard_record(sid, digest)

    def _discard_record(self, sid, digest):
        if self._pointer(sid) == digest:
            (self.sessions / _key(sid)).unlink(missing_ok=True)
            _sync_dir(self.sessions)
        (self.records / digest).unlink(missing_ok=True)
        _sync_dir(self.records)
