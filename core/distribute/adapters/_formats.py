"""Formats shared by the Claude Code, Codex and Grok Build adapters.

A source is read as JSON (one MCP server, or one command hook) or as a skill with
YAML frontmatter. Targets are JSON objects merged key by key, or a TOML file that
gets one managed table between two comment markers; every byte outside what 安排
owns is kept, and a file that cannot be parsed is never written."""
import copy
import hashlib
import json
import re
import tomllib

from core.distribute import Corrupt

_LAYOUTS = [{'indent': indent, 'ensure_ascii': ascii_} for indent in (2, 4, '\t', None) for ascii_ in (False, True)]
_LAYOUTS += [{'separators': (',', ':')}, {'separators': (',', ':'), 'ensure_ascii': True}]
_BARE = re.compile(r'[A-Za-z0-9_-]+')
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
_HOOK_KEYS = ('id', 'event', 'matcher', 'command', 'type')


def _reject(name):
    raise ValueError(name)


def source(content):
    """The JSON object a distribution source must hold."""
    try:
        value = json.loads(content.decode('utf-8'), parse_constant=_reject)
    except (UnicodeDecodeError, ValueError):
        raise Corrupt('source is not a JSON object') from None
    if not isinstance(value, dict):
        raise Corrupt('source is not a JSON object')
    return value


def mcp_server(content):
    """(id, entry): the entry carries every field of the source but `id`."""
    item = source(content)
    ident = item.get('id')
    if not isinstance(ident, str) or not ident.strip() or not ident.isprintable():
        raise Corrupt('MCP server needs a printable id')
    if not any(isinstance(item.get(key), str) and item[key].strip() for key in ('command', 'url')):
        raise Corrupt('MCP server needs a command or a url')
    return ident, {key: value for key, value in item.items() if key != 'id'}


def hook_group(content):
    """(event, matcher group) for one command hook; other source fields join its handler."""
    item = source(content)
    event, matcher, command = item.get('event'), item.get('matcher'), item.get('command')
    if not (isinstance(event, str) and event.strip() and isinstance(command, str) and command.strip()):
        raise Corrupt('hook needs an event and a command')
    if 'type' in item and item['type'] != 'command':
        raise Corrupt('only command hooks are distributed')
    if matcher is not None and not isinstance(matcher, str):
        raise Corrupt('hook matcher must be a string')
    rest = {key: value for key, value in item.items() if key not in _HOOK_KEYS}
    group = {} if matcher is None else {'matcher': matcher}
    return event, {**group, 'hooks': [{'type': 'command', 'command': command, **rest}]}


def _slug(text):
    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')[:24]


def hook_file(content):
    """The file name of a hook: its `id` when given, else its event and matcher."""
    item = source(content)
    if 'id' in item:
        if not isinstance(item['id'], str) or not _NAME.fullmatch(item['id']):
            raise Corrupt('hook id must be a safe file name')
        return item['id']
    event, group = hook_group(content)
    name = '-'.join(part for part in map(_slug, (event, group.get('matcher') or 'all')) if part) or 'hook'
    if len(name) <= 48:
        return name
    return name[:39] + '-' + hashlib.sha256(name.encode()).hexdigest()[:8]


def skill_name(content):
    """The directory name of a skill: the top-level `name` of its YAML frontmatter."""
    try:
        lines = content.decode('utf-8').splitlines()
    except UnicodeDecodeError:
        raise Corrupt('skill is not UTF-8') from None
    if not lines or lines[0].strip() != '---':
        raise Corrupt('skill has no YAML frontmatter')
    fence = next((i for i in range(1, len(lines)) if lines[i].strip() in ('---', '...')), None)
    if fence is None:
        raise Corrupt('skill frontmatter is not closed')
    for line in lines[1:fence]:
        key, sep, value = line.partition(':')
        if sep and not line[:1].isspace() and key.strip() == 'name':
            name = value.strip()
            if len(name) > 1 and name[0] in '"\'' and name[-1] == name[0]:
                name = name[1:-1]
            if not _NAME.fullmatch(name):
                raise Corrupt('skill name must be one safe path component')
            return name
    raise Corrupt('skill frontmatter has no name')


