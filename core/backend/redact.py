"""Mask recognisable credentials before text is stored or published.

Labeled values (`password=…`, `bearer …`) keep their prefix. Bare tokens and
private-key blocks are replaced whole. Streaming callers hold a tail that
could still grow: the unfinished line, and any private-key block that has
not reached its END line.
"""
import json
import re

_MASK = '[REDACTED]'
_FIELD_SUFFIXES = r'_(?:api_key|token|secret|password)'
_FIELD_NAMES = (r'password|passwd|api[_-]?key|secret|token|access[_-]?token|'
                r'refresh[_-]?token|client[_-]?secret|authorization|private[_-]?key')
_SECRET_FIELD = re.compile(rf'(?:{_FIELD_NAMES}|.*{_FIELD_SUFFIXES})', re.I | re.S)
_JSON_STRING = r'(?<!\\)"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"'
_JSON_QUOTED = re.compile(_JSON_STRING)
_JSON_NUMBER = r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?(?=[\s,}\]]|$)'
_JSON_FIELD = re.compile(rf'({_JSON_STRING})(\s*:\s*)(?:{_JSON_STRING}|{_JSON_NUMBER})')

SECRET = re.compile(rf'(?i)\b(password|passwd|api[_-]?key|secret|token|\w*{_FIELD_SUFFIXES})(\s*[=:]\s*)[^\s;,&]+'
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
# Window and session values are unpadded base64url encodings of 32 bytes.
# A historical value can begin inside a longer URL-safe string. Consume the
# rest of that run too so a partial credential cannot survive.
_ISSUED = re.compile(r'[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048][A-Za-z0-9_-]*')


def _mask_labeled(match):
    prefix = match.group(1) + match.group(2) if match.group(1) else match.group(3)
    return prefix + '[REDACTED]'


def _mask_json_field(match):
    if _SECRET_FIELD.fullmatch(json.loads(match[1])):
        return match[1] + match[2] + json.dumps(_MASK)
    return match[0]


def _mask_json_string(match, secrets, historical):
    if '\\' not in match[0]:
        return match[0]
    decoded = masked = json.loads(match[0])
    for secret in secrets:
        masked = masked.replace(secret, _MASK)
    if historical:
        masked = _ISSUED.sub(_MASK, masked)
    return json.dumps(masked) if masked != decoded else match[0]


def redact(text, *, secrets=(), exact_only=False, preserve_keys=False, historical=False):
    """Mask complete credentials in text and in JSON-compatible tool output."""
    if isinstance(text, dict):
        result = {}
        for key, value in text.items():
            if preserve_keys and not isinstance(key, str):
                raise ValueError('unsafe object key')
            safe_key = redact(key, secrets=secrets, exact_only=exact_only, historical=historical)
            if preserve_keys and safe_key != key:
                raise ValueError('unsafe object key')
            result[safe_key] = (_MASK if not exact_only and _SECRET_FIELD.fullmatch(key)
                                else redact(value, secrets=secrets, exact_only=exact_only,
                                            preserve_keys=preserve_keys, historical=historical))
        return result
    if isinstance(text, (list, tuple)):
        return [redact(item, secrets=secrets, exact_only=exact_only, preserve_keys=preserve_keys,
                       historical=historical)
                for item in text]
    if not isinstance(text, str):
        return text
    if not exact_only:
        text = _JSON_FIELD.sub(_mask_json_field, text)
    if (secrets or historical) and '\\' in text:
        configured = sorted(filter(None, secrets), key=len, reverse=True)
        text = _JSON_QUOTED.sub(lambda match: _mask_json_string(match, configured, historical), text)
    spellings = (value for secret in secrets if secret for value in (
        secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]))
    for value in sorted(dict.fromkeys(spellings), key=len, reverse=True):
        text = text.replace(value, _MASK)
    if exact_only:
        return text
    text = _PEM_CLOSED.sub(_MASK, text)
    text = _PEM_OPEN.sub('[REDACTED]', text)
    text = SECRET.sub(_mask_labeled, text)
    for pattern in _BARE:
        text = pattern.sub('[REDACTED]', text)
    return _ISSUED.sub(_MASK, text) if historical else text


def action_history(value, secrets):
    """Publish action fields without relying on the current window's bearer."""
    target = dict(value['target'])
    if 'plugin_id' in target:
        target['plugin_id'] = redact(target['plugin_id'], secrets=secrets, historical=True)
    return {**value, 'target': target,
            'action': redact(value['action'], secrets=secrets, historical=True),
            'arguments': redact(value['arguments'], secrets=secrets, historical=True)}


def decision_history(value, secrets):
    """Action-backed decisions and their increments carry a copy of the action."""
    if value.get('action') is None:
        return value
    return {**value, 'context': redact(value['context'], secrets=secrets, historical=True),
            'action': action_history(value['action'], secrets)}


def _matching_end(text, begin):
    for end in _PEM_END.finditer(text, begin.end()):
        if end.group(1) == begin.group(1):
            return end
    return None


def split_stream(text):
    """Split `text` into (publishable, hold).

    The hold is the unfinished line, plus a private-key block whose END banner
    is not yet inside that publishable prefix.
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
