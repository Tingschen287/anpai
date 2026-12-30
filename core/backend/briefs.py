"""Load the registered brief for the exact Bot version used by a turn."""
import hashlib
import os
import re
import stat
import unicodedata
from contextlib import ExitStack
from pathlib import Path

from core.api import APIError
from core.store.sqlite import SUPERVISOR_TYPES

from .events import rows
from .redact import redact
from .registry import SCHEMAS

MAX_BRIEF = 128 * 1024
RELATIVE_PATH = SCHEMAS['Ref']['properties']['path']['pattern']


def valid_path(value):
    return isinstance(value, str) and bool(re.fullmatch(RELATIVE_PATH, value)) and '\x00' not in value


def workspace(backend, cli=None):
    driver = backend.connectors.get(cli)
    root = getattr(driver, 'workspace', None)
    if root is None:
        root = next((item.workspace for item in backend.connectors.values()
                     if getattr(item, 'workspace', None) is not None), backend.data_dir.parent / 'workspace')
    return Path(root).resolve()


def _read(backend, brief, cli, *, missing_ok=False, label=''):
    try:
        if not valid_path(brief):
            raise ValueError
        root = workspace(backend, cli)
        path = (root / brief).resolve(strict=True)
        if path == root or not path.is_relative_to(root):
            raise ValueError
        # Open relative to pinned directories so a renamed parent cannot move
        # the read outside the workspace between resolve() and open().
        parent_parts, filename = path.relative_to(root).parts[:-1], path.name
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as handles:
            directory = os.open(root, directory_flags)
            handles.callback(os.close, directory)
            for part in parent_parts:
                directory = os.open(part, directory_flags, dir_fd=directory)
                handles.callback(os.close, directory)
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            source = handles.enter_context(os.fdopen(fd, 'rb'))
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError
            data = source.read(MAX_BRIEF + 1)
        text = data.decode('utf-8')
        if len(data) > MAX_BRIEF or not text.strip():
            raise ValueError
        return text, hashlib.sha256(data).hexdigest()
    except FileNotFoundError:
        if missing_ok:
            return None
    except (OSError, ValueError, RuntimeError):
        pass
    raise APIError(409, 'CONFLICT', f'岗位说明不可读{label}。请在 Bot 设置中登记工作区内的 UTF-8 文件。')


def pin_if_readable(backend, bot):
    definition = bot['definition']
    try:
        content = _read(backend, definition['brief'], definition['executors'][0]['cli'], missing_ok=True)
    except APIError as exc:
        raise APIError(400, 'INVALID_REQUEST', exc.message) from None
    # A legacy definition can point to a file that will be created later.
    # The first actual launch still requires a readable file.
    if content is not None:
        backend.dispatch_ledger.verify_brief(bot['id'], bot['version'], content[1])


def _safe_text(value):
    # Check before stripping so leading and trailing controls cannot disappear.
    if not isinstance(value, str) or not value.isprintable():
        return ''
    if any(unicodedata.category(ch) in ('Cc', 'Cf') for ch in value):
        return ''
    return value.strip()


def _label_part(value, secrets, limit):
    masked = redact(value, secrets=secrets, historical=True)
    return masked if len(masked) <= limit else masked[:limit - 1] + '…'


def registered(backend, bot, definition, version, cli):
    name = ''
    for candidate in (definition.get('name'), bot.get('name'), bot.get('id')):
        value = _safe_text(candidate)
        if value and '/' not in value and '\\' not in value:
            name = value
            break
    brief = definition.get('brief')
    brief_path = _safe_text(brief)
    if not valid_path(brief) or not valid_path(brief_path) or '\\' in brief_path:
        brief_path = ''
    secrets = backend.intake.files.secrets
    parts = (_label_part(name, secrets, 80), _label_part(brief_path, secrets, 160))
    details = '：'.join(filter(None, parts))
    label = f'（{details}）' if details else ''
    text, digest = _read(backend, brief, cli, label=label)
    if not backend.dispatch_ledger.verify_brief(bot['id'], version, digest):
        raise APIError(409, 'CONFLICT', f'岗位说明摘要已变更{label}。请保存新 Bot 版本后重试。')
    filtered = redact(text, secrets=secrets)
    return f'岗位说明 · Bot v{version} · SHA-256 {digest}\n{filtered}\n\n'


def supervisor_input(backend, session, text, *, memory_id=None):
    if session['origin'] == 'event':
        return text
    if memory_id is not None:
        from core.memory.read import session_context
        text = session_context(backend, session, text, memory_id)
    if rows(backend.store,
            'SELECT 1 FROM session_turns t JOIN session_input_resources turn_resource '
            'ON turn_resource.session_id=t.session_id JOIN session_input_resources current_resource '
            'ON current_resource.resource_id=turn_resource.resource_id WHERE current_resource.session_id=? LIMIT 1',
            session['id']):
        return text
    bot = backend.store.get_bot(session['bot_id'])
    definition = backend.store._session_bot_definition(session, bot)
    if (definition.get('type') in SUPERVISOR_TYPES or
            (not definition and bot['definition'].get('type') in SUPERVISOR_TYPES)):
        text = registered(backend, bot, definition, session['bot_version'], session['cli']) + text
    return text