def load(existing):
    """The JSON object in `existing`; absent or blank bytes are an empty object."""
    try:
        value = json.loads(existing.decode('utf-8'), parse_constant=_reject) if existing and existing.strip() else {}
    except (UnicodeDecodeError, ValueError):
        raise Corrupt('not a JSON object') from None
    if not isinstance(value, dict):
        raise Corrupt('JSON root is not an object')
    return value


def _json(data, layout, newline):
    text = json.dumps(data, allow_nan=False, **layout)
    return (text + '\n' if newline else text).encode('utf-8')


def dump(data, existing, previous):
    """`data` in the layout `existing` used for `previous`; 安排's own layout when none fits."""
    if not existing:
        return _json(data, _LAYOUTS[0], True)
    newline = existing.endswith(b'\n')
    for layout in _LAYOUTS:
        if _json(previous, layout, newline) == existing:
            return _json(data, layout, newline)
    return _json(data, _LAYOUTS[0], True)


def merged(existing, update):
    """Apply `update` to the JSON object in `existing`; the bytes change only with the object."""
    data = load(existing)
    previous = copy.deepcopy(data)
    update(data)
    return existing if data == previous else dump(data, existing, previous)


def _slot(data, keys, kind):
    """The container at `keys`, created empty when absent; another type there is corrupt."""
    for key in keys[:-1]:
        data = _child(data, key, dict)
    return _child(data, keys[-1], kind)


def _child(data, key, kind):
    value = data.setdefault(key, kind())
    if not isinstance(value, kind):
        raise Corrupt(f'"{key}" is not a {kind.__name__}')
    return value


class Skill:
    """A skill file written verbatim under `<root>/<name>/SKILL.md`."""

    def __init__(self, root):
        self.root = root

    def relative_path(self, content):
        return f'{self.root}/{skill_name(content)}/SKILL.md'

    def render(self, existing, content):
        return content


class McpJson:
    """One MCP server as `mcpServers.<id>` of a JSON file."""

    def __init__(self, path):
        self.path = path

    def relative_path(self, content):
        mcp_server(content)
        return self.path

    def render(self, existing, content):
        ident, entry = mcp_server(content)
        return merged(existing, lambda data: _slot(data, ['mcpServers'], dict).__setitem__(ident, entry))


class McpTable:
    """One MCP server as the managed `[mcp_servers.<id>]` table of a TOML file."""

    def __init__(self, path):
        self.path = path

    def relative_path(self, content):
        mcp_server(content)
        return self.path

    def render(self, existing, content):
        ident, entry = mcp_server(content)
        return table(existing, ('mcp_servers', ident), entry)


class Hooks:
    """One command hook group appended to `hooks.<event>` of a JSON hooks file."""

    def __init__(self, path):
        self.path = path

    def relative_path(self, content):
        hook_group(content)
        return self.path

    def render(self, existing, content):
        event, group = hook_group(content)

        def update(data):
            groups = _slot(data, ['hooks', event], list)
            if group not in groups:
                groups.append(group)
        return merged(existing, update)


class HookFile(Hooks):
    """One command hook group in its own file under `root`, named by `hook_file`.

    The file belongs to one guard id. Re-distributing that id replaces its previous
    command instead of appending a second group. Other matcher groups, events and
    top-level keys are preserved. If multiple matching groups or handlers make
    ownership ambiguous, refuse rather than deleting a user's hook."""

    def __init__(self, root):
        self.root = root

    def relative_path(self, content):
        return f'{self.root}/{hook_file(content)}.json'

    def render(self, existing, content):
        event, group = hook_group(content)

        def update(data):
            hooks = _slot(data, ['hooks'], dict)
            single_managed = set(data) == {'hooks'} and len(hooks) == 1
            def require_single_handler(item):
                handlers = item.get('hooks')
                if not isinstance(handlers, list) or len(handlers) != 1:
                    raise Corrupt('ambiguous hook group: expected one handler')

            if single_managed and event not in hooks:
                only = next(iter(hooks.values()))
                if isinstance(only, list) and len(only) == 1 and isinstance(only[0], dict):
                    require_single_handler(only[0])
                    hooks.clear()
            current = hooks.get(event, [])
            if not isinstance(current, list):
                raise Corrupt(f'"{event}" is not a list')
            if any(not isinstance(item, dict) for item in current):
                raise Corrupt(f'"{event}" must contain hook group objects')
            matches = [i for i, item in enumerate(current) if item.get('matcher') == group.get('matcher')]
            if len(matches) > 1:
                raise Corrupt('ambiguous hook groups: multiple matching groups')
            if matches:
                require_single_handler(current[matches[0]])
                kept = list(current)
                kept[matches[0]] = group
                hooks[event] = kept
            elif single_managed and len(current) == 1:
                require_single_handler(current[0])
                hooks[event] = [group]
            else:
                hooks[event] = [*current, group]

        return merged(existing, update)


