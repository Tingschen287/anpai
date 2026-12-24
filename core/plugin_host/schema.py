"""Small standard-library validator for the checked-in plugin contracts."""
from datetime import datetime
import json
import math
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / 'contracts'
MANIFEST = json.loads((ROOT / 'plugin-manifest.schema.json').read_text())
RPC = json.loads((ROOT / 'plugin-rpc.schema.json').read_text())
TYPES = {'object': dict, 'array': list, 'string': str, 'integer': int,
         'number': (int, float), 'boolean': bool, 'null': type(None)}


def valid(s, v, root=RPC):
    if '$ref' in s:
        target = root
        for part in s['$ref'][2:].split('/'):
            target = target[part]
        return valid(target, v, root)
    if 'type' in s:
        kinds = s['type'] if isinstance(s['type'], list) else [s['type']]
        if not any(type(v) in (TYPES[k] if isinstance(TYPES[k], tuple) else (TYPES[k],)) for k in kinds):
            return False
    if isinstance(v, float) and not math.isfinite(v):
        return False
    if 'const' in s and (type(v) is not type(s['const']) or v != s['const']):
        return False
    if 'enum' in s and not any(type(v) is type(e) and v == e for e in s['enum']):
        return False
    if isinstance(v, str) and (not s.get('minLength', 0) <= len(v) <= s.get('maxLength', len(v))
                               or not re.search(s.get('pattern', ''), v)):
        return False
    if isinstance(v, str) and s.get('format') == 'date-time':
        if v != v.strip():
            return False
        try:
            datetime.fromisoformat(v)
        except ValueError:
            return False
    if type(v) in (int, float) and not s.get('minimum', v) <= v <= s.get('maximum', v):
        return False
    if isinstance(v, list):
        if not s.get('minItems', 0) <= len(v) <= s.get('maxItems', len(v)):
            return False
        if not all(valid(s.get('items', {}), x, root) for x in v):
            return False
        if s.get('uniqueItems') and len({json.dumps(x, sort_keys=True) for x in v}) != len(v):
            return False
    if isinstance(v, dict):
        props, extra = s.get('properties', {}), s.get('additionalProperties', {})
        if not set(s.get('required', [])) <= v.keys() or len(v) < s.get('minProperties', 0):
            return False
        for k, x in v.items():
            if not valid(s.get('propertyNames', {}), k, root):
                return False
            if k not in props and extra is False:
                return False
            if not valid(props.get(k, extra if isinstance(extra, dict) else {}), x, root):
                return False
    return (all(valid(x, v, root) for x in s.get('allOf', []))
            and ('anyOf' not in s or any(valid(x, v, root) for x in s['anyOf']))
            and ('oneOf' not in s or sum(valid(x, v, root) for x in s['oneOf']) == 1)
            and ('if' not in s or valid(s.get('then' if valid(s['if'], v, root) else 'else', {}), v, root)))


def validate_manifest(value):
    if not valid(MANIFEST, value, MANIFEST):
        if isinstance(value, dict):
            for key in MANIFEST['required']:
                if key not in value:
                    raise ValueError('missing manifest field: ' + key)
                if not valid(MANIFEST['properties'][key], value[key], MANIFEST):
                    raise ValueError('invalid manifest field: ' + key)
        raise ValueError('manifest schema violation')
    for field in ('panels', 'actions'):
        ids = [x['id'] for x in value[field]]
        if len(set(ids)) != len(ids):
            raise ValueError('duplicate ' + field + ' id')
    for action in value['actions']:
        s = action['parameters']
        if not set(s['required']) <= s['properties'].keys():
            raise ValueError('action required is not a property')
        for p in s['properties'].values():
            if not all(valid({'type': p['type']}, e) for e in p.get('enum', [])):
                raise ValueError('action enum type mismatch')
    return value


def loads(raw):
    def pairs(items):
        result = {}
        for k, v in items:
            if k in result:
                raise ValueError('duplicate JSON key')
            result[k] = v
        return result
    return json.loads(raw, object_pairs_hook=pairs,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite JSON')))
