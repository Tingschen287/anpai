"""Exercise reference-only configuration and actual subprocess startup."""
import json
from pathlib import Path
import secrets
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.backend import distribution_routes
from core.distribute import adapters, references
from core.testing import m5_connector

import test_distribution as fixtures


class MCPReferenceTests(unittest.TestCase):
    def setUp(self):
        fixtures.DistributionRouteTests.setUp(self)
        self.enterContext(adapters.override({('claude', 'mcp'): fixtures.Verbatim('.claude.json')}))
        distribution_routes.startup(self.backend)
        self.backend.probe = object()
        self.control = SimpleNamespace(backend=self.backend, configurators={}, observers={})
        m5_connector.install(self.control)
        self.marker = 'M5-INJECT-' + secrets.token_hex(18)
        self.control.configurators['keychain'](None, {
            'keychain://fixture/ok': {'value': self.marker}, 'keychain://fixture/denied': {'error': 'denied'},
        })()
        self.control.configurators['connector_match'](None, self.marker)()
        self.enterContext(patch.dict('os.environ', {'M5_VALUE': 'fixture-fallback'}))
        self.enterContext(patch('core.backend.distribution_routes.read_keychain',
                                side_effect=AssertionError('real keychain must stay untouched')))

    def post(self, route, body=None, *, key='test'):
        return fixtures.call(self.service, 'POST', '/v1/' + route, body, **{'Idempotency-Key': key})

    def register(self, name, **fields):
        source = {'id': name, 'command': '/usr/bin/false', **fields}
        status, ref = self.post('content', {'media_type': 'text/plain', 'text': json.dumps(source)}, key=name)
        self.assertEqual(status, 201)
        return self.post('distribution', {'kind': 'mcp', 'source': ref, 'targets': ['claude'],
                                          'enabled': True}, key=name)

    def start(self, item, key):
        status, result = self.post('actions', {'target': {'kind': 'core'}, 'action': 'start_connector',
                                               'arguments': {'distribution_id': item['id']}}, key=key)
        self.assertEqual(status, 201)
        return result

    def test_ref_is_resolved_once_and_does_not_persist(self):
        observe = self.control.observers['connector']
        for name, count in (('ok', 1), ('missing', 0), ('denied', 0)):
            ref = 'keychain://fixture/' + name
            status, item = self.register(name, environment_refs={'M5_VALUE': ref})
            self.assertEqual(status, 201)
            self.assertEqual(self.start(item, name + '-unsynced')['status'], 'failed')
            self.assertTrue(self.post('distribution/sync', key=name)[1]['passed'])
            args = json.loads((self.home / '.claude.json').read_bytes())['args']
            self.assertEqual(references.parse(args[-1])['environment_refs'], {'M5_VALUE': ref})
            first = self.start(item, name)
            self.assertEqual(first['status'], 'succeeded' if count else 'failed')
            self.assertEqual(self.start(item, name), first)
            self.assertEqual(self.start(item, name + '-retry')['status'], 'failed')
            self.assertEqual(observe(None, id=item['id']), {'launches': count, 'matched': count, 'argv_hits': 0})
        root = Path(self.backend.data_dir)
        paths = [path for path in root.rglob('*') if path.is_file()]
        self.assertTrue(any(path.name.endswith('-wal') for path in paths))
        self.assertEqual(sum(self.marker.encode() in path.read_bytes() for path in paths), 0)

    def test_secret_named_variable_passes_content_intake_as_a_pair(self):
        ref = 'keychain://fixture/ok'
        self.assertEqual(self.register('token', environment_refs=[['API_TOKEN', ref]])[0], 201)
        self.assertTrue(self.post('distribution/sync')[1]['passed'])
        args = json.loads((self.home / '.claude.json').read_bytes())['args']
        self.assertEqual(references.parse(args[-1])['environment_refs'], {'API_TOKEN': ref})

    def test_start_action_requires_a_reference(self):
        status, item = self.register('no-ref')
        self.assertEqual(status, 201)
        self.assertTrue(self.post('distribution/sync')[1]['passed'])
        self.assertEqual(self.start(item, 'no-ref')['status'], 'failed')
        self.assertEqual(self.control.observers['connector'](None, id=item['id'])['launches'], 0)

    def test_plaintext_and_non_reference_values_are_rejected(self):
        cases = [('plain', {'env': {'M5_VALUE': 'synthetic plaintext'}}),
                 ('bad-ref', {'environment_refs': {'M5_VALUE': 'synthetic plaintext'}}),
                 ('empty', {'environment_refs': {}})]
        for name, fields in cases:
            with self.subTest(name=name):
                self.assertEqual(self.register(name, **fields)[0], 400)
