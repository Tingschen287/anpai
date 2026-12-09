"""HTTP M3 operations against a real ledger; the host adapter records lifecycle calls."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from contracts.mock_service import validate
from core.api import LocalService
from core.backend import Backend, ledger
from core.gate import ActionGate, bind_gate
from core.intake import Intake
from test_service import frame, request, upgrade


PARAMETERS = {'type': 'object', 'properties': {'text': {'type': 'string'}},
              'required': ['text'], 'additionalProperties': False}
MANIFEST = {'id': 'fixture', 'name': 'Fixture', 'version': '1.0', 'activation': ['startup'],
            'events': ['fixture'], 'permissions': ['events.emit'], 'panels': [],
            'actions': [{'id': 'send', 'title': 'Send', 'parameters': PARAMETERS, 'effect': 'external'}],
            'subscriptions': []}


class Host:
    def __init__(self):
        self.connections = {'fixture': SimpleNamespace(manifest=MANIFEST)}

    def status(self, _):
        return {'state': 'stopped', 'reason': None}


class DecisionBodyTests(unittest.TestCase):
    """评审：参数名用插件写的说明，值按类型写成人话，一个都不漏。"""

    def test_parameter_names_and_values_read_as_people_read_them(self):
        from core.backend.m3_routes import _param_name, _param_value
        gate = SimpleNamespace(_filter=lambda value: value)
        self.assertEqual(_param_name(gate, 'count', {'type': 'integer'}), 'count')
        self.assertEqual(_param_name(gate, 'count', {'type': 'integer', 'description': '要写几条\n第二行'}),
                         '要写几条')
        self.assertEqual(_param_name(gate, 'count', {'type': 'integer', 'description': '一' * 21}),
                         '一' * 19 + '…')
        self.assertEqual(_param_value('原文\n第二行'), '原文\n第二行')
        self.assertEqual(_param_value(''), '（空）')
        self.assertEqual(_param_value(True), '是')
        self.assertEqual(_param_value(False), '否')
        self.assertEqual(_param_value(2), '2')
        self.assertEqual(_param_value(0.5), '0.5')


class ServiceM3(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.store = ledger(self.dir)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.store.register_plugin('fixture', 'a' * 64, enabled=False,
                                   declared_permissions=['events.emit'])
        self.backend = Backend(self.store, self.dir)
        self.backend.intake = Intake(self.store, self.dir)
        self.scheduled, self.synced = [], []
        self.backend.m3 = SimpleNamespace(host=Host(), schedule=self.scheduled.append,
                                          sync_plugin=self.synced.append, work=self.backend.m3.work,
                                          bindings=self.backend.m3.bindings)
        catalog = {('plugin', 'fixture', 'send'): {'effect': 'external', 'outcome': 'decision',
                                                    'parameters': PARAMETERS}}
        self.backend.action_gate = ActionGate(catalog)
        bind_gate(self.store, self.backend.action_gate)
        self.service = LocalService(self.dir, backend=self.backend, events=self.backend.events).start()
        self.addCleanup(self.service.close)

    def call(self, method, path, data=None, **kwargs):
        return request(self.service, method, path, data, **kwargs)[:2]

    def upload(self, text, key):
        code, ref = self.call('POST', '/v1/content', {'text': text, 'media_type': 'text/plain'},
                              headers={'Idempotency-Key': key})
        self.assertEqual(code, 201)
        return ref

    def send_event(self, ref, key='event-1', **values):
        body = {'source': 'fixture', 'sender_id': 'sender', 'dedupe_key': key, 'raw_ref': ref, **values}
        return self.call('POST', '/v1/events', body, headers={'Idempotency-Key': key})

    def test_event_commit_idempotency_content_authorization_and_pages(self):
        ref = self.upload('first synthetic text', 'content-1')
        code, first = self.send_event(ref)
        self.assertEqual(code, 201)
        validate({'$ref': '#/components/schemas/Event'}, first)
        self.assertEqual(self.send_event(ref), (201, first))
        self.assertEqual(self.scheduled, [first['id']])
        self.assertEqual(self.send_event(ref, sender_id='different')[0], 409)
        self.assertEqual(self.send_event({**ref, 'path': 'content/no.txt'}, 'bad')[0], 400)
        foreign = self.backend.intake.files.save('private content')
        self.store.put_content(foreign['sha256'], foreign['path'], 'somebody-else')
        self.assertEqual(self.send_event(foreign, 'foreign')[0], 403)
        second = self.send_event(self.upload('second', 'content-2'), 'event-2')[1]
        code, page = self.call('GET', '/v1/events?limit=1')
        self.assertEqual((code, page['items'][0]['id'], page['next_after']), (200, first['id'], 1))
        page2 = self.call('GET', '/v1/events?limit=1&after=1')[1]
        self.assertEqual(([e['id'] for e in page2['items']], page2['next_after']), ([second['id']], None))
        self.assertEqual(self.call('GET', '/v1/events', auth=False)[0], 401)
        self.assertEqual(self.call('GET', '/v1/events', headers={'Host': 'evil.invalid'})[0], 403)
        self.assertEqual(self.call('GET', '/v1/events', headers={'Origin': 'http://evil.invalid'})[0], 403)
        self.assertEqual(self.call('GET', '/v1/events', headers={'X-Anpai-Session': 'unknown'})[0], 403)

    def test_content_symlink_is_not_followed(self):
        ref = self.upload('one', 'upload')
        path = self.dir / ref['path']
        path.unlink()
        other = self.dir / 'other'
        other.write_text('one')
        path.symlink_to(other)
        self.assertEqual(self.send_event(ref)[0], 409)

    def test_event_updates_resume_from_ledger(self):
        first = self.send_event(self.upload('one', 'content'))[1]
        snapshot = self.call('GET', '/v1/snapshot')[1]
        self.assertEqual(snapshot['objects']['events'][0]['id'], first['id'])
        ws, code, _ = upgrade(self.service, 'epoch=%s&after=%d' %
                              (snapshot['epoch'], snapshot['high_watermark']))
        self.addCleanup(ws.close)
        self.assertEqual(code, 101)
        updated = self.store.set_event_processing(first['id'],
            {'stage': 'triaged', 'status': 'pending'},
            triage={'category': 'fixture', 'urgency': 'normal', 'summary': 'filtered'})
        stream = json.loads(frame(ws)[1])
        validate({'$ref': '#/components/schemas/StreamEvent'}, stream)
        self.assertEqual((stream['type'], stream['data']), ('event.received', updated))
        ws.close()
        page = self.call('GET', '/v1/stream/events?epoch=%s&after=%d' %
                         (snapshot['epoch'], snapshot['high_watermark']))[1]
        self.assertEqual(page['items'], [stream])
        self.assertEqual(self.call('GET', '/v1/stream/events?epoch=old&after=0')[0], 410)

    def test_limits_exposes_unrecorded_usage_as_contract_error(self):
        event = self.send_event(self.upload('one', 'usage-content'))[1]
        self.store.set_event_processing(event['id'],
            {'stage': 'routed', 'status': 'failed', 'reason': 'USAGE_UNRECORDED'})
        status, body = self.call('GET', '/v1/limits')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertIn('USAGE_UNRECORDED', body['error']['message'])
        validate({'$ref': '#/components/schemas/Error'}, body)
        self.store.set_event_processing(event['id'], {'stage': 'routed', 'status': 'recovered'})
        self.assertEqual(self.call('GET', '/v1/limits')[0], 200)

    def test_plugin_access_and_shadow_action(self):
        code, plugin = self.call('GET', '/v1/plugins/fixture')
        self.assertEqual((code, plugin['enabled'], plugin['runtime']['state']), (200, False, 'disconnected'))
        validate({'$ref': '#/components/schemas/Plugin'}, plugin)
        settings = {'enabled': True, 'grants': ['events.emit']}
        headers = {'If-Match': '"1"', 'Idempotency-Key': 'access'}
        code, enabled = self.call('PATCH', '/v1/plugins/fixture', settings, headers=headers)
        self.assertEqual((code, enabled['enabled'], enabled['revision']), (200, True, 2))
        self.assertEqual(self.call('PATCH', '/v1/plugins/fixture', settings, headers=headers), (200, enabled))
        self.assertEqual(self.synced, ['fixture'])
        status, conflict = self.call('PATCH', '/v1/plugins/fixture', settings,
                                     headers={'If-Match': '"2"', 'Idempotency-Key': 'access'})
        self.assertEqual((status, conflict['error']['code']), (409, 'IDEMPOTENCY_CONFLICT'))
        self.assertEqual(self.call('PATCH', '/v1/plugins/fixture', settings,
                                  headers={'If-Match': '"1"', 'Idempotency-Key': 'stale'})[0], 409)
        body = {'target': {'kind': 'plugin', 'plugin_id': 'fixture'}, 'action': 'send',
                'arguments': {'text': 'synthetic'}}
        code, action = self.call('POST', '/v1/plugins/fixture/actions/send', body,
                                 headers={'Idempotency-Key': 'action'})
        self.assertEqual((code, action['effect'], action['shadow'], action['executed'], action['status']),
                         (201, 'external', True, False, 'awaiting_decision'))
        validate({'$ref': '#/components/schemas/Action'}, action)
        self.assertEqual(self.call('GET', '/v1/actions/' + action['id']), (200, action))
        self.assertEqual(self.call('GET', '/v1/action-invocations')[1]['items'], [action])
        self.assertEqual(self.call('POST', '/v1/plugins/fixture/actions/other', body)[0], 400)
        self.assertEqual(self.call('PATCH', '/v1/plugins/fixture', {'enabled': False, 'grants': []},
                                   headers={'If-Match': '"2"', 'Idempotency-Key': 'disable'})[0], 200)
        self.assertEqual(self.call('POST', '/v1/plugins/fixture/actions/send', body,
                                   headers={'Idempotency-Key': 'action'}), (201, action))
        self.assertEqual(self.call('POST', '/v1/plugins/fixture/actions/send', body,
                                   headers={'Idempotency-Key': 'new-action'})[0], 403)
        self.assertEqual(self.call('GET', '/v1/limits')[1], {'items': [], 'next_after': None})

    def test_panel_remains_available_after_its_stream_event_is_pruned(self):
        panel = {'id': 'status', 'title': 'Status', 'slot': 'sidebar', 'kind': 'text', 'data': {}}
        connection = self.backend.m3.host.connections['fixture']
        connection.manifest = {**MANIFEST, 'panels': [panel]}
        self.store.stream_max_events = 1
        self.store.append_stream_event('panel.updated', {'plugin_id': 'fixture', 'panel': panel})
        self.store.append_stream_event('session.output', {'chunk': 'next'})
        self.assertEqual(self.call('GET', '/v1/plugins/fixture/panels/status'), (200, panel))


if __name__ == '__main__':
    unittest.main()
