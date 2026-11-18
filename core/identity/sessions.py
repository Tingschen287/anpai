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
_TEMP_MARKER = re.compile(r'^\.migration-complete\.[0-9a-f]{16}\.tmp$')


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
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0))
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


class _Incomplete(Exception):
    pass


class _JSONStream:
    """Decode one legacy JSON value at a time, without loading the complete file."""
    def __init__(self, source):
        self.source, self.buffer, self.pos, self.eof = source, '', 0, False
        self.decoder = json.JSONDecoder()

    def more(self):
        self.buffer = self.buffer[self.pos:]
        self.pos = 0
        chunk = self.source.read(256 * 1024)
        self.buffer += chunk
        self.eof = not chunk

    def peek(self):
        while True:
            while self.pos < len(self.buffer) and self.buffer[self.pos].isspace():
                self.pos += 1
            if self.pos < len(self.buffer):
                return self.buffer[self.pos]
            if self.eof:
                return ''
            self.more()

    def expect(self, character):
        if self.peek() != character:
            raise _Incomplete()
        self.pos += 1

    def value(self):
        self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.pos)
                self.pos = end
                return value
            except json.JSONDecodeError:
                if self.eof:
                    raise _Incomplete() from None
                self.more()

    def record(self):
        """Find the next record boundary even when its JSON contents are invalid."""
        self.peek()
        chunks, start, depth, quoted, escaped = [], self.pos, 0, False, False
        while True:
            if self.pos == len(self.buffer):
                chunks.append(self.buffer[start:self.pos])
                if self.eof:
                    text = ''.join(chunks)
                    try:
                        return json.loads(text), text
                    except (ValueError, RecursionError):
                        return None, text
                self.more()
                start = 0
                continue
            char = self.buffer[self.pos]
            if not quoted and depth == 0 and char in ',}':
                chunks.append(self.buffer[start:self.pos])
                text = ''.join(chunks)
                try:
                    return json.loads(text), text
                except (ValueError, RecursionError):
                    return None, text
            if quoted:
                if escaped:
                    escaped = False
                elif char == '\\':
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char in '{[':
                depth += 1
            elif char in '}]':
                depth -= 1
            self.pos += 1


def _later_records(text):
    """Recover valid-looking members swallowed by a broken record, without declaring it complete."""
    decoder = json.JSONDecoder()
    quoted = escaped = False
    depth = 0
    pos = 0
    while pos < len(text):
        char = text[pos]
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '{[':
            depth += 1
        elif char in '}]':
            depth -= 1
        elif char == ',' and depth == 1:
            try:
                start = pos + 1
                while start < len(text) and text[start].isspace():
                    start += 1
                sid, end = decoder.raw_decode(text, start)
                while end < len(text) and text[end].isspace():
                    end += 1
                if end >= len(text) or text[end] != ':':
                    raise ValueError()
                start = end + 1
                while start < len(text) and text[start].isspace():
                    start += 1
                record, end = decoder.raw_decode(text, start)
                boundary = end
                while boundary < len(text) and text[boundary].isspace():
                    boundary += 1
                if boundary < len(text) and text[boundary] in ',}' and _valid(sid, record):
                    yield sid, record
                    pos = end - 1
            except (ValueError, RecursionError):
                pass
        pos += 1


def _legacy(path, consume):
    """Return (version, sessions seen, complete); consume each complete record."""
    version, seen, complete, uncertain = None, False, False, False
    with _open_private(path) as raw:
        import io
        source = io.TextIOWrapper(raw, encoding='utf-8', errors='surrogateescape')
        reader = _JSONStream(source)
        try:
            reader.expect('{')
            while reader.peek() and reader.peek() != '}':
                name = reader.value()
                reader.expect(':')
                if name == 'sessions':
                    seen = True
                    reader.expect('{')
                    while reader.peek() and reader.peek() != '}':
                        sid = reader.value()
                        reader.expect(':')
                        record, text = reader.record()
                        consume(sid, record)
                        if not _valid(sid, record):
                            uncertain = True
                            for later_sid, later_record in _later_records(text):
                                consume(later_sid, later_record)
                        if reader.peek() != '}':
                            reader.expect(',')
                    reader.expect('}')
                else:
                    value = reader.value()
                    if name == 'version':
                        version = value
                if reader.peek() != '}':
                    reader.expect(',')
            reader.expect('}')
            complete = not reader.peek() and not uncertain
        except (_Incomplete, UnicodeError, RecursionError):
            pass  # Earlier complete entries remain recoverable.
    return version, seen, complete


