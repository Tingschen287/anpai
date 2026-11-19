"""Mask recognisable credentials before text is stored or published.

Labeled values (`password=…`, `bearer …`) keep their prefix. Bare tokens and
private-key blocks are replaced whole. Streaming callers hold a tail that
could still grow: the unfinished line, and any private-key block that has
not reached its END line.
"""
import json
import re

_MASK = '[REDACTED]'
_FIELD_SUFFIXES = r'[a-z0-9_]+_(?:api_key|token|secret|password)'
_FIELD_NAMES = (r'password|passwd|api[_-]?key|secret|token|access[_-]?token|'
                r'refresh[_-]?token|client[_-]?secret|authorization|private[_-]?key|' + _FIELD_SUFFIXES)
_SECRET_FIELD = re.compile(_FIELD_NAMES, re.I)
_JSON_SECRET = re.compile(r'(?i)("(?:' + _FIELD_NAMES + r')"\s*:\s*)"(?:[^"\\]|\\.)*"')

SECRET = re.compile(r'(?i)\b(password|passwd|api[_-]?key|secret|token|' + _FIELD_SUFFIXES + r')(\s*[=:]\s*)[^\s;,&]+'
                    r'|\b(bearer\s+)[\w.~+/-]+=*')
_SK = re.compile(r'(?<![A-Za-z0-9])sk-(?:ant-)?[A-Za-z0-9_-]{20,}')
_GHP = re.compile(r'(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{36}(?![A-Za-z0-9])')
_GITHUB_PAT = re.compile(r'(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}(?![A-Za-z0-9])')
_SLACK = re.compile(r'(?<![A-Za-z0-9])xox[bpa]-[0-9]{10,13}-[0-9A-Za-z-]{10,}(?![A-Za-z0-9-])')
_AWS = re.compile(r'(?<![A-Z0-9])AKIA[0-9A-Z]{16}(?![A-Z0-9])')
_JWT = re.compile(r'(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])')
_PEM_CLOSED = re.compile(r'-----BEGIN ((?:[A-Z0-9]+ )*)PRIVATE KEY-----[\s\S]*?-----END \1PRIVATE KEY-----')
_PEM_OPEN = re.compile(r'-----BEGIN ((?:[A-Z0-9]+ )*)PRIVATE KEY-----[\s\S]*\Z')
_PEM_BEGIN = re.compile(r'-----BEGIN ((?:[A-Z0-9]+ )*)PRIVATE KEY-----')
_PEM_END = re.compile(r'-----END ((?:[A-Z0-9]+ )*)PRIVATE KEY-----')
_BARE = (_SK, _GHP, _GITHUB_PAT, _SLACK, _AWS, _JWT)


def _mask_labeled(match):
    prefix = match.group(1) + match.group(2) if match.group(1) else match.group(3)
    return prefix + '[REDACTED]'


def redact(text, *, secrets=()):
    """Mask complete credentials in text and in JSON-compatible tool output."""
    if isinstance(text, dict):
        return {redact(key, secrets=secrets): _MASK if _SECRET_FIELD.fullmatch(key)
                else redact(value, secrets=secrets) for key, value in text.items()}
    if isinstance(text, (list, tuple)):
        return [redact(item, secrets=secrets) for item in text]
    if not isinstance(text, str):
        return text
    spellings = (value for secret in secrets if secret for value in (
        secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]))
    for value in sorted(dict.fromkeys(spellings), key=len, reverse=True):
        text = text.replace(value, _MASK)
    text = _JSON_SECRET.sub(r'\1"[REDACTED]"', text)
    text = _PEM_CLOSED.sub(_MASK, text)
    text = _PEM_OPEN.sub('[REDACTED]', text)
    text = SECRET.sub(_mask_labeled, text)
    for pattern in _BARE:
        text = pattern.sub('[REDACTED]', text)
    return text


def _matching_end(text, begin):
    for end in _PEM_END.finditer(text, begin.end()):
        if end.group(1) == begin.group(1):
            return end
    return None


def split_stream(text, *, secrets=()):
    """Split `text` into (publishable, hold).

    The hold is the unfinished line, plus a private-key block whose END banner
    is not yet inside that publishable prefix. A secret cut between chunks or
    lines stays out of the prefix.
    """
    if not text:
        return '', ''
    cut = text.rfind('\n') + 1
    for begin in _PEM_BEGIN.finditer(text):
        end = _matching_end(text, begin)
        if end is None or end.end() > cut:
            cut = min(cut, begin.start())
            break
    # A configured secret can cross the line where streaming normally publishes.
    # Hold the whole line until the continuation is known.
    while cut:
        earlier = cut
        for secret in secrets:
            for newline in re.finditer('\n', secret):
                size = newline.end()
                continuation = secret[size:]
                if (continuation and text.endswith(secret[:size], 0, cut)
                        and continuation.startswith(text[cut:cut + len(continuation)])):
                    earlier = min(earlier, text.rfind('\n', 0, cut - size) + 1)
        if earlier == cut:
            break
        cut = earlier
    return text[:cut], text[cut:]
