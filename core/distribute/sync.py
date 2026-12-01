"""Sync and check over every enabled distribution row.

Both evaluate the same cells. Sync writes each due target and refuses the rest;
check only reads and reports drift. An issue is `<code>:<cli>:<kind>`, plus
`:<relative path>` for drift and corruption. Check stays silent about cells that
were never distributable (`unsupported`, `unregistered`): nothing can drift there.
A row records its success hash only when every target was written or already
current; with several targets the hash covers all of them.
"""
import hashlib
import json

from core.intake.content import ContentFiles

from . import Rejected, references
from .adapters import find
from .paths import Target

SILENT = ('unsupported', 'unregistered')


def _text(code, cli, kind, path=None):
    return ':'.join((code, cli, kind) if path is None else (code, cli, kind, path))


def _cell(backend, adapter, cli, content, write):
    """(code, path, hash): the refusal or drift code with its path, or the file hash."""
    path = None
    try:
        root = getattr(backend, 'distribution_roots', {}).get(cli)
        if root is None:
            raise Rejected('unregistered')
        path = adapter.relative_path(content)
        target = Target(root, path)
        try:
            data = adapter.render(target.existing, content)
            if write:
                target.write(data)
            elif data != target.existing:
                return 'hash_mismatch', path, None
        finally:
            target.close()
        return None, None, hashlib.sha256(data).hexdigest()
    except Rejected as refusal:
        return refusal.code, None, None
    except ValueError:  # Corrupt, or an adapter that cannot parse the existing bytes
        return 'corrupt', path, None


def ready_mcp(backend, item, source):
    """Require the registered server to still be present in its managed targets."""
    content = references.native_source(source)
    return bool(item['enabled'] and item['last_hash'] and item['targets']) and all(
        (adapter := find(cli, 'mcp')) is not None and _cell(backend, adapter, cli, content, False)[0] is None
        for cli in item['targets'])


def run(backend, *, write):
    """Issues in row order after writing every due target (write=True) or only checking."""
    found = []
    for item in backend.store.m5.list_distributions():
        if not item['enabled']:
            continue
        content = ContentFiles(backend.data_dir).read(item['source']).encode('utf-8')
        malformed = False
        if item['kind'] == 'mcp':
            try:
                content = references.native_source(content)
            except ValueError:
                malformed = True
        cells = []
        for cli in item['targets']:
            adapter = find(cli, item['kind'])
            code, path, digest = (('unsupported', None, None) if adapter is None
                                  else ('corrupt', None, None) if malformed
                                  else _cell(backend, adapter, cli, content, write))
            cells.append((cli, code, digest))
            if code is not None and (write or code not in SILENT):
                found.append(_text(code, cli, item['kind'], path))
        if write and cells and all(code is None for _, code, _ in cells):
            written = [[cli, digest] for cli, _, digest in cells]
            digest = written[0][1] if len(written) == 1 else hashlib.sha256(json.dumps(written).encode()).hexdigest()
            backend.store.m5.set_distribution_hash(item['id'], digest)
    return found
