"""Local MCP source. Use pairs such as [["API_TOKEN", "keychain://service/account"]]
for names the generic content intake treats as credential fields.
"""
import json
from pathlib import Path
import re
import sys

_REFERENCE = re.compile(r'keychain://([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)')
_ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_SERVER_ID = re.compile(r'[A-Za-z0-9_-]+')


def keychain_item(reference):
    match = _REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
    if match is None:
        raise ValueError('expected keychain://service/account')
    return match.groups()


def parse(content):
    def fields(pairs):
        item = dict(pairs)
        if len(item) != len(pairs):
            raise ValueError('duplicate MCP field')
        return item

    item = json.loads(content, object_pairs_hook=fields)
    if (not isinstance(item, dict) or item.keys() - {'id', 'command', 'args', 'environment_refs'}
            or not isinstance(item.get('id'), str) or not _SERVER_ID.fullmatch(item['id'])
            or not isinstance(item.get('command'), str) or not item['command'].strip()
            or not isinstance(item.get('args', []), list)):
        raise ValueError('invalid local MCP configuration')
    if not all(isinstance(arg, str) and '\0' not in arg
               for arg in [item['command'], *item.get('args', [])]):
        raise ValueError('invalid MCP command or arguments')
    refs = item.get('environment_refs', {})
    if isinstance(refs, list):
        if not all(isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str) for pair in refs):
            raise ValueError('invalid MCP environment reference pair')
        refs = item['environment_refs'] = fields(refs)
    if not isinstance(refs, dict) or ('environment_refs' in item and not refs):
        raise ValueError('invalid MCP environment references')
    for name, reference in refs.items():
        if not _ENV_NAME.fullmatch(name):
            raise ValueError('invalid MCP environment name')
        keychain_item(reference)
    return item


def native_source(content):
    item = parse(content)
    if 'environment_refs' not in item:
        return content.encode() if isinstance(content, str) else content
    # Every stdio adapter already knows how to encode a command and arguments.
    # The CLI starts the wrapper, which resolves references before exec.
    launcher = Path(__file__).resolve().parents[1] / 'connectors' / '_mcp_launch.py'
    return json.dumps({'id': item['id'], 'command': sys.executable,
                       'args': ['-I', '-B', str(launcher), json.dumps(item, sort_keys=True)]},
                      separators=(',', ':')).encode()