def _key(text):
    return text if _BARE.fullmatch(text) else _string(text)


def _string(text):
    out = []
    for char in text:
        if char in '"\\':
            out.append('\\' + char)
        elif char == '\n':
            out.append('\\n')
        elif char == '\r':
            out.append('\\r')
        elif char == '\t':
            out.append('\\t')
        elif ord(char) < 0x20 or ord(char) == 0x7f:
            out.append(f'\\u{ord(char):04X}')
        else:
            out.append(char)
    return '"' + ''.join(out) + '"'


def _value(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, int):
        if not -2 ** 63 <= value < 2 ** 63:
            raise Corrupt('integer does not fit TOML')
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')):
            raise Corrupt('float is not finite')
        return repr(value)
    if isinstance(value, str):
        literal = value and "'" not in value and all(ord(c) >= 0x20 and ord(c) != 0x7f for c in value)
        return "'" + value + "'" if literal else _string(value)
    if isinstance(value, list):
        return '[' + ', '.join(_value(item) for item in value) + ']'
    if isinstance(value, dict):
        return '{ ' + ', '.join(_key(key) + ' = ' + _value(item) for key, item in value.items()) + ' }' if value else '{}'
    raise Corrupt(f'{type(value).__name__} cannot be written as TOML')


def _toml(data):
    try:
        return tomllib.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise Corrupt('not valid TOML') from None


def _reach(document, keys):
    """The value at `keys`, or None when the path stops short."""
    for key in keys:
        if not isinstance(document, dict) or key not in document:
            return None
        document = document[key]
    return document


def _after(existing):
    """Where a new block starts: after one blank line, whatever the file ends with."""
    if existing.endswith((b'\n\n', b'\r\n\r\n')):
        return existing
    return existing + (b'\n' if existing.endswith(b'\n') else b'\n\n')


def table(existing, keys, entry):
    """The TOML file `existing` holding the managed table `keys` with `entry`, other bytes kept.

    The table sits between two comment markers: appended to a file without them,
    replaced in place otherwise. The file must parse before and after, and the
    table may not also be defined outside the markers."""
    header = '.'.join(_key(part) for part in keys)
    start, end = (f'# {arrow} anpai-managed {header}（安排生成，勿手改） {arrow}'.encode() for arrow in ('>>>', '<<<'))
    rows = [start, f'[{header}]'.encode()]
    rows += [(_key(key) + ' = ' + _value(value)).encode('utf-8') for key, value in entry.items()]
    block = b'\n'.join([*rows, end]) + b'\n'
    if existing is None or not existing.strip():
        return block
    lines = existing.splitlines(keepends=True)
    bare = [line.rstrip(b'\r\n') for line in lines]
    begins = [i for i, line in enumerate(bare) if line == start]
    ends = [i for i, line in enumerate(bare) if line == end]
    if not begins and not ends:
        result, outside = _after(existing) + block, existing
    else:
        if len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
            raise Corrupt('managed table markers are missing, duplicated or out of order')
        outside = b''.join(lines[:begins[0]] + lines[ends[0] + 1:])
        result = b''.join(lines[:begins[0]]) + block + b''.join(lines[ends[0] + 1:])
    if _reach(_toml(outside), keys) is not None:
        raise Corrupt('table is also defined outside the managed block')
    if _reach(_toml(result), keys) != entry:
        raise Corrupt('managed table does not read back as written')
    return result
