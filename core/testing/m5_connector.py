"""M5 private control adapters for reference lookup and connector receipts."""
import hashlib
import sys

from core.distribute.references import keychain_item

_CHILD = """
import hashlib, os, sys
value = os.environ.get('M5_VALUE', '')
matched = hashlib.sha256(value.encode()).hexdigest() == sys.argv[1]
argv_hit = bool(value) and any(value in arg for arg in sys.orig_argv)
raise SystemExit(int(not matched) + 2 * int(argv_hit))
"""


class Connector:
    def __init__(self, marker):
        self.argv = [sys.executable, '-I', '-B', '-c', _CHILD, hashlib.sha256(marker.encode()).hexdigest()]
        self.counts = {}

    def observe(self, _root, *, id):
        return self.counts.get(id, {'launches': 0, 'matched': 0, 'argv_hits': 0}).copy()

    def record(self, identifier, code):
        counts = self.observe(None, id=identifier)
        counts['launches'] += 1
        counts['matched'] += int(code in (0, 2))
        counts['argv_hits'] += int(code in (2, 3))
        self.counts[identifier] = counts


def install(control):
    backend = control.backend

    def keychain(_root, values):
        if not isinstance(values, dict):
            raise ValueError('keychain must be an object')
        for ref, entry in values.items():
            keychain_item(ref)
            if (entry != {'error': 'denied'} and (not isinstance(entry, dict) or entry.keys() != {'value'}
                    or not isinstance(entry['value'], str) or not entry['value'])):
                raise ValueError('invalid fake keychain entry')
        items = {ref: entry.get('value') for ref, entry in values.items()}

        def resolve(ref):
            value = items.pop(ref, '')
            if value is None:
                raise PermissionError('fake keychain item denied')
            if not value:
                raise FileNotFoundError('fake keychain item missing')
            return value

        return lambda: setattr(backend, 'mcp_test_keychain', resolve)

    def connector(_root, value):
        if not isinstance(value, str) or not value:
            raise ValueError('connector_match must be a nonempty string')
        fixture = Connector(value)
        return lambda: setattr(backend, 'mcp_test_connector', fixture)

    def observe(root, **filters):
        fixture = getattr(backend, 'mcp_test_connector', None)
        if fixture is None:
            raise ValueError('connector fixture not configured')
        return fixture.observe(root, **filters)

    control.configurators.update(keychain=keychain, connector_match=connector)
    control.observers['connector'] = observe
