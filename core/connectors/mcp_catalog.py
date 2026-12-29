"""Read-only, secret-free catalog of locally configured MCP servers.

Scans local configuration files for OpenCode, Claude Code, Antigravity and Codex
to discover MCP server names, sources and transport types (`stdio`, `http`, `unknown`).
Never modifies any file, never follows symlinks, never reads files larger than 2 MiB,
and never decodes, caches, logs or returns tokens, API keys, env values, headers, URLs
or command arguments.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat

MCP_NAME_PATTERN = re.compile(r'^[A-Za-z0-9._-]{1,64}$')
RESERVED_MCP_NAMES = frozenset({'anpai'})
MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB
_MAX_KEY_BYTES = 6 * 64  # worst-case \uXXXX escaped 64-char name
_MAX_TYPE_BYTES = 6 * 24
_MAX_DEPTH = 64

_CODEX_SECTION_PATTERNS = (
    re.compile(rb'^\s*\[mcp_servers\.([A-Za-z0-9_-]{1,64})\]\s*(?:#.*)?$'),
    re.compile(rb'^\s*\[mcp_servers\."([A-Za-z0-9._-]{1,64})"\]\s*(?:#.*)?$'),
    re.compile(rb"^\s*\[mcp_servers\.'([A-Za-z0-9._-]{1,64})'\]\s*(?:#.*)?$"),
)


def is_valid_mcp_name(name: object) -> bool:
    """True when `name` is a legal non-reserved MCP server identifier."""
    return (isinstance(name, str)
            and name not in RESERVED_MCP_NAMES
            and MCP_NAME_PATTERN.fullmatch(name) is not None)


def _read_safe_file(path: Path, max_bytes: int = MAX_FILE_BYTES) -> bytes | None:
    """Read a regular non-symlink file of at most `max_bytes`, or return None."""
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            chunks.append(chunk)
        if total > max_bytes:
            return None
        return b''.join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


class _JsoncScanner:
    """One-pass JSON/JSONC scanner that skips arbitrary values without retaining them."""

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def ws(self) -> None:
        data, end = self.data, len(self.data)
        while self.pos < end:
            byte = data[self.pos]
            if byte in b' \t\r\n':
                self.pos += 1
            elif data.startswith(b'//', self.pos):
                stop = data.find(b'\n', self.pos)
                self.pos = end if stop < 0 else stop + 1
            elif data.startswith(b'/*', self.pos):
                stop = data.find(b'*/', self.pos + 2)
                if stop < 0:
                    raise ValueError('unterminated comment')
                self.pos = stop + 2
            else:
                return

    def peek(self) -> int | None:
        self.ws()
        return self.data[self.pos] if self.pos < len(self.data) else None

    def take(self, byte: int) -> bool:
        if self.pos < len(self.data) and self.data[self.pos] == byte:
            self.pos += 1
            return True
        return False

    def expect(self, byte: int) -> None:
        if not self.take(byte):
            raise ValueError('unexpected character')

    def string(self, limit: int) -> bytes | None:
        """Scan past a JSON string; return raw bytes only when length <= limit."""
        self.expect(0x22)
        data, start = self.data, self.pos
        end = len(data)
        while self.pos < end:
            byte = data[self.pos]
            if byte == 0x5C:
                self.pos += 2
            elif byte == 0x22:
                raw = data[start:self.pos] if (self.pos - start) <= limit else None
                self.pos += 1
                return raw
            else:
                self.pos += 1
        raise ValueError('unterminated string')

    def key(self, limit: int = _MAX_KEY_BYTES) -> str | None:
        raw = self.string(limit)
        if raw is None:
            return None
        try:
            decoded = json.loads(b'"' + raw + b'"')
        except ValueError:
            return None
        return decoded if isinstance(decoded, str) else None

    def short_string(self, limit: int = _MAX_TYPE_BYTES) -> str | None:
        """If the next value is a short JSON string, decode it; otherwise skip any value."""
        self.ws()
        if self.pos >= len(self.data):
            raise ValueError('missing value')
        if self.data[self.pos] != 0x22:
            self.skip()
            return None
        raw = self.string(limit)
        if raw is None:
            return None
        try:
            decoded = json.loads(b'"' + raw + b'"')
        except ValueError:
            return None
        return decoded if isinstance(decoded, str) else None

    def skip(self, depth: int = 0) -> None:
        if depth > _MAX_DEPTH:
            raise ValueError('nesting too deep')
        self.ws()
        if self.pos >= len(self.data):
            raise ValueError('missing value')
        byte = self.data[self.pos]
        if byte == 0x22:
            self.string(0)
        elif byte in (0x7B, 0x5B):
            self.pos += 1
            closing = 0x7D if byte == 0x7B else 0x5D
            while True:
                self.ws()
                if self.take(closing):
                    return
                if self.take(0x2C):
                    continue
                if byte == 0x7B:
                    self.string(0)
                    self.ws()
                    self.expect(0x3A)
                self.skip(depth + 1)
        elif byte in b'-0123456789':
            while self.pos < len(self.data) and self.data[self.pos] in b'+-.eE0123456789':
                self.pos += 1
        else:
            for literal in (b'true', b'false', b'null'):
                if self.data.startswith(literal, self.pos):
                    self.pos += len(literal)
                    return
            raise ValueError('unexpected value')


def _scan_server_entry(scanner: _JsoncScanner, *, mode: str) -> str | None:
    """Inspect a server object's metadata keys without reading any secret values.

    Returns 'stdio' | 'http' | 'unknown' for a JSON object, or None if the value is not an object.
    """
    if scanner.peek() != 0x7B:
        scanner.skip()
        return None
    scanner.expect(0x7B)
    type_val: str | None = None
    has_url = False
    has_command = False
    while True:
        scanner.ws()
        if scanner.take(0x7D):
            break
        if scanner.take(0x2C):
            continue
        field = scanner.key(32)
        scanner.ws()
        scanner.expect(0x3A)
        if field == 'type':
            type_val = scanner.short_string(_MAX_TYPE_BYTES)
        elif field == 'url':
            has_url = True
            scanner.skip()
        elif field == 'command':
            has_command = True
            scanner.skip()
        else:
            scanner.skip()
        scanner.ws()
        if scanner.take(0x2C):
            continue
        scanner.expect(0x7D)
        break

    kind = type_val.lower() if isinstance(type_val, str) else None
    if mode == 'opencode':
        if kind in ('local', 'stdio'):
            return 'stdio'
        if kind in ('remote', 'http', 'sse'):
            return 'http'
        if has_url:
            return 'http'
        if has_command:
            return 'stdio'
        return 'unknown'
    # Claude Code format
    if has_url or kind in ('http', 'sse'):
        return 'http'
    if has_command or kind == 'stdio':
        return 'stdio'
    return 'unknown'


def _scan_server_map(scanner: _JsoncScanner, found: dict[str, str], *, mode: str,
                     allow_nested_servers: bool = False) -> None:
    if scanner.peek() != 0x7B:
        scanner.skip()
        return
    scanner.expect(0x7B)
    while True:
        scanner.ws()
        if scanner.take(0x7D):
            return
        if scanner.take(0x2C):
            continue
        name = scanner.key(_MAX_KEY_BYTES)
        scanner.ws()
        scanner.expect(0x3A)
        if allow_nested_servers and name == 'servers':
            _scan_server_map(scanner, found, mode=mode, allow_nested_servers=False)
        else:
            transport = _scan_server_entry(scanner, mode=mode)
            if transport is not None and is_valid_mcp_name(name):
                found[name] = transport
        scanner.ws()
        if scanner.take(0x2C):
            continue
        scanner.expect(0x7D)
        return


def _parse_jsonc_root(data: bytes, *, section_key: str, mode: str,
                      allow_nested_servers: bool = False) -> dict[str, str]:
    scanner = _JsoncScanner(data)
    scanner.ws()
    if not scanner.take(0x7B):
        raise ValueError('expected object root')
    found: dict[str, str] = {}
    while True:
        scanner.ws()
        if scanner.take(0x7D):
            break
        if scanner.take(0x2C):
            continue
        key = scanner.key(32)
        scanner.ws()
        scanner.expect(0x3A)
        if key == section_key:
            _scan_server_map(scanner, found, mode=mode, allow_nested_servers=allow_nested_servers)
        else:
            scanner.skip()
        scanner.ws()
        if not scanner.take(0x2C):
            scanner.ws()
            scanner.expect(0x7D)
            break
    return found


def _scan_opencode(home: Path) -> dict[str, str]:
    base = home / '.config' / 'opencode'
    for filename in ('opencode.jsonc', 'opencode.json'):
        candidate = base / filename
        try:
            candidate.lstat()
        except OSError:
            continue
        data = _read_safe_file(candidate)
        if data is None:
            return {}
        try:
            return _parse_jsonc_root(data, section_key='mcp', mode='opencode', allow_nested_servers=True)
        except (ValueError, IndexError, RecursionError):
            return {}
    return {}


def _scan_claude(home: Path) -> dict[str, str]:
    data = _read_safe_file(home / '.claude.json')
    if data is None:
        return {}
    try:
        return _parse_jsonc_root(data, section_key='mcpServers', mode='claude')
    except (ValueError, IndexError, RecursionError):
        return {}


def _scan_antigravity(home: Path) -> dict[str, str]:
    gemini = home / '.gemini'
    mcp_dir = gemini / 'antigravity-cli' / 'mcp'
    found: dict[str, str] = {}
    try:
        if stat.S_ISDIR(mcp_dir.lstat().st_mode):
            with os.scandir(mcp_dir) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    if is_valid_mcp_name(entry.name):
                        found[entry.name] = 'unknown'
    except OSError:
        found.clear()

    data = _read_safe_file(gemini / 'config' / 'mcp_config.json')
    if data is not None:
        try:
            # Directory entries only carry 'unknown', so JSON can upgrade them.
            found.update(_parse_jsonc_root(data, section_key='mcpServers', mode='claude'))
        except (ValueError, IndexError, RecursionError):
            pass
    return found


def _scan_codex(home: Path) -> dict[str, str]:
    data = _read_safe_file(home / '.codex' / 'config.toml')
    if data is None:
        return {}
    found: dict[str, str] = {}
    for line in data.splitlines():
        for pattern in _CODEX_SECTION_PATTERNS:
            match = pattern.match(line)
            if match:
                name = match.group(1).decode('ascii', errors='ignore')
                if is_valid_mcp_name(name):
                    found[name] = 'unknown'
                break
    return found


def discover_local_mcps(home: str | os.PathLike[str] | None = None) -> list[dict[str, object]]:
    """Discover locally configured MCP servers (name, sorted sources, transport) read-only."""
    root = Path(home) if home is not None else Path.home()
    merged: dict[str, dict[str, object]] = {}
    scanners = (
        ('claude', _scan_claude),
        ('opencode', _scan_opencode),
        ('antigravity', _scan_antigravity),
        ('codex', _scan_codex),
    )
    for source, scan in scanners:
        for name, transport in scan(root).items():
            if not is_valid_mcp_name(name):
                continue
            entry = merged.get(name)
            if entry is None:
                merged[name] = {'sources': {source}, 'transport': transport}
            else:
                entry['sources'].add(source)
                if entry['transport'] == 'unknown' and transport in ('stdio', 'http'):
                    entry['transport'] = transport
    return [
        {'name': name, 'sources': sorted(info['sources']), 'transport': info['transport']}
        for name, info in sorted(merged.items())
    ]
