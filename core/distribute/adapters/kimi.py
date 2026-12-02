"""Kimi Code skills, MCP servers, managed rules and PreToolUse hooks."""
from hashlib import sha256
import json
import re
import tomllib

from core.distribute import Corrupt

from . import RuleAdapter


def json_object(data):
    try:
        value = json.loads(data)
    except (UnicodeError, ValueError):
        raise Corrupt('invalid JSON') from None
    if not isinstance(value, dict):
        raise Corrupt('JSON root must be an object')
    return value


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()


def mcp_source(content):
    source = json_object(content)
    identifier, command, args = source.get('id'), source.get('command'), source.get('args', [])
    if (not isinstance(identifier, str) or not identifier.strip() or not isinstance(command, str)
            or not command or not isinstance(args, list) or not all(isinstance(arg, str) for arg in args)):
        raise Corrupt('MCP requires an id, command and string args')
    return source


def guard_source(content):
    source = json_object(content)
    if (source.get('event') != 'PreToolUse'
            or any(not isinstance(source.get(key), str) or not source[key] for key in ('matcher', 'command'))):
        raise Corrupt('guard requires PreToolUse, matcher and command')
    return source


class Skill:
    """Resolve the skill name from the top-level YAML frontmatter."""

    NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}')

    def __init__(self, directory):
        self.directory = directory

    def relative_path(self, content):
        lines = content.decode('utf-8').splitlines()
        if not lines or lines[0] != '---':
            raise Corrupt('skill requires YAML frontmatter')
        end = next((i for i, line in enumerate(lines[1:], 1) if line in ('---', '...')), None)
        if end is None:
            raise Corrupt('skill frontmatter is not closed')
        names = [line.partition(':')[2].strip() for line in lines[1:end] if line.startswith('name:')]
        if len(names) != 1:
            raise Corrupt('skill frontmatter requires one name')
        name = names[0]
        if len(name) > 1 and name[0] in ("'", '"') and name[-1] == name[0]:
            name = name[1:-1]
        if not self.NAME.fullmatch(name):
            raise Corrupt('skill name must be a safe path component')
        return f'{self.directory}/{name}/SKILL.md'

    def render(self, existing, content):
        return content


class McpJson:
    """Merge one MCP server into a managed key of a JSON configuration."""

    def __init__(self, path, key='mcpServers'):
        self.path, self.key = path, key

    def relative_path(self, content):
        return self.path

    def render(self, existing, content):
        source = mcp_source(content)
        identifier = source.pop('id')
        document = {} if existing is None else json_object(existing)
        servers = document.setdefault(self.key, {})
        if not isinstance(servers, dict):
            raise Corrupt(f'{self.key} must be an object')
        servers[identifier] = self.server_entry(source)
        return json_bytes(document)

    def server_entry(self, source):
        return source


class Guard:
    def relative_path(self, content):
        return '.kimi-code/config.toml'

    def render(self, existing, content):
        source = guard_source(content)
        key = sha256(source['matcher'].encode()).hexdigest()
        start = f'# >>> anpai-m5-guard {key}'.encode()
        end = f'# <<< anpai-m5-guard {key}'.encode()
        fields = ('event', 'matcher', 'command')
        values = {field: source[field] for field in fields}
        rows = [start, b'[[hooks]]']
        for field, value in values.items():
            literal = json.dumps(value, ensure_ascii=False).replace(chr(127), r'\u007f')
            rows.append(f'{field} = {literal}'.encode())
        block = b'\n'.join([*rows, end]) + b'\n'

        existing = existing or b''
        existing_hooks = self._parse(existing)
        lines = existing.splitlines(keepends=True)
        bare = [line.rstrip(b'\r\n') for line in lines]
        starts = [i for i, line in enumerate(bare) if line == start]
        ends = [i for i, line in enumerate(bare) if line == end]
        if starts or ends:
            if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
                raise Corrupt('invalid managed hook markers')
            prefix = b''.join(lines[:starts[0]])
            suffix = b''.join(lines[ends[0] + 1:])
            old_hooks = self._parse(b''.join(lines[starts[0]:ends[0] + 1]))
            if len(old_hooks) != 1 or old_hooks[0].get('matcher') != source['matcher']:
                raise Corrupt('managed hook does not match its marker')
            index = len(self._parse(prefix))
            expected = [*existing_hooks[:index], values, *existing_hooks[index + 1:]]
        else:
            separator = b'\n' if existing.endswith(b'\n') else b'\n\n'
            prefix = existing + separator if existing else b''
            suffix = b''
            expected = [*existing_hooks, values]
        rendered = prefix + block + suffix
        if self._parse(rendered) != expected:
            raise Corrupt('managed hook does not read back as written')
        return rendered

    @staticmethod
    def _parse(data):
        try:
            document = tomllib.loads(data.decode())
        except (UnicodeError, tomllib.TOMLDecodeError):
            raise Corrupt('invalid Kimi Code TOML') from None
        hooks = document.get('hooks', [])
        if not isinstance(hooks, list) or not all(isinstance(hook, dict) for hook in hooks):
            raise Corrupt('Kimi Code hooks must be an array of tables')
        return hooks


ADAPTERS = {
    'skill': Skill('.kimi-code/skills'),
    'mcp': McpJson('.kimi-code/mcp.json'),
    'rule': RuleAdapter('.kimi-code/AGENTS.md'),
    'guard': Guard(),
}
