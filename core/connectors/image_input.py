"""Translate a bound human message into a single, fenced native image input."""
from array import array
import base64
import hashlib
import os
import re
import stat
import uuid

from core.api import APIError
from core.backend.images import ImageFiles, native_image_launch, require_capability, support_table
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
        self.launch = native_image_launch(session)
        self.encodings = set()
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
        if not ((cli == 'acp' and self.scope['cli'] in ('acp', 'opencode'))
                or (cli == 'claude-code' and self.scope['cli'] == 'claude-code')):
            self._refuse(_CHANGED)
        content = [{'type': 'text', 'text': text}] if text else []
        for row in self.records:
            data = base64.b64encode(self._load(row)).decode('ascii')
            self.encodings.add(data.rstrip('='))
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
                    self.encodings.add(base64.b64encode(data).decode('ascii').rstrip('='))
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


# Explicit image envelopes and private copy paths remain sensitive in their own right.
_EMBEDDED = re.compile(r'data:image/|base64,|/images/turns/|[a-f0-9]{32}\.(?:png|jpg)', re.I)
_HIDDEN = '〔图片内容已隐藏〕'


def _compact(text):
    return ''.join(text.split()).replace('\\/', '/').replace('-', '+').replace('_', '/')


def _mask(text, encodings):
    """Match the exact unpadded bytes and project matches back onto the original text."""
    compact = _compact(text)
    spans = []
    for image in encodings:
        start = compact.find(image)
        while start >= 0:
            end = start + len(image)
            padding = '=' * (-len(image) % 4)
            if compact.startswith(padding, end):
                end += len(padding)
            spans.append((start, end))
            start = compact.find(image, end)
    if not spans:
        return text

    # Map only the match boundaries, without a per-character offset table.
    boundaries = sorted({i for start, end in spans for i in (start, end - 1)}, reverse=True)
    positions = {}
    count = 0
    for run in re.finditer(r'\\\s*/|[^\s\\]+|\\', text):
        escaped = run[0].startswith('\\') and len(run[0]) > 1
        size = 1 if escaped else len(run[0])
        while boundaries and boundaries[-1] < count + size:
            index = boundaries.pop()
            pos = run.start() + index - count
            positions[index] = (pos, run.end() if escaped else pos + 1)
        if not boundaries:
            break
        count += size

    parts = []
    cursor = 0
    for start, end in sorted(spans):
        left, right = positions[start][0], positions[end - 1][1]
        if left >= cursor:
            parts.extend((text[cursor:left], _HIDDEN))
        cursor = max(cursor, right)
    return ''.join(parts) + text[cursor:]


class _ImageFragments:
    """Every 40-character match includes a complete aligned 20-character image block."""
    BLOCK = 20
    WIDTH = 2 * BLOCK

    def __init__(self, encoded):
        self.image = encoded + '=' * (-len(encoded) % 4)
        # Two packed indices per block, about 2.2 MiB for a 4 MiB original.
        # Keep every collision in the chain and verify the actual characters.
        count = len(self.image) // self.BLOCK
        self.heads = array('i', [-1]) * count
        self.links = array('i')
        for index in range(count):
            pos = index * self.BLOCK
            bucket = hash(self.image[pos:pos + self.BLOCK]) % count
            self.links.append(self.heads[bucket])
            self.heads[bucket] = index

    def matches(self, text):
        if len(self.image) < self.WIDTH or len(text) < self.WIDTH:
            return False
        for offset in range(len(text) - self.BLOCK + 1):
            block = text[offset:offset + self.BLOCK]
            index = self.heads[hash(block) % len(self.heads)]
            while index >= 0:
                pos = index * self.BLOCK
                index = self.links[index]
                if not self.image.startswith(block, pos):
                    continue
                # The first aligned block starts 0..19 characters into a match.
                left = 0
                limit = min(self.BLOCK - 1, offset, pos)
                while left < limit and text[offset - left - 1] == self.image[pos - left - 1]:
                    left += 1
                start = offset - left
                end = start + self.WIDTH
                if end <= len(text) and self.image.startswith(text[start:end], pos - left):
                    return True
        return False


def _has_fragment(values, indexes):
    """Join only adjacent strings and retain just enough overlap across boundaries."""
    chunk_size = 16 * 1024
    tail = ''
    for value in values:
        if not isinstance(value, str):
            tail = ''
            continue
        for offset in range(0, len(value), chunk_size):
            text = _compact(tail + value[offset:offset + chunk_size])
            if any(index.matches(text) for index in indexes):
                return True
            tail = text[-(_ImageFragments.WIDTH - 1):]
    return False


def _safe(value, encodings, indexes=None):
    if isinstance(value, str):
        if _EMBEDDED.search(value.replace('\\/', '/')):
            return _HIDDEN
        if indexes is not None:
            return _HIDDEN if _has_fragment((value,), indexes) else value
        return _mask(value, encodings)
    if isinstance(value, dict):
        if value.get('type') in ('image', 'input_image', 'image_url', 'base64'):
            return _HIDDEN
        return {_safe(k, encodings, indexes): _safe(v, encodings, indexes) for k, v in value.items()}
    if isinstance(value, list):
        if indexes is not None and _has_fragment(value, indexes):
            return _HIDDEN
        return [_safe(v, encodings, indexes) for v in value]
    return value


def _continuations(line, encodings, previous):
    """Track exact image prefixes spanning lines, without rescanning earlier lines."""
    for image, matched in previous:
        if matched + len(line) < len(image) and image.startswith(line, matched):
            yield image, matched + len(line)
    for image in encodings:
        # Search for the header first, including a header split at the newline.
        header = image[:8]
        start = line.find(header, max(0, len(line) - len(image) + 1))
        while start >= 0:
            if image.startswith(line[start:]):
                yield image, len(line) - start
            start = line.find(header, start + 1)
        for size in range(1, min(len(header), len(line) + 1)):
            if line.endswith(header[:size]):
                yield image, size


def safe_output(events, closing, encodings):
    """Hold unfinished lines and possible wrapped echoes until a full comparison is possible."""
    pending, wrapped, prefixes = [], [], []
    indexes = None
    for event in events:
        if event is closing:
            yield event
            continue
        data = event['data']
        if event['type'] != 'session.output':
            tool = data.get('kind') in ('tool_call', 'tool_result')
            # ACP constructs the input after its handshake, while the pump is running.
            if tool and indexes is None and encodings:
                indexes = [_ImageFragments(image) for image in encodings]
            payload = _safe(data['payload'], encodings, indexes if tool else None)
            yield {**event, 'data': {**data, 'payload': payload}}
            continue
        lines = data['chunk'].split('\n')
        pending.append(lines[0])
        if len(lines) == 1:
            continue
        lines[0] = ''.join(pending)
        pending = [lines.pop()]
        ready = []
        for line in lines:
            wrapped.append(line + '\n')
            prefixes = list(_continuations(_compact(line), encodings, prefixes))
            if not prefixes:
                ready.extend(wrapped)
                wrapped.clear()
        if ready:
            yield {'type': 'session.output', 'data': {'chunk': _safe_lines(''.join(ready), encodings)}}
    if tail := ''.join(wrapped + pending):
        yield {'type': 'session.output', 'data': {'chunk': _safe_lines(tail, encodings)}}


def _safe_lines(text, encodings):
    masked = _mask(text, encodings)
    return '\n'.join(_HIDDEN if _EMBEDDED.search(line.replace('\\/', '/')) else line
                     for line in masked.split('\n'))