class SessionIdentities:
    def __init__(self, path=None):
        self._lock = threading.Lock()
        self._tokens, self._identities = {}, {}  # only used by the in-memory variant
        self.path = Path(path) if path is not None else None
        self.reclamation_ready = self.path is None
        if self.path is not None:
            self.directory = self.path.with_name(self.path.name + '.d')
            self.records = self.directory / 'records'
            self.sessions = self.directory / 'sessions'
            self.backup = self.path.with_name(self.path.name + '.bak')
            self.marker = self.directory / 'migration-complete'
            with self._lock:
                self.reclamation_ready = self._migrate()

    def _prepare(self):
        _mkdir(self.path.parent)
        _sync_dir(self.path.parent.parent)
        for directory in (self.directory, self.records, self.sessions):
            _mkdir(directory)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError('unsafe identity directory')
            _sync_dir(directory.parent)

    def _read(self, path):
        try:
            for directory in (self.directory, path.parent):
                info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise ValueError('unsafe identity directory')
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
            identity = record.get('identity') if isinstance(record, dict) else None
            sid = identity.get('session_id') if isinstance(identity, dict) else None
            if not _valid(sid, record) or _key(record['token']) != digest:
                raise ValueError('invalid identity')
            return record
        except (ValueError, TypeError, UnicodeError, RecursionError):
            _warn()
            return None

    def _put(self, sid, record):
        """Record first, index second: incomplete writes never authenticate."""
        self._prepare()
        digest = _key(record['token'])
        pointer_path = self.sessions / _key(sid)
        current = self._pointer(sid)
        if current is None and os.path.lexists(pointer_path):
            _warn()
            return False
        if current is not None and current != digest:
            _warn()
            return False
        record_path = self.records / digest
        existing = self._record(digest)
        if existing is not None and existing != record:
            _warn()
            return False
        if existing is None:
            if os.path.lexists(record_path):
                _warn()
                return False
            data = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
            _atomic_write(record_path, data)
        else:
            # A previous rename may have succeeded before its directory fsync failed.
            _sync_dir(self.records)
        if current is None:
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
        """Keep the old file as a backup; replay individual records until a durable marker."""
        try:
            if os.path.lexists(self.directory):
                self._prepare()
                self._clean_temporary()
            if self.marker.exists():
                if self._read(self.marker) != b'1':
                    raise ValueError('invalid migration marker')
                # The prior rename may have completed before its directory sync failed.
                _sync_dir(self.directory)
                return True
            if os.path.lexists(self.path) and not os.path.lexists(self.backup):
                # Validate before renaming; the backup remains private and is never overwritten.
                with _open_private(self.path):
                    pass
                _sync_dir(self.path.parent.parent)
                os.replace(self.path, self.backup)
                _sync_dir(self.path.parent)
            sources = [p for p in (self.backup, self.path) if os.path.lexists(p)]
            if not sources:
                self._prepare()
                _atomic_write(self.marker, b'1')
                return True
            self._prepare()
            pending, last, counts, metadata = False, {}, [], []
            for source in sources:
                local_last, count = {}, [0]
                def remember(sid, record):
                    if isinstance(sid, str):
                        local_last[sid] = count[0]
                    count[0] += 1
                version, seen, complete = _legacy(source, remember)
                if ((version is not None and (type(version) is not int or version != 1))
                        or not seen or (complete and version is None)):
                    _warn()
                    pending = True
                    metadata.append(None)
                    counts.append(count[0])
                    continue
                if not complete:
                    _warn()
                    pending = True
                metadata.append((version, seen, complete))
                counts.append(count[0])
                last.update({sid: (len(metadata) - 1, index) for sid, index in local_last.items()})
            for source_index, source in enumerate(sources):
                if metadata[source_index] is None:
                    continue
                position = [0]
                def recover(sid, record):
                    nonlocal pending
                    index = position[0]
                    position[0] += 1
                    if not isinstance(sid, str):
                        return
                    if last.get(sid) != (source_index, index):
                        # An interrupted older migration may have published an earlier duplicate.
                        # Revoke its index before publishing the winner, even if the winner is bad.
                        if _valid(sid, record):
                            digest = _key(record['token'])
                            if self._pointer(sid) == digest:
                                (self.sessions / _key(sid)).unlink(missing_ok=True)
                                _sync_dir(self.sessions)
                                (self.records / digest).unlink(missing_ok=True)
                                _sync_dir(self.records)
                        return
                    if not _valid(sid, record) or not self._put(sid, record):
                        _warn()
                        pending = True
                if _legacy(source, recover) != metadata[source_index] or position[0] != counts[source_index]:
                    raise ValueError('identity migration source changed')
            if pending:
                return False
            _atomic_write(self.marker, b'1')
            return True
        except (OSError, ValueError, UnicodeError):
            # Leave the backup and any completed records for a retry on the next start.
            _warn()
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
                return token
            digest = self._pointer(session_id)
            if digest is not None:
                record = self._record(digest)
                if record and record['identity']['session_id'] == session_id:
                    _sync_dir(self.records)
                    _sync_dir(self.sessions)
                    return record['token']
                raise ValueError('unreadable session identity')
            if os.path.lexists(self.sessions / _key(session_id)):
                raise ValueError('unreadable session identity')
            token = secrets.token_urlsafe(32)
            record = {'token': token, 'identity': {'principal': 'session:' + session_id, 'role': role,
                                                    'session_id': session_id, 'bot_id': bot_id}}
            if not self._put(session_id, record):
                raise ValueError('unreadable session identity')
            return token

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
            return record['token'] if record and record['identity']['session_id'] == session_id else None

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
                identity = record['identity'] if record else None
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
            if self._pointer(sid) == digest:
                (self.sessions / _key(sid)).unlink(missing_ok=True)
                _sync_dir(self.sessions)
            (self.records / digest).unlink(missing_ok=True)
            _sync_dir(self.records)
