"""Evaluate the frozen Claude rules without shell execution or caller-supplied paths."""
import json
import re
import shlex
from pathlib import Path


# windows-host-guard.py and gitlab-admin-guard.py evaluate simple command segments.
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1[^\n]*\n.*?\n[ \t]*\2[ \t]*(?=\n|\)|$)", re.S)
_SEPARATOR = re.compile(r"&&|\|\||[;|\n]")
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")
_MENTION_ONLY = {"git", "grep", "rg", "egrep", "echo", "printf", "cat", "sed", "awk", "less", "head", "tail"}
_WINDOWS_CTX = re.compile(r"(?i)(\.exe\b|powershell|pwsh|cmd\.exe|(?<![\w.-])wsl(\.exe)?(?![\w.-])|/mnt/c/)")
_NVSMI = re.compile(r"(?i)\bnvidia-smi")
_WMI_BROAD = re.compile(r"(?i)(Win32_PnPEntity|Win32_PnPSignedDriver|Get-PnpDevice\b(?![^|;&\n]*-InstanceId))")

_ADMIN_USE = re.compile(r"glab\.py\b[^|;&\n]*--as[=\s]+it-admin\b|GITLAB_ENV_FILE=\S*it-admin")
_TOKEN_READ = re.compile(
    r"\b(cat|less|more|head|tail|bat|xxd|od|strings|base64|cp|scp|rsync|grep|awk|sed|tee|type)\b"
    r"[^|;&\n]*it-admin\.token"
)
_DRAFT_TITLE = re.compile(
    r"^\s*(\[\s*(draft|wip)\s*\]|\(\s*(draft|wip)\s*\)|(draft|wip)\s*[:：]|(draft|wip)\s+-\s)",
    re.IGNORECASE,
)
_MERGE_API = {
    'glab': re.compile(r"merge_requests/[^/\s]+/merge(_when_pipeline_succeeds)?\b"),
    'gh': re.compile(r"repos/\S*pulls/\d+/merge\b"),
}

# Bundled policy data names the messaging rule and identifies its command family.
_MESSAGE_POLICY = json.loads(Path(__file__).with_name('message-prefix.json').read_text(encoding='utf-8'))
_MESSAGE_RULE = _MESSAGE_POLICY['rule']
_MESSAGE_COMMAND = re.compile(_MESSAGE_POLICY['command_pattern'])
_SHELL_QUOTED = re.compile(r"\$'(?:[^'\\]|\\.)*'|'[^']*'|\"(?:[^\"\\]|\\.)*\"", re.S)
_UNC_TWO = re.compile(r"""(?:^|[\s(（:：'"\x60])\\\\(?!\\)[0-9A-Za-z]""")
_LEGACY_PREFIX = re.escape(_MESSAGE_POLICY['legacy_prefix'])
_PREFIX_LINE = re.compile(rf"^(?:\[[^\[\]\r\n]{{1,80}}\]|{_LEGACY_PREFIX})[ \t]*\r?\n")
_IDENTITY = re.compile(r"[\w. -]{1,80}")

# reply-language-guard.py measures prose outside code, quotes, URLs and paths.
_CODE = re.compile(r"\x60\x60\x60.*?\x60\x60\x60|\x60[^\x60\n]*\x60", re.S)
_QUOTE = re.compile(r"^\s*>.*$", re.M)
_NOISE = re.compile(r"https?://\S+|[A-Za-z0-9_.~-]*/[A-Za-z0-9_./-]+|\b[A-Za-z0-9_-]+\.[a-z]{1,5}\b")
_CJK = re.compile(r"[一-鿿]")
_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")
_WANTS_ENGLISH = re.compile(r"(?i)(英文|英语|翻译|english|translate|in english)")

_FIELDS = {
    _MESSAGE_RULE: ({'command', 'text'}, {'claimed_prefix': str}),
    'gitlab_governance': ({'command'}, {}),
    'windows_host': ({'command'}, {}),
    'reply_language': ({'reply'}, {'requested_english': bool}),
}


