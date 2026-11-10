"""Mask recognisable credentials before text is stored or published.

Labeled values (`password=…`, `bearer …`) keep their prefix. Bare tokens and
private-key blocks are replaced whole. Streaming callers hold a tail that
could still grow: the unfinished line, and any private-key block that has
not reached its END line.
"""
import re

SECRET = re.compile(r'(?i)\b(password|passwd|api[_-]?key|secret|token)(\s*[=:]\s*)[^\s;,&]+'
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


def redact(text):
    """Mask every complete credential in `text`, including an unclosed private-key block."""
    text = _PEM_CLOSED.sub('[REDACTED]', text)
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


def split_stream(text):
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
    return text[:cut], text[cut:]
