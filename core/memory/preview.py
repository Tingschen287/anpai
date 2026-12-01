"""Per-item migration preview: content refs, target paths, exact diffs and a content-addressed id."""
import hashlib
import json
import re
from pathlib import PurePosixPath

TARGET = '03.knowledge/memory/'
_UNSAFE = re.compile(r'[^\w-]+')


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def added(path, text):
    """The unified diff that creates path with exactly the text's lines."""
    lines = text.splitlines(keepends=True)
    count = '' if len(lines) == 1 else f',{len(lines)}'
    return f'--- /dev/null\n+++ b/{path}\n@@ -0,0 +1{count} @@\n' + ''.join('+' + line for line in lines)


def build(shareable, excluded, save):
    """Items keyed by content hash so identical memories collapse; save(text) returns a content ref."""
    items, texts = {}, {}
    for entry, kind in shareable:
        ref = save(entry.text)
        if ref['sha256'] != _digest(entry.text):
            raise ValueError('content changed while storing')
        texts[ref['sha256']] = entry.text
        items.setdefault(ref['sha256'], {'id': ref['sha256'], 'kind': kind, 'source': entry.path,
                                          'content_ref': ref})
    used = set()
    for item in sorted(items.values(), key=lambda item: item['source']):
        slug = _UNSAFE.sub('-', PurePosixPath(item['source']).stem.lower()).strip('-')[:64] or 'item'
        name = TARGET + slug + '.md'
        if name in used:
            name = TARGET + slug + '-' + item['id'][:8] + '.md'
        item['path'] = name
        used.add(name)
    ordered = sorted(items.values(), key=lambda item: (item['kind'], item['path']))
    for item in ordered:
        item['diff'] = added(item['path'], texts[item['id']])
        item['diff_sha256'] = _digest(item['diff'])
    return ordered, excluded


def document(items, excluded, save):
    """Save the body under its own hash; return (preview id, output text) carrying the same items."""
    body = _json({'items': items, 'excluded': excluded})
    preview_id = _digest(body)
    if save(body)['sha256'] != preview_id:
        raise ValueError('preview changed while storing')
    return preview_id, _json({'id': preview_id, 'items': items, 'excluded': excluded})