def rule_name(arguments):
    if not isinstance(arguments, dict):
        raise ValueError('invalid guard arguments')
    rule = arguments.get('rule')
    if not isinstance(rule, str) or rule not in _FIELDS:
        raise ValueError('unknown guard rule')
    required, optional = _FIELDS[rule]
    if (arguments.keys() - {'rule'} - required - optional.keys()
            or any(not isinstance(arguments.get(key), str) or not arguments[key].strip() for key in required)
            or any(key in arguments and not isinstance(arguments[key], typ) for key, typ in optional.items())):
        raise ValueError('invalid guard arguments')
    return rule


def _parts(command):
    return _SEPARATOR.split(_HEREDOC.sub("", command))


def _without_assignments(words):
    while words and _ASSIGNMENT.match(words[0]):
        words.pop(0)
    return words


def _windows_blocked(parts):
    for part in parts:
        words = _without_assignments(part.split())
        if words and words[0].rsplit("/", 1)[-1] not in _MENTION_ONLY:
            if (_NVSMI.search(part) and _WINDOWS_CTX.search(part)) or _WMI_BROAD.search(part):
                return True
    return False


def _flag(words, *names):
    for i, word in enumerate(words):
        name, sep, value = word.partition('=')
        if name in names:
            if sep:
                return value
            if i + 1 < len(words):
                return words[i + 1]
    return ''


def _gitlab_blocked(command, parts):
    if _TOKEN_READ.search(command):
        return True
    for part in parts:
        try:
            words = _without_assignments(shlex.split(part, comments=True))
        except ValueError:
            continue
        if not words:
            continue
        cli = words[0].rsplit('/', 1)[-1]
        if cli not in _MERGE_API:
            continue
        sub = tuple(words[1:3])
        if sub in (('mr', 'merge'), ('mr', 'accept'), ('pr', 'merge')):
            return True
        if (words[1:2] == ['api'] and (_flag(words, '-X', '--method') or 'GET').upper() != 'GET'
                and any(_MERGE_API[cli].search(word) for word in words)):
            return True
        if cli == 'gh' and sub == ('pr', 'ready') and '--undo' in words:
            return True
        if sub in (('mr', 'create'), ('mr', 'update'), ('pr', 'create'), ('pr', 'edit')):
            draft = '--draft' in words or (cli == 'glab' and '--wip' in words)
            if draft or (sub == ('pr', 'create') and '-d' in words) or _DRAFT_TITLE.match(_flag(words, '--title', '-t')):
                return True
    return False


def _normalize_message(text, label):
    while match := _PREFIX_LINE.match(text):
        text = text[match.end():]
    if (not _IDENTITY.fullmatch(label) or not text.strip()
            or any(line.count('$') >= 2 or _UNC_TWO.search(line) for line in text.splitlines())):
        return {'verdict': 'deny'}
    return {'verdict': 'normalize', 'rendered_text': f'[{label}]\n{text}'}


def apply(rule, arguments, label, user_message):
    if rule == 'reply_language':
        prose = _NOISE.sub(" ", _QUOTE.sub(" ", _CODE.sub(" ", arguments['reply'])))
        cjk, latin = len(_CJK.findall(prose)), len(_LATIN_WORD.findall(prose))
        return {'verdict': 'deny' if latin >= 30 and cjk < latin and not _WANTS_ENGLISH.search(user_message) else 'allow'}

    command = arguments['command']
    parts = _parts(command)
    sends = bool(_MESSAGE_COMMAND.search(_SHELL_QUOTED.sub("''", _HEREDOC.sub("", command))))
    if sends != (rule == _MESSAGE_RULE) or _windows_blocked(parts) or _gitlab_blocked(command, parts):
        return {'verdict': 'deny'}
    if _ADMIN_USE.search(command):
        return {'verdict': 'decision'}
    if sends:
        return _normalize_message(arguments['text'], label)
    return {'verdict': 'allow'}
