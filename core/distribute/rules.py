"""The managed rule block, byte-exact outside it (same markers as rules-sync.py).

A line is a marker only when it equals the start or end line verbatim. A line
that merely carries the marker fingerprint (lower-cased, letters and digits only)
is a forged or broken marker; with a missing, duplicated or reversed pair the
file is corrupt and nothing is written."""
import re

from . import Corrupt

START = '<!-- >>> rules-sync-core-block 核心规范（rules-sync.py 生成，勿手改） -->'.encode()
END = '<!-- <<< rules-sync-core-block 核心规范（rules-sync.py 生成，勿手改） -->'.encode()
_FINGERPRINT = re.compile(rb'[^a-z0-9]+')


def block(rule):
    body = rule if rule.endswith(b'\n') else rule + b'\n'
    return START + b'\n' + body + END + b'\n'


def _forged(line):
    return b'rulessynccoreblock' in _FINGERPRINT.sub(b'', line.lower())


def render(existing, rule):
    """The bytes the file must hold: the block with `rule`, every other byte kept.

    `existing` is None for a missing file, which then becomes just the block; a
    file without a block gets it appended after a blank line."""
    if _forged(rule):
        raise Corrupt('rule carries the reserved marker word')
    new = block(rule)
    if not existing:
        return new
    lines = existing.splitlines(keepends=True)
    bare = [line.rstrip(b'\r\n') for line in lines]
    begins = [i for i, line in enumerate(bare) if line == START]
    ends = [i for i, line in enumerate(bare) if line == END]
    forged = [i for i, line in enumerate(bare) if _forged(line) and i not in begins and i not in ends]
    paired = len(begins) == 1 and len(ends) == 1 and begins[0] < ends[0]
    if forged or (begins or ends) and not paired:
        raise Corrupt('managed block markers are missing, duplicated, forged or out of order')
    if not begins:
        return existing + (b'\n' if existing.endswith(b'\n') else b'\n\n') + new
    return b''.join(lines[:begins[0]]) + new + b''.join(lines[ends[0] + 1:])
