"""Translate a bound human message into a single, fenced native image input."""
import base64
import hashlib
import os
import re
import stat
import uuid

from core.api import APIError
from core.backend.images import ImageFiles, require_capability, support_table
from core.store import StoreError
from .claude import ConnectorError

# 8 MiB of normalized originals grow to ~10.67 MiB, plus text and frame overhead.
MAX_FRAME = 12 * 1024 * 1024
_TURN = re.compile(r'[0-9a-f]{32}')
_COPY = re.compile(r'[0-9a-f]{32}\.(?:png|jpg)')
_CHANGED = '发送前看图能力已变化'
_UNAVAILABLE = '这个执行器现在不能接收图片'


def _remove(directory):
    """Remove only our own files. Never descend through links or unknown subtrees."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                return
            for name in os.listdir(fd):
                if _COPY.fullmatch(name):
                    os.unlink(name, dir_fd=fd)
        finally:
            os.close(fd)
        directory.rmdir()
    except OSError:
        pass  # Retry interrupted cleanup at service startup.


def recover_copies(data_dir):
    """Production registry construction runs under the service's data-directory lock."""
    files = ImageFiles(data_dir)
    try:
        if not (files.root / 'turns').exists():
            return
        for directory in files._directory('turns').iterdir():
            if _TURN.fullmatch(directory.name):
                _remove(directory)
    except (OSError, StoreError):
        pass  # An unsafe root will also fail closed at materialization.


class ImageInput:
    """One message, never an arbitrary path or a URL. All checks run under the lease lock."""

    def __init__(self, turn, session, command):
        self.turn, self.session = turn, session
        self.files = ImageFiles(turn.backend.data_dir)
        self.directory = None
        self.copies = []
        self.rejection = None
        self.scope = None
        self.command = tuple(command)
        self.resource = session.resource_id
        self.launch = 'resume' if session.native_id and not session.fresh else 'new'
        if (turn.session['origin'] != 'human' or session.external or not turn.message
                or turn.message.get('kind') == 'dispatch' or not _TURN.fullmatch(turn.id)
                or turn.inbox_item_id or getattr(turn, 'direct_delivery', False)
                or session.id != turn.session['id'] or not turn.images
                or (self.launch == 'resume' and session.native_id != turn.session['cli_session_id'])):
            self._refuse(_UNAVAILABLE)
        self.check()
        ledger = turn.backend.store.images
        try:
            self.records = ledger.images_for_message(turn.message['mid'])
            if [{k: row[k] for k in ('id', 'sha256', 'media_type')} for row in self.records] != turn.images:
                self._refuse(_UNAVAILABLE)
            for row in self.records:
                original = ledger.get_image(row['id'])
                if original['session_id'] != session.id or original['principal'] != turn.principal:
                    self._refuse(_UNAVAILABLE)
        except StoreError:
            self._refuse(_UNAVAILABLE)

    def reject(self, reason='模型拒绝看图'):
        self.rejection = reason

    def _refuse(self, reason):
        self.reject(reason)
        raise ConnectorError('IMAGES_NOT_DELIVERED', reason) from None

    def check(self):
        turn, session = self.turn, self.session
        backend = turn.backend
        try:
            view = require_capability(backend, turn.session, turn.images, before_turn=turn.id)
            binding = view['binding']
            driver = backend.connectors[binding['cli']]
            if driver.probe is None:
                self._refuse(_UNAVAILABLE)
            probed, version = driver.probe.image_launch()
            if (binding['version'] != version or binding['model'] != session.model or binding['launch'] != self.launch
                    or (self.scope is not None and binding != self.scope)
                    or not probed or len(self.command) != 1
                    or not os.path.samefile(probed[0], self.command[0])):
                self._refuse(_CHANGED)
            self.scope = binding
            if binding['cli'] == 'codex' and turn.message['body_ref']['sha256'] == hashlib.sha256(b'').hexdigest():
                # No placeholder text. Require specific proof the CLI starts with empty stdin.
                row = support_table(backend).get(('codex', binding['version'], session.model, self.launch))
                if not row or not any(p['kind'] == 'isolated_image_only' for p in row['evidence']):
                    self._refuse(_UNAVAILABLE)
            if self.copies:
                self._verify_copies()
            if (backend.closing.is_set() or not turn.writable()
                    or self.resource != session.resource_id
                    or backend.store.lease_status(session.id)['resource_id'] != self.resource):
                self._refuse(_CHANGED)
        except (APIError, StoreError, OSError, ValueError):
            self._refuse(_CHANGED)

    def check_size(self, frame):
        if len(frame) > MAX_FRAME:
            self._refuse(_UNAVAILABLE)

    def _load(self, row):
        try:
            return self.files.load(row['sha256'], row['media_type'], row['bytes'])
        except (StoreError, OSError):
            self._refuse(_UNAVAILABLE)

    def blocks(self, cli, text):
        if cli not in ('claude-code', 'acp') or self.scope['cli'] != cli:
            self._refuse(_CHANGED)
        content = [{'type': 'text', 'text': text}] if text else []
        for row in self.records:
            data = base64.b64encode(self._load(row)).decode('ascii')
            if cli == 'acp':
                content.append(dict(type='image', mimeType=row['media_type'], data=data))
            else:
                source = dict(type='base64', media_type=row['media_type'], data=data)
                content.append(dict(type='image', source=source))
        return content

    def paths(self):
        if self.scope['cli'] not in ('codex', 'grok'):
            self._refuse(_CHANGED)
        if self.directory is None:
            try:
                directory = self.files._directory('turns').absolute() / self.turn.id
                directory.mkdir(mode=0o700)
                self.directory = directory
                for row in self.records:
                    suffix = '.png' if row['media_type'] == 'image/png' else '.jpg'
                    path = directory / (uuid.uuid4().hex + suffix)
                    data = self._load(row)
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
                    with os.fdopen(fd, 'wb') as out:
                        out.write(data)
                    self.copies.append(path)
            except (StoreError, OSError):
                self._refuse(_UNAVAILABLE)
        return [str(path) for path in self.copies]

    def _verify_copies(self):
        self.files._directory('turns', self.turn.id)
        if len(self.records) != len(self.copies):
            self._refuse(_UNAVAILABLE)
        for row, path in zip(self.records, self.copies):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as source:
                info = os.fstat(fd)
                if (info.st_uid != os.geteuid() or info.st_nlink != 1 or not stat.S_ISREG(info.st_mode)
                        or stat.S_IMODE(info.st_mode) != 0o400 or info.st_size != row['bytes']
                        or hashlib.sha256(source.read(row['bytes'] + 1)).hexdigest() != row['sha256']):
                    self._refuse(_UNAVAILABLE)

    def cleanup(self):
        if self.directory is not None:
            try:
                self.files._directory('turns')
            except (StoreError, OSError):
                return
            _remove(self.directory)


# Mask whole values, including unknown nested tool/result fields and split text deltas.
_EMBEDDED = re.compile(r'data:image/|base64,|/images/turns/|[a-f0-9]{32}\.(?:png|jpg)|[A-Za-z0-9+/]{64,}', re.I)
_HIDDEN = '〔图片内容已隐藏〕'


def _safe(value):
    if isinstance(value, str):
        return _HIDDEN if _EMBEDDED.search(value.replace('\\/', '/')) else value
    if isinstance(value, dict):
        if value.get('type') in ('image', 'input_image', 'image_url', 'base64'):
            return _HIDDEN
        return {_safe(k): _safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe(v) for v in value]
    return value


def safe_output(events, closing):
    """Coalesce an unfinished line so a path or data URL split across deltas stays private."""
    pending = []
    for event in events:
        if event is closing:
            yield event
            continue
        data = event['data']
        if event['type'] == 'session.output':
            lines = data['chunk'].split('\n')
            if len(lines) == 1:
                pending.append(lines[0])
                continue
            lines[0] = ''.join(pending) + lines[0]
            pending = [lines.pop()]
            yield {'type': 'session.output', 'data': {'chunk': ''.join(_safe(s) + '\n' for s in lines)}}
        else:
            yield {**event, 'data': {**data, 'payload': _safe(data['payload'])}}
    if tail := ''.join(pending):
        yield {'type': 'session.output', 'data': {'chunk': _safe(tail)}}
