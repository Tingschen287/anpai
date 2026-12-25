import base64
import copy
import hashlib
import html
import http.client
import json
import socket
import sqlite3
import sys
import threading
import unittest
from pathlib import Path
from urllib.parse import urlsplit
from http.server import ThreadingHTTPServer
from jsonschema import Draft202012Validator, ValidationError, FormatChecker
from openapi_spec_validator import validate_spec
from contracts.mock_service import Handler, API, FIXTURES, validate

ROOT = Path(__file__).parent
STOP_REF = json.dumps({'path':'evidence/stop.json','sha256':'a'*64})

def read(name):
    return json.loads((ROOT / name).read_text())

def database():
    db = sqlite3.connect(':memory:')
    db.executescript((ROOT / 'store.sql').read_text())
    for sql in read('sql.fixtures.json')['setup']:
        db.execute(sql)
    return db

class SchemaTests(unittest.TestCase):
    def test_openapi_document(self):
        validate_spec(API)

    def test_all_schemas_compile(self):
        for name, schema in API['components']['schemas'].items():
            with self.subTest(name=name):
                Draft202012Validator.check_schema(schema)

    def test_http_fixture_coverage(self):
        expected = {(m, p) for p, ops in API['paths'].items() for m in ops if p != '/v1/stream'}
        self.assertEqual(expected, {(f['method'], f['path']) for f in FIXTURES})

    def test_fixture_semantics(self):
        patch = next(f for f in FIXTURES if f['method']=='patch')
        self.assertEqual(patch['request']['state'],patch['response']['state'])
        rpc = read('plugin.fixtures.json')['positive']
        requests = {v['id']:v['method'] for v in rpc if 'method' in v}
        expected = {'initialize':{'protocol_version','capabilities'},'action.invoke':{'output_ref'},'event.emit':{'accepted'},'task.project':{'projection','reason'}}
        expected['dispatch.advise'] = {'request_id', 'policy_version', 'decision', 'pause_reason',
                                       'ranked', 'unregistered_models', 'cooldowns', 'rework_notice', 'warnings'}
        for value in rpc:
            if 'result' in value:
                self.assertEqual(set(value['result']),expected[requests[value['id']]])
        self.assertNotEqual({'accepted'},expected['initialize'])

    def test_handshake_parameters(self):
        params=API['paths']['/v1/stream']['get']['parameters']
        schema={'type':'object','properties':{p['name']:p['schema'] for p in params},'required':[p['name'] for p in params if p.get('required')],'additionalProperties':False}
        for value in read('handshake.fixtures.json')['positive']:
            validate(schema,value)
        for value in read('handshake.fixtures.json')['negative']:
            with self.assertRaises(ValidationError):validate(schema,value)

    def test_all_six_panels(self):
        for value in read('panel.fixtures.json')['positive']:
            validate({'$ref':'#/components/schemas/Panel'},value)
        for value in read('panel.fixtures.json')['negative']:
            with self.assertRaises(ValidationError):validate({'$ref':'#/components/schemas/Panel'},value)

    def test_error_codes(self):
        for op in [o for p,ops in API['paths'].items() if p != '/v1/stream' for o in ops.values()]:
            for status in ('400','401','403','404','409','410','422','429','501'):
                self.assertEqual(op['responses'][status]['content']['application/json']['schema']['$ref'], '#/components/schemas/Error')

    def test_memory_origin_annotations_are_optional_and_paired(self):
        base = next(f for f in FIXTURES if f['method'] == 'get' and f['path'] == '/v1/memory')['response']['items'][0]
        schema = {'$ref': '#/components/schemas/Memory'}
        pending = base | {'origin_status': 'pending_review', 'origin_reason': 'synthetic reason'}
        validate(schema, base)
        validate(schema, pending)
        for bad in (base | {'origin_status': 'pending_review'}, base | {'origin_reason': 'synthetic reason'},
                    pending | {'origin_reason': ''}, pending | {'origin_status': 'verified'},
                    pending | {'origin_reason': None}, pending | {'origin_status': None}):
            with self.subTest(value=bad), self.assertRaises(ValidationError):
                validate(schema, bad)

    def test_session_message_turn_id_is_optional(self):
        legacy = next(f for f in FIXTURES if f['method'] == 'get' and f['path'] == '/v1/sessions/{id}/messages')['response']['items'][0]
        for value in (legacy, legacy | {'turn_id': 'turn-1'}):
            validate({'$ref': '#/components/schemas/SessionMessage'}, value)
        for bad in ('', 1, None):
            with self.assertRaises(ValidationError):
                validate({'$ref': '#/components/schemas/SessionMessage'}, legacy | {'turn_id': bad})

    def test_turn_timing_http_and_ws_forms(self):
        fixture = next(f for f in FIXTURES if f['path'] == '/v1/sessions/{id}/turns/{turn_id}')
        schema = API['paths'][fixture['path']]['get']['responses']['200']['content']['application/json']['schema']
        for value in (fixture['response'], *fixture['additional_responses']):
            validate(schema, value)
        done = fixture['additional_responses'][0]
        for fields in ({'duration_ms': -1}, {'duration_ms': True}, {'duration_ms': 2**63},
                       {'duration_source': 'tool'}, {'ended_at': 'now'}, {'state': 'running'},
                       {'state': 'cancel_pending'}, {'state': 'unknown'}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                validate(schema, done | fields)

        ws = Draft202012Validator(read('ws.schema.json'), format_checker=FormatChecker())
        events = read('ws.fixtures.json')['positive']
        timed = next(e for e in events if 'duration_ms' in e['data'])
        stopped = next(e for e in events if 'interrupted_turn' in e['data'])
        ws.validate(timed)
        ws.validate(stopped)
        interrupted = stopped['data']['interrupted_turn']
        self.assertEqual((interrupted['session_id'], interrupted['duration_ms']), (stopped['data']['id'], 70000))
        with self.assertRaises(ValidationError):
            ws.validate(stopped | {'data': stopped['data'] | {'interrupted_turn': interrupted | {'state': 'succeeded'}}})
        data = timed['data']
        self.assertEqual((data['session_id'], data['turn_id']), (done['session_id'], done['id']))
        for name in ('ended_at', 'duration_ms', 'duration_source'):
            self.assertEqual(data[name], done[name])
        for fields in ({'late': True}, {'kind': 'tool_call'}, {'kind': 'tool_result'},
                       {'duration_ms': False}, {'duration_source': 'caller'}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                ws.validate(timed | {'data': data | fields})

    def test_session_images_are_optional_and_ordered(self):
        schema = {'$ref': '#/components/schemas/SessionMessage'}
        legacy = next(f for f in FIXTURES if f['method'] == 'get' and f['path'] == '/v1/sessions/{id}/messages')['response']['items'][0]
        validate(schema, legacy)  # the old text-only shape is unchanged
        info = next(f for f in FIXTURES if f['path'] == '/v1/sessions/{id}/images/{upload_id}/complete')['response']['image']
        ref = {'id': info['id'], 'sha256': info['sha256']}
        validate(schema, legacy | {'message': legacy['message'] | {'images': [ref, ref | {'id': 'd' * 32}]}})
        for bad in ({'images': []}, {'images': [info]}, {'images': [ref] * 5}, {'images': [ref | {'id': 'IMAGE'}]},
                    {'images': [ref | {'sha256': 'abc'}]}, {'images': ref}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                validate(schema, legacy | {'message': legacy['message'] | bad})

    def test_image_send_needs_text_or_images_and_old_shapes_stay_valid(self):
        op = API['paths']['/v1/sessions/{id}/messages']['post']
        schema = op['requestBody']['content']['application/json']['schema']
        text = next(f for f in FIXTURES if f['method'] == 'post' and f['path'] == '/v1/sessions/{id}/messages')['request']
        info = next(f for f in FIXTURES if f['path'] == '/v1/sessions/{id}/images/{upload_id}/complete')['response']['image']
        images = [{'id': info['id'], 'sha256': info['sha256']}]
        bare = {key: value for key, value in text.items() if key != 'body_ref'}
        validate(schema, text)  # what an old client sends
        validate(schema, text | {'images': images})  # text and pictures
        validate(schema, bare | {'images': images})  # pictures only
        for bad in (bare, text | {'images': []}, text | {'images': images * 5}, text | {'images': [{'id': info['id']}]},
                    text | {'images': images, 'path': '/tmp/a.png'}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                validate(schema, bad)
        # An old service keeps its old schema: body_ref required and no images property.
        old = copy.deepcopy(API['components'])
        old['schemas']['MessageInput']['required'] = ['mid', 'thread', 'to', 'kind', 'body_ref']
        old['schemas']['MessageInput'].pop('anyOf')
        old['schemas']['MessageInput']['properties'].pop('images')
        before = Draft202012Validator({'$ref': '#/components/schemas/MessageInput', 'components': old}, format_checker=FormatChecker())
        before.validate(text)
        for bad in (bare | {'images': images}, text | {'images': images}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                before.validate(bad)

    def test_image_capability_states_have_displayable_reasons(self):
        schema = API['paths']['/v1/sessions/{id}/images/capability']['get']['responses']['200']['content']['application/json']['schema']
        base = next(f['response'] for f in FIXTURES if f['path'] == '/v1/sessions/{id}/images/capability')
        validate(schema, base)
        for state in ('unavailable', 'text_only'):
            validate(schema, base | {'state': state})
        available = base | {'state': 'available', 'reason': None, 'max_images': 2}
        validate(schema, available)
        for bad in (base | {'state': 'available'}, available | {'max_images': 0}, available | {'reason': 'ok'}, base | {'max_images': 1},
                    base | {'reason': ''}, base | {'reason': None}, base | {'binding': base['binding'] | {'launch': 'restart'}},
                    base | {'batch': 'partial'}, base | {'formats': ['image/gif']}, base | {'state': 'ready'}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                validate(schema, bad)

    def test_image_upload_bounds_and_feature_negotiation(self):
        put = API['paths']['/v1/sessions/{id}/images/{upload_id}/chunks/{index}']['put']
        chunk = put['requestBody']['content']['application/json']['schema']
        limit = base64.b64encode(b'\x00' * 524288).decode('ascii')
        validate(chunk, {'data': limit})
        self.assertLess(len(json.dumps({'data': limit}).encode('utf-8')), 1024 * 1024)  # Base64 plus JSON stays under the body limit
        with self.assertRaises(ValidationError):
            validate(chunk, {'data': limit + 'A'})  # one byte over the chunk limit
        self.assertEqual([p['name'] for p in put['parameters'] if p.get('required')], ['id', 'upload_id', 'index', 'Idempotency-Key'])
        start = API['paths']['/v1/sessions/{id}/images']['post']
        size = start['requestBody']['content']['application/json']['schema']
        validate(size, {'media_type': 'image/jpeg', 'total_bytes': 4194304})
        for bad in ({'media_type': 'image/jpeg', 'total_bytes': 4194305}, {'media_type': 'image/jpeg', 'total_bytes': 0},
                    {'media_type': 'image/gif', 'total_bytes': 10}, {'media_type': 'image/jpeg', 'total_bytes': 10, 'name': 'a.jpg'}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                validate(size, bad)
        for path in ('/v1/sessions/{id}/messages', '/v1/sessions/{id}/turns/{turn_id}'):
            feature = [p for p in API['paths'][path]['get']['parameters'] if p['name'] == 'X-Anpai-Features']
            self.assertEqual([(p['in'], p.get('required', False)) for p in feature], [('header', False)], path)
        turn = API['paths']['/v1/sessions/{id}/turns/{turn_id}']['get']['responses']['200']['content']['application/json']['schema']
        fixture = next(f for f in FIXTURES if f['path'] == '/v1/sessions/{id}/turns/{turn_id}')
        validate(turn, fixture['additional_responses'][0] | {'delivery': {'state': 'rejected', 'reason': '这个执行器现在不能接收图片'}})
        for bad in ({'state': 'sent'}, {}, {'state': 'pending', 'reason': 'r' * 257}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                validate(turn, fixture['additional_responses'][0] | {'delivery': bad})

    def test_image_errors_are_distinct_from_legacy_codes(self):
        schema = {'$ref': '#/components/schemas/Error'}
        documented = (ROOT / 'README.md').read_text(encoding='utf-8')
        for code, status in (('IMAGE_REJECTED', '400'), ('IMAGE_CAPABILITY_CHANGED', '409')):
            validate(schema, {'error': {'code': code, 'message': 'fixture', 'request_id': 'fixture'}})
            self.assertRegex(documented, rf'\|{status}\|[^\n]*\b{code}\b')
        with self.assertRaises(ValidationError):
            validate(schema, {'error': {'code': 'IMAGE_UNSUPPORTED', 'message': 'fixture', 'request_id': 'fixture'}})

    def test_ws_image_turn_delivery_is_optional(self):
        ws = Draft202012Validator(read('ws.schema.json'), format_checker=FormatChecker())
        events = [e['data']['interrupted_turn'] for e in read('ws.fixtures.json')['positive']
                  if e['type'] == 'session.state' and 'interrupted_turn' in e['data']]
        with_delivery = next(turn for turn in events if 'delivery' in turn)
        ws.validate({'version': 1, 'epoch': 'fixture', 'seq': 99, 'type': 'session.state',
                     'data': {'id': 'fixture', 'bot_id': 'fixture', 'bot_version': 1, 'cli': 'fixture', 'cli_session_id': None,
                              'state': 'idle', 'origin': 'human', 'workdir': 'fixture', 'started_at': '2026-11-09T00:00:00Z',
                              'interrupted_turn': with_delivery}})
        self.assertTrue(any('delivery' not in turn for turn in events))

    def test_session_external_isolation_is_optional_in_http_and_ws(self):
        legacy = next(f for f in FIXTURES if f['method'] == 'get' and f['path'] == '/v1/sessions')['response']['items'][0]
        ws_schema = Draft202012Validator(read('ws.schema.json'))
        for tier in (None, 'none', 'tool_policy', 'verified'):
            value = legacy if tier is None else legacy | {'external_isolation': tier}
            validate({'$ref': '#/components/schemas/Session'}, value)
            ws_schema.validate({'version': 1, 'epoch': 'fixture', 'seq': 1, 'type': 'session.state', 'data': value})
        for bad in ('sandbox', True, None, 1):
            value = legacy | {'external_isolation': bad}
            with self.assertRaises(ValidationError):
                validate({'$ref': '#/components/schemas/Session'}, value)
            with self.assertRaises(ValidationError):
                ws_schema.validate({'version': 1, 'epoch': 'fixture', 'seq': 1, 'type': 'session.state', 'data': value})

    def test_m3_extensions_preserve_legacy_and_validate_new_values(self):
        bases = {
            'Event': next(f for f in FIXTURES if f['path'] == '/v1/events' and f['method'] == 'post')['response'],
            'Plugin': next(f for f in FIXTURES if f['path'] == '/v1/plugins' and f['method'] == 'get')['response']['items'][0],
            'Action': next(f for f in FIXTURES if f['path'] == '/v1/actions' and f['method'] == 'post')['response'],
            'Decision': next(f for f in FIXTURES if f['path'] == '/v1/decisions/{id}/answer')['response'],
        }
        for name, cases in read('m3.fixtures.json').items():
            schema = {'$ref': '#/components/schemas/' + name}
            validate(schema, bases[name])  # Previous response remains valid.
            for patch in cases['positive']:
                with self.subTest(name=name, patch=patch): validate(schema, bases[name] | patch)
            for patch in cases['negative']:
                with self.subTest(name=name, patch=patch), self.assertRaises(ValidationError):
                    validate(schema, bases[name] | patch)

    def test_event_source_context_is_optional_and_bounded(self):
        http = next(f for f in FIXTURES if f['path'] == '/v1/events' and f['method'] == 'post')['request']
        plugin = next(f['params'] for f in read('plugin.fixtures.json')['positive'] if f.get('method') == 'event.emit')
        rpc = Draft202012Validator(read('plugin-rpc.schema.json'))
        for name, base in (('EventInput', http), ('PluginEventInput', plugin)):
            schema = {'$ref': '#/components/schemas/' + name}
            for patch in ({}, {'group_id': 'g', 'thread_id': 't'}, {'thread_id': 't' * 256}):
                validate(schema, base | patch)
                if name == 'PluginEventInput':
                    rpc.validate({'jsonrpc': '2.0', 'id': 30, 'method': 'event.emit', 'params': base | patch})
            for patch in ({'group_id': ''}, {'thread_id': None}, {'thread_id': 't' * 257}, {'group_id': 1}):
                with self.subTest(name=name, patch=patch), self.assertRaises(ValidationError):
                    validate(schema, base | patch)

    def test_event_snapshot_and_repeated_received_replace_by_identity(self):
        fixture = next(f for f in FIXTURES if f['path'] == '/v1/snapshot')['response']
        validate({'$ref': '#/components/schemas/Snapshot'}, fixture)
        received = [e for e in read('ws.fixtures.json')['positive'] if e['type'] == 'event.received']
        self.assertEqual(len(received), 2)
        self.assertEqual(received[0]['data']['id'], received[1]['data']['id'])
        self.assertLess(received[0]['seq'], received[1]['seq'])
        projection = {event['data']['id']: event['data'] for event in received}
        self.assertEqual(projection[received[0]['data']['id']]['processing']['status'], 'recovered')
        snapshot = copy.deepcopy(fixture)
        snapshot['objects']['events'] = list(projection.values())
        validate({'$ref': '#/components/schemas/Snapshot'}, snapshot)
        snapshot['objects']['events'][0]['processing']['stage'] = 'invented'
        with self.assertRaises(ValidationError): validate({'$ref': '#/components/schemas/Snapshot'}, snapshot)

    def test_action_history_and_event_dedupe_conflict_shape(self):
        op = API['paths']['/v1/action-invocations']['get']
        self.assertEqual(op['operationId'], 'get_action_invocations')
        self.assertIn('event_id', [p['name'] for p in op['parameters']])
        error = {'error': {'code': 'CONFLICT', 'message': 'CONFLICT', 'request_id': 'fixture'}}
        validate({'$ref': '#/components/schemas/Error'}, error)
        rpc = Draft202012Validator(read('plugin-rpc.schema.json'))
        rpc.validate({'jsonrpc': '2.0', 'id': 2, 'error': {'code': -32602, 'message': 'CONFLICT'}})

    def test_business_dedupe_examples_are_contract_valid(self):
        cases = read('event-dedupe.fixtures.json')
        self.assertEqual({x['name'] for x in cases}, {
            'same_body', 'same_body_different_path', 'different_body', 'different_sender', 'different_trust'})
        rpc = Draft202012Validator(read('plugin-rpc.schema.json'))
        for case in cases:
            with self.subTest(case=case['name']):
                for event in (case['original'], case['candidate']):
                    validate({'$ref': '#/components/schemas/Event'}, event)
                rpc.validate(case['rpc'])
                if case['status'] == 201:
                    validate({'$ref': '#/components/schemas/Event'}, case['http'])
                    self.assertEqual(case['http'], case['original'])
                    self.assertTrue(case['rpc']['result']['accepted'])
                else:
                    self.assertEqual(case['status'], 409)
                    validate({'$ref': '#/components/schemas/Error'}, case['http'])
                    self.assertEqual(case['http']['error']['code'], 'CONFLICT')
                    self.assertEqual(case['rpc']['error']['message'], 'CONFLICT')

    def test_run_reason_fixtures_preserve_legacy_requests_and_reject_spoofing(self):
        fixtures = read('run-reasons.fixtures.json')
        legacy = next(f for f in FIXTURES if f['method'] == 'post' and f['path'] == '/v1/runs')['request']
        for schema, base in (('RunInput', legacy), ('Run', next(
                f for f in FIXTURES if f['method'] == 'post' and f['path'] == '/v1/runs')['response']),
                ('Executor', {'cli': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'low'})):
            validate({'$ref': '#/components/schemas/' + schema}, base)
            for patch in fixtures[schema]['positive']:
                validate({'$ref': '#/components/schemas/' + schema}, base | patch)
            for patch in fixtures[schema]['negative']:
                with self.subTest(schema=schema, patch=patch), self.assertRaises(ValidationError):
                    validate({'$ref': '#/components/schemas/' + schema}, base | patch)

    def test_embedded_components_match_openapi(self):
        for name in ('ws.schema.json', 'message.schema.json', 'plugin-rpc.schema.json', 'plugin-manifest.schema.json'):
            self.assertEqual(read(name)['components'], {'schemas': API['components']['schemas']}, name)

    def test_graph_rerun_recoverable_optional(self):
        schema = {'$ref': '#/components/schemas/GraphNodePage'}
        node = {'id': 'build', 'short_name': None, 'status': 'running', 'latest_attempt': 2}
        page = {'project': 'fixture', 'version': 'a' * 64, 'items': [node], 'next_cursor': None}
        validate(schema, page)
        validate(schema, page | {'items': [node | {'rerun_recoverable': True}]})
        with self.assertRaises(ValidationError):
            validate(schema, page | {'items': [node | {'rerun_recoverable': 'yes'}]})

    def test_graph_rerun_not_started_error(self):
        schema = {'$ref': '#/components/schemas/Error'}
        value = {'error': {'code': 'GRAPH_RERUN_NOT_STARTED', 'message': '未开工', 'request_id': 'fixture'}}
        validate(schema, value)
        with self.assertRaises(ValidationError):
            validate(schema, {'error': {**value['error'], 'code': 'GRAPH_RERUN_NOT_PROVEN'}})

    def test_graph_rerun_unconfirmed_error(self):
        schema = {'$ref': '#/components/schemas/Error'}
        value = {'error': {'code': 'GRAPH_RERUN_UNCONFIRMED', 'message': '待核对', 'request_id': 'fixture'}}
        validate(schema, value)
        with self.assertRaises(ValidationError):
            validate(schema, {'error': {**value['error'], 'code': 'GRAPH_RERUN_GUESSED'}})

    def test_graph_read_shapes_and_error_codes(self):
        route = '/v1/plugins/graph/projects/{project}/nodes/{node}/attempts/{attempt}/evidence/{evidence}'
        op = API['paths'][route]['get']
        self.assertEqual([p['name'] for p in op['parameters'] if p.get('required')],
                         ['project', 'node', 'attempt', 'evidence', 'version'])
        value = next(f['response'] for f in FIXTURES if f['path'] == route)
        schema = {'$ref': '#/components/schemas/GraphEvidenceDetail'}
        validate(schema, value)
        for invalid in ({'verified': False}, {'submitted_sha256': 'bad'}, {'attempt': 0},
                        {'current_sha256': None}, {'project': '../outside'}):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                validate(schema, value | invalid)
        for code in ('EVIDENCE_NOT_FOUND', 'EVIDENCE_CHANGED', 'EVIDENCE_OUTSIDE_PROJECT',
                     'GRAPH_BINDING_MISMATCH', 'GRAPH_SNAPSHOT_CHANGED', 'GRAPH_SOURCE_UNAVAILABLE'):
            validate({'$ref': '#/components/schemas/Error'},
                     {'error': {'code': code, 'message': code, 'request_id': 'fixture'}})

    def test_schedule_plan_http_shapes(self):
        route = '/v1/plugins/schedule/plans'
        post = API['paths'][route]['post']
        self.assertEqual([p['name'] for p in post['parameters'] if p.get('required')], ['Idempotency-Key'])
        self.assertEqual([p['name'] for p in API['paths'][route]['get']['parameters']], ['limit', 'after'])
        plan = next(f['request'] for f in FIXTURES if f['path'] == route and f['method'] == 'post')
        schema = post['requestBody']['content']['application/json']['schema']
        validate(schema, plan | {'timezone': 'UTC', 'schedule': '0,5-15/2 * * * 0,7'})
        for patch in ({'timezone': ''}, {'timezone': None}, {'timezone': 'localtime'},
                      {'timezone': '/etc/localtime'}, {'timezone': '../UTC'}, {'kind': 'other'},
                      {'id': 'bad:id'}, {'id': 'p' * 65}, {'revision': 1},
                      {'schedule': '@daily'}, {'schedule': '0 * * *'}, {'schedule': '1/2 * * * *'}):
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                validate(schema, plan | patch)

    def test_schedule_attempts_http_shapes(self):
        route = '/v1/plugins/schedule/plans/{id}/attempts'
        operation = API['paths'][route]['get']
        self.assertEqual([p['name'] for p in operation['parameters']], ['id', 'limit', 'after', 'nominal_utc'])
        schema = operation['responses']['200']['content']['application/json']['schema']
        sample = next(f['response']['items'][0] for f in FIXTURES if f['path'] == route)
        validate(schema, {'items': [], 'next_after': None})
        for patch in ({'number': 4, 'result': 'confirmed'}, {'number': 4, 'result': 'exhausted'},
                      {'number': 4, 'result': 'exhausted', 'event_id': None},
                      {'result': 'failed', 'event_id': None}):
            validate(schema, {'items': [sample | patch], 'next_after': None})
        for patch in ({'number': 5}, {'at_utc': sample['at_utc'].removesuffix('Z') + '+00:00'},
                      {'result': 'confirmed', 'event_id': None}, {'event_id': None},
                      {'result': 'exhausted'}, {'result': 'failed'}, {'number': 4}):
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                validate(schema, {'items': [sample | patch], 'next_after': None})

    def test_schedule_scan_rpc_shapes(self):
        schema = Draft202012Validator(read('plugin-rpc.schema.json'), format_checker=FormatChecker())
        route = '/v1/plugins/schedule/plans'
        plan = next(f['request'] for f in FIXTURES if f['path'] == route and f['method'] == 'post')
        params = {'utc': '2026-11-22T16:10:00Z',
                  'plans': [plan | {'after_utc': '2026-11-22T15:59:00Z'}]}
        request = {'jsonrpc': '2.0', 'id': 7, 'method': 'schedule.scan', 'params': params}
        schema.validate(request)
        schema.validate(request | {'params': params | {'plans': []}})
        for accepted in (True, False):
            schema.validate({'jsonrpc': '2.0', 'id': 7, 'result': {'accepted': accepted}})
        for malformed in (params | {'utc': '2026-11-22T16:10:00+00:00'},
                          params | {'utc': '2026-11-22T16:10:00.1Z'},
                          params | {'plans': [plan]},
                          params | {'plans': [params['plans'][0] | {'revision': 1}]},
                          params | {'plugin_id': 'schedule'}):
            with self.subTest(params=malformed), self.assertRaises(ValidationError):
                schema.validate(request | {'params': malformed})
        with self.assertRaises(ValidationError):
            schema.validate({'jsonrpc': '2.0', 'id': 7, 'result': {'accepted': 'true'}})

    def test_versioned_rules_accept_known_fields_and_reject_unknown_grammar(self):
        rules = {'version': 1, 'rules': [
            {'match': {'source': 'dingtalk', 'text_contains': 'urgent'}, 'route': 'wake'},
            {'match': {'source': 'dingtalk'}, 'route': 'list'}]}
        validate({'$ref':'#/components/schemas/ListenRules'}, rules)
        def route(event):
            for rule in rules['rules']:
                match = rule['match']
                if all((value in event.get('text', '') if key == 'text_contains' else event.get(key) == value) for key, value in match.items()):
                    return rule['route']
            return 'ignore'
        self.assertEqual(route({'source':'dingtalk', 'text':'urgent request'}), 'wake')
        self.assertEqual(route({'source':'dingtalk', 'text':'normal'}), 'list')
        self.assertEqual(route({'source':'email', 'text':'urgent'}), 'ignore')
        for invalid in ({'version': 2, 'rules': []}, {'version':1, 'rules':[{'match': {'regex':'.*'}, 'route':'wake'}]}, {'version':1, 'rules':[{'match': {}, 'route':'wake'}]}):
            with self.assertRaises(ValidationError): validate({'$ref':'#/components/schemas/ListenRules'}, invalid)

    def test_limit_metric_period_and_scope(self):
        limit = {'scope':'bot','key':'worker','metric':'tokens','period':'day','timezone':'Asia/Taipei','window_start':'2026-11-08T16:00:00Z','maximum':100,'used':20,'tripped':False}
        validate({'$ref':'#/components/schemas/Limit'}, limit)
        for invalid in (dict(limit, metric='wakeups'), dict(limit, period='thread'), dict(limit, scope='global', key='worker')):
            with self.assertRaises(ValidationError): validate({'$ref':'#/components/schemas/Limit'}, invalid)

    def test_external_text_redaction_and_safe_rendering_vectors(self):
        fixture = read('security.fixtures.json')
        case = fixture['external_text']
        redacted = case['input']
        for secret in case['known_secrets']:
            redacted = redacted.replace(secret, '[REDACTED]')
        self.assertEqual(redacted, case['redacted'])
        for surface in ('raw_ref', 'summary', 'session.output', 'log'):
            with self.subTest(surface=surface):
                self.assertNotIn(case['known_secrets'][0], redacted)
        escaped = html.escape(redacted, quote=True)
        self.assertNotIn('<script>', escaped)
        self.assertIn('&lt;script&gt;', escaped)
        for link in fixture['links']:
            parsed = urlsplit(link['url'])
            allowed = parsed.scheme.lower() in ('http','https') and bool(parsed.hostname)
            self.assertEqual(allowed, link['allowed'], link['url'])

    def test_plugin_discovery_and_panel_namespace(self):
        plugin = next(f for f in FIXTURES if f['path']=='/v1/plugins' and f['method']=='get')['response']['items'][0]
        validate({'$ref':'#/components/schemas/Plugin'}, plugin)
        self.assertEqual(plugin['actions'][0]['parameters']['properties']['text']['type'], 'string')
        incomplete = dict(plugin); incomplete.pop('panels')
        with self.assertRaises(ValidationError): validate({'$ref':'#/components/schemas/Plugin'}, incomplete)
        panel = {'id':'inbox','title':'Inbox','slot':'right','kind':'list','data':{'items':[]}}
        updates = [{'plugin_id':'dingtalk','panel':panel}, {'plugin_id':'another','panel':panel}]
        for update in updates: validate({'$ref':'#/components/schemas/PanelUpdate'}, update)
        self.assertEqual(len({(u['plugin_id'], u['panel']['id']) for u in updates}), 2)
        with self.assertRaises(ValidationError): validate({'$ref':'#/components/schemas/PanelUpdate'}, {'panel':panel})
        rpc = read('plugin.fixtures.json')['positive'][2]
        forged = copy.deepcopy(rpc); forged['params']['plugin_id'] = 'another'
        with self.assertRaises(ValidationError): Draft202012Validator(read('plugin-rpc.schema.json')).validate(forged)
        event = read('plugin.fixtures.json')['positive'][1]
        Draft202012Validator(read('plugin-rpc.schema.json')).validate(event)
        unfiltered_ref = copy.deepcopy(event)
        unfiltered_ref['params'].pop('raw_text')
        unfiltered_ref['params']['raw_ref'] = {'path':'fixture/body.txt','sha256':'a'*64}
        with self.assertRaises(ValidationError): Draft202012Validator(read('plugin-rpc.schema.json')).validate(unfiltered_ref)

    def test_expired_decision_has_all_or_no_audit_fields(self):
        base = copy.deepcopy(next(f for f in FIXTURES if f['path']=='/v1/decisions/{id}/answer')['response'])
        base['state'] = 'expired'
        validate({'$ref':'#/components/schemas/Decision'}, base)
        empty = dict(base, answer=None, answered_by=None, answered_via=None)
        validate({'$ref':'#/components/schemas/Decision'}, empty)
        with self.assertRaises(ValidationError): validate({'$ref':'#/components/schemas/Decision'}, dict(base, answered_by=None))

    def test_live_events_carry_the_whole_object_at_its_transition(self):
        events = read('ws.fixtures.json')['positive']
        created = next(e for e in events if e['type'] == 'bot.created')
        updated = next(e for e in events if e['type'] == 'bot.updated')
        self.assertLess(created['seq'], updated['seq'])
        self.assertEqual(updated['data'], {**created['data'], 'name': updated['data']['name'], 'version': 2})
        expired = [e['data'] for e in events if e['type'] == 'decision.expired']
        audit = ('answer', 'answered_by', 'answered_via')
        self.assertEqual([{k: d[k] for k in audit} for d in expired],
                         [{k: None for k in audit}, dict(zip(audit, ('同意', 'owner', 'mac_signed')))])
        answered = next(e['data'] for e in events if e['type'] == 'decision.answered')
        ws = Draft202012Validator(read('ws.schema.json'))
        envelope = lambda kind, data: {'version': 1, 'epoch': 'fixture', 'seq': 1, 'type': kind, 'data': data}
        # The event data is the whole object: an answered decision that expires keeps its audit fields,
        # and a created bot is the same object POST /v1/bots returns.
        ws.validate(envelope('decision.expired', {**answered, 'state': 'expired'}))
        ws.validate(envelope('bot.created', next(f['response'] for f in FIXTURES if f['path'] == '/v1/bots' and f['method'] == 'post')))
        for kind, data in (('bot.created', updated['data']), ('bot.updated', {'id': 'bot-test'}),
                           ('decision.expired', {**expired[0], 'state': 'open'}),
                           ('decision.expired', {**expired[1], 'state': 'answered'}),
                           ('decision.answered', expired[1])):
            with self.subTest(kind=kind), self.assertRaises(ValidationError):
                ws.validate(envelope(kind, data))

    def test_lifecycle_rpc_and_projection_authentication_shape(self):
        rpc = Draft202012Validator(read('plugin-rpc.schema.json'))
        events = read('ws.fixtures.json')['positive']
        task = next(x['data'] for x in events if x['type']=='task.updated')
        run = next(x['data'] for x in events if x['type']=='run.finished')
        for index, (kind, data) in enumerate((('task.created',task), ('task.updated',task), ('run.created',dict(run,status='queued')), ('run.started',dict(run,status='running')), ('run.finished',run)), 1):
            req = {'jsonrpc':'2.0','id':index,'method':'lifecycle.deliver', 'params':{'event_id':'e'+str(index),'seq':index,'kind':kind,'cause_id':None,'data':data}}
            rpc.validate(req)
            bad = copy.deepcopy(req); bad['params']['data'] = run if kind.startswith('task.') else task
            with self.assertRaises(ValidationError): rpc.validate(bad)
            if kind == 'run.finished':
                bad = copy.deepcopy(req); bad['params']['data']['status'] = 'running'
                with self.assertRaises(ValidationError): rpc.validate(bad)
        projection = {'jsonrpc':'2.0','id':9,'method':'task.project','params':{'task_id':'t','source_ref':{'project':'p','node':'n'},'source_revision':3,'source_state':'accepted','state':'done'}}
        rpc.validate(projection)
        forged = copy.deepcopy(projection); forged['params']['plugin_id'] = 'other'
        with self.assertRaises(ValidationError): rpc.validate(forged)

    def test_actions_targets_shadow_and_connector_findings(self):
        external = copy.deepcopy(next(f for f in FIXTURES if f['path']=='/v1/actions')['response'])
        validate({'$ref':'#/components/schemas/Action'}, external)
        for invalid in (dict(external,executed=True), dict(external,shadow=False), dict(external,status='succeeded',outcome='allow',executed=True)):
            with self.assertRaises(ValidationError): validate({'$ref':'#/components/schemas/Action'}, invalid)
        local = dict(external,target={'kind':'core'},effect='local',outcome='allow',status='succeeded',shadow=False,executed=True,decision_id=None,output_ref={'path':'workspace/result.txt','sha256':'a'*64})
        validate({'$ref':'#/components/schemas/Action'}, local)
        with self.assertRaises(ValidationError): validate({'$ref':'#/components/schemas/ActionInput'}, {'target':{'kind':'core','plugin_id':'forged'},'action':'init','arguments':{}})
        connectors = next(f for f in FIXTURES if f['path']=='/v1/connectors')['response']['items']
        claude, kimi = [x['capabilities'] for x in connectors[:2]]
        self.assertFalse(claude['native_resume_exclusive'])
        self.assertTrue(kimi['native_resume_exclusive'])
        self.assertFalse(kimi['plan_mode_read_only'])
        for connector in connectors:
            validate({'$ref':'#/components/schemas/Connector'}, connector)
            invalid = copy.deepcopy(connector); invalid['capabilities']['service_lease_required'] = False
            with self.assertRaises(ValidationError): validate({'$ref':'#/components/schemas/Connector'}, invalid)
        usage = {'input_tokens':None,'output_tokens':None,'context_used':161,'context_size':1048576}
        validate({'$ref':'#/components/schemas/Usage'}, usage)
        with self.assertRaises(ValidationError): validate({'$ref':'#/components/schemas/Usage'}, dict(usage,input_tokens=-1))

    def test_connector_availability_reason_is_an_optional_string(self):
        fixture = next(f for f in FIXTURES if f['path'] == '/v1/connectors')
        schema = API['paths']['/v1/connectors']['get']['responses']['200']['content']['application/json']['schema']
        validate(schema, fixture['response'])
        present = [item for item in fixture['response']['items'] if 'unavailable_reason' in item]
        self.assertEqual(len(present), 1)
        self.assertTrue(any('unavailable_reason' not in item for item in fixture['response']['items']))
        for invalid in (None, 1):
            with self.assertRaises(ValidationError):
                validate(schema, {'items': [{**present[0], 'unavailable_reason': invalid}]})

    def test_connector_catalog_is_an_opt_in_extension_of_the_legacy_item(self):
        op = API['paths']['/v1/connectors']['get']
        schema = op['responses']['200']['content']['application/json']['schema']
        legacy, extended = schema['properties']['items']['items']['oneOf']
        self.assertEqual(legacy, {'$ref': '#/components/schemas/Connector'})
        self.assertEqual(extended['required'], ['id', 'version', 'capabilities', 'models', 'supported_efforts'])
        self.assertIs(extended['additionalProperties'], False)
        # The catalog lives only on this route: Status and the embedded schemas keep the plain Connector.
        self.assertEqual(API['components']['schemas']['Status']['properties']['connectors'], {'type': 'array', 'items': legacy})
        self.assertNotIn('ConnectorCatalog', API['components']['schemas'])
        caps = dict(resume=None, stream_json=None, interrupt=None, json_schema=None, sandbox='unknown',
                    native_resume_exclusive=None, plan_mode_read_only=None, service_lease_required=True)
        base = dict(id='opencode', version='2.6.6', capabilities=caps)
        model = dict(id='jwipc/deepseek-v4.1-flash', source='configured')
        efforts = ['default', 'low', 'medium', 'high']
        full = {**base, 'models': [model, dict(id='opencode/big-pickle', source='bundled', supported_efforts=['low', 'high'])],
                'supported_efforts': efforts}
        for value in ({'items': [base]}, {'items': [full]}, {'items': [{**base, 'unavailable_reason': 'why'}, full]},
                      {'items': [{**full, 'models': [], 'model_discovery_error': 'unsupported'}]},
                      {'items': [{**full, 'unavailable_reason': 'why', 'models': [], 'model_discovery_error': 'unavailable'}]},
                      {'items': [{**full, 'models': [{'id': 'm%d' % n, 'source': 'bundled'} for n in range(2048)]}]}):
            with self.subTest(value=value):
                validate(schema, value)
        for bad in ({'models': 'x'}, {'models': [{'id': 'a b', 'source': 'bundled'}]}, {'models': [{'id': '-a', 'source': 'bundled'}]},
                    {'models': [{'id': 'a\n', 'source': 'bundled'}]}, {'models': [{'id': '', 'source': 'bundled'}]},
                    {'models': [{'id': 'a' * 161, 'source': 'bundled'}]}, {'models': [{'id': 'a', 'source': 'other'}]},
                    {'models': [{'id': 'a'}]}, {'models': [{'id': 'a', 'source': 'bundled', 'name': 'A'}]},
                    {'models': [{'id': 'a', 'source': 'bundled', 'supported_efforts': ['low', 'low']}]},
                    {'models': [{'id': 'a', 'source': 'bundled', 'supported_efforts': ['Low']}]},
                    {'models': [{'id': 'a', 'source': 'bundled', 'supported_efforts': ['l' * 25]}]},
                    {'models': [{'id': 'm%d' % n, 'source': 'bundled'} for n in range(2049)]},
                    {'supported_efforts': ['low', 'low']}, {'supported_efforts': ['low', 1]}, {'supported_efforts': 'low'},
                    {'model_discovery_error': 'oops'}, {'model_discovery_error': None}, {'catalog': 1}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                validate(schema, {'items': [{**full, **bad}]})
        for missing in ('models', 'supported_efforts'):
            with self.subTest(missing=missing), self.assertRaises(ValidationError):
                validate(schema, {'items': [{k: v for k, v in full.items() if k != missing}]})

    def test_connector_catalog_query_is_an_opt_in_integer_flag(self):
        params = {p['name']: p['schema'] for p in API['paths']['/v1/connectors']['get']['parameters'] if p['in'] == 'query'}
        self.assertEqual(list(params), ['catalog', 'refresh'])
        for name, schema in params.items():
            self.assertEqual((schema['type'], schema['enum'], schema['default']), ('integer', [0, 1], 0), name)
            validate(schema, 0)
            validate(schema, 1)
            for bad in (2, -1, '1', '01', 1.5, True, None):
                with self.subTest(name=name, bad=bad), self.assertRaises(ValidationError):
                    validate(schema, bad)
        self.assertEqual([p['name'] for p in API['paths']['/v1/connectors']['get']['parameters'] if p.get('required')], [])
        fixture = next(f for f in FIXTURES if f['path'] == '/v1/connectors')
        self.assertNotIn('query', fixture)  # the legacy request carries no query at all

    def test_bot_mcp_policy_fields_are_optional_and_bounded(self):
        post_bot = next(f for f in FIXTURES if f['path'] == '/v1/bots' and f['method'] == 'post')
        for schema_name, base in (('BotInput', post_bot['request']), ('Bot', post_bot['response'])):
            schema = {'$ref': '#/components/schemas/' + schema_name}
            validate(schema, base)
            for patch in (
                {'allowed_mcps': []},
                {'allowed_mcps': ['mail', 'ssh-mcp-server', 'tool.v1_a']},
                {'allow_slash_commands': False},
                {'allow_slash_commands': True, 'allowed_mcps': ['onepage']},
                {'allowed_mcps': [f'm{i}' for i in range(32)]},
            ):
                with self.subTest(schema=schema_name, patch=patch):
                    validate(schema, base | patch)
            for bad in (
                {'allowed_mcps': ['']},
                {'allowed_mcps': ['bad name']},
                {'allowed_mcps': ['a/b']},
                {'allowed_mcps': ['a' * 65]},
                {'allowed_mcps': ['mail', 'mail']},
                {'allowed_mcps': [f'm{i}' for i in range(33)]},
                {'allowed_mcps': 'mail'},
                {'allow_slash_commands': 'true'},
                {'allow_slash_commands': 1},
                {'allow_slash_commands': None},
            ):
                with self.subTest(schema=schema_name, bad=bad), self.assertRaises(ValidationError):
                    validate(schema, base | bad)

    def test_mcps_catalog_endpoint_shape(self):
        op = API['paths']['/v1/mcps']['get']
        self.assertEqual(op['operationId'], 'get_mcps')
        schema = op['responses']['200']['content']['application/json']['schema']
        validate(schema, {'items': []})
        validate(schema, {'items': [
            {'name': 'mail', 'sources': ['claude', 'opencode'], 'transport': 'stdio'},
            {'name': 'remote.1', 'sources': ['claude'], 'transport': 'http'},
            {'name': 'ag_tool', 'sources': ['antigravity', 'codex'], 'transport': 'unknown'},
        ]})
        for bad in (
            {'items': [{'name': '', 'sources': ['claude'], 'transport': 'stdio'}]},
            {'items': [{'name': 'bad/name', 'sources': ['claude'], 'transport': 'stdio'}]},
            {'items': [{'name': 'mail', 'sources': [], 'transport': 'stdio'}]},
            {'items': [{'name': 'mail', 'sources': ['claude', 'claude'], 'transport': 'stdio'}]},
            {'items': [{'name': 'mail', 'sources': ['claude'], 'transport': 'sse'}]},
            {'items': [{'name': 'mail', 'sources': ['claude'], 'transport': 'stdio', 'url': 'https://x'}]},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                validate(schema, bad)

    def test_resume_requires_bound_human_proof(self):
        request = {'lease_id':'lease-1','generation':1,'confirm':True,'proof':'x'*32}
        validate({'$ref':'#/components/schemas/ResumeInput'}, request)
        for invalid in (dict(request,confirm=False), {k:v for k,v in request.items() if k!='proof'}, dict(request,generation=0)):
            with self.assertRaises(ValidationError): validate({'$ref':'#/components/schemas/ResumeInput'}, invalid)
        bridge = Draft202012Validator(read('human-proof.schema.json'))
        issue = {'type':'issue_resume','request_id':'a'*32,'session_id':'s','lease_id':'lease-1','generation':1}
        bridge.validate(issue)
        with self.assertRaises(ValidationError): bridge.validate(dict(issue,principal='human'))

class StoreTests(unittest.TestCase):
    def setUp(self):
        self.db = database()
        self.addCleanup(self.db.close)

    def test_sql_positive(self):
        for sql in read('sql.fixtures.json')['positive']:
            self.db.execute(sql)
        self.assertEqual(self.db.execute("SELECT state FROM tasks").fetchone()[0], 'done')

    def test_turn_timing_is_written_once_with_the_terminal_state(self):
        fixture = read('sql.fixtures.json')['turn_timing']
        for statement in fixture['setup']:
            self.db.execute(statement)
        for statement in fixture['before_finish_rejected']:
            with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(statement)
        self.db.execute(fixture['finish'])
        for statement in fixture['after_finish_rejected']:
            with self.subTest(statement=statement), self.assertRaisesRegex(sqlite3.IntegrityError, 'CONFLICT'):
                self.db.execute(statement)
        stored = self.db.execute("SELECT state,ended_at,duration_ms,duration_source FROM session_turns WHERE id='timed-turn'")
        self.assertEqual(stored.fetchone(), ('succeeded', '2026-11-09T00:01:12.400Z', 72400, 'service'))

    def test_images_bind_once_inside_their_session_and_delivery_is_one_way(self):
        fixture = read('sql.fixtures.json')['images']
        for statement in fixture['setup']:
            self.db.execute(statement)
        for statement in fixture['bind_rejected']:
            with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(statement)
        self.db.execute(fixture['bind'])
        for statement in fixture['bound_rejected']:
            with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(statement)
        self.db.execute(fixture['unbound_delete'])
        self.db.execute("DELETE FROM images WHERE id='pic9'")  # an unbound image may be reclaimed
        delivery = fixture['delivery']
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'CONFLICT'):
            self.db.execute(delivery['start_rejected'])
        self.db.execute(delivery['setup'])
        self.db.execute(delivery['unconfirmed'])
        self.db.execute(delivery['delivered'])
        for statement in delivery['after_delivered_rejected']:
            with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(statement)
        self.assertEqual(self.db.execute("SELECT state,bound_mid,position FROM images WHERE id='pic'").fetchone(), ('bound', 'pic-m', 0))
        self.assertEqual(self.db.execute('SELECT count(*) FROM images').fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT state FROM turn_image_delivery WHERE turn_id='pic-turn'").fetchone()[0], 'delivered')
        self.assertEqual(self.db.execute('PRAGMA user_version').fetchone()[0], 1)

    def test_restart_unknown_no_replay(self):
        for j, state in enumerate(('starting', 'idle', 'busy', 'ended')):
            self.db.execute('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?)', (str(j),'worker',1,'fake',None,state,'human','fixture','fixture'))
        self.db.execute("INSERT INTO runs VALUES('active','t','worker','fake','high','running',0,0,'fixture','pending','worker-session',1,1)")
        self.db.execute("INSERT INTO messages VALUES('pending','th','worker','worker','notice','owner',0,'{}')")
        self.db.commit()
        self.db.executescript((ROOT / 'recover.sql').read_text())
        self.assertEqual(self.db.execute("SELECT count(*) FROM sessions WHERE state='unknown'").fetchone()[0],3)
        self.assertEqual(self.db.execute("SELECT status FROM runs WHERE id='active'").fetchone()[0],'unknown')
        self.assertEqual(self.db.execute('SELECT count(*) FROM runs').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM messages').fetchone()[0],1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE sessions SET state='busy' WHERE id='0'")

    def test_stale_pass_does_not_cover_new_evidence(self):
        self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref) VALUES('r','t',1,'reviewer','pass','{}')")
        self.db.execute("UPDATE tasks SET evidence='[{}]',revision=2 WHERE id='t'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'REVIEW_REQUIRED'):
            self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")

    def test_any_executor_cannot_review(self):
        self.db.execute("INSERT INTO runs VALUES('r','t','reviewer','fake','high','running',0,0,'fixture','pending','reviewer-session',1,1)")
        self.db.execute("UPDATE runs SET status='done' WHERE id='r'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'FORBIDDEN'):
            self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref,run_watermark) VALUES('r','t',1,'reviewer','pass','{}',1)")

    def test_review_then_executor_cannot_complete(self):
        self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref) VALUES('r','t',1,'reviewer','pass','{}')")
        self.db.execute("INSERT INTO runs VALUES('r','t','reviewer','fake','high','running',0,0,'fixture','pending','reviewer-session',1,1)")
        self.db.execute("UPDATE runs SET status='done' WHERE id='r'")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'REVIEW_REQUIRED'):
            self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")

    def test_latest_review_must_pass(self):
        self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref) VALUES('r','t',1,'reviewer','pass','{}')")
        self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref) VALUES('r2','t',1,'reviewer','fail','{}')")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'REVIEW_REQUIRED'):
            self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")

    def test_new_running_run_invalidates_prior_pass(self):
        self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref) VALUES('r','t',1,'reviewer','pass','{}')")
        self.db.execute("INSERT INTO runs VALUES('new-run','t','worker','fake','high','running',0,0,'fixture','pending','worker-session',1,1)")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'REVIEW_REQUIRED'):
            self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")

    def test_expiring_answer_preserves_audit(self):
        self.db.execute("INSERT INTO decisions(id,context,options,recommend) VALUES('d','fixture','[\"yes\"]','yes')")
        self.db.execute("INSERT INTO principals VALUES('human','human','mac_signed')")
        self.db.execute("UPDATE decisions SET state='answered',answer='yes',answered_by='human',answered_via='mac_signed' WHERE id='d'")
        self.db.execute("UPDATE decisions SET state='expired' WHERE id='d'")
        self.assertEqual(self.db.execute("SELECT state,answer,answered_by,answered_via FROM decisions WHERE id='d'").fetchone(),
                         ('expired', 'yes', 'human', 'mac_signed'))

    def test_new_run_requires_fresh_review_after_completion(self):
        self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref) VALUES('old','t',1,'reviewer','pass','{}')")
        self.db.execute("INSERT INTO runs VALUES('run','t','worker','fake','high','running',0,0,'fixture','pending','worker-session',1,1)")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'REVIEW_REQUIRED'):
            self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref,run_watermark) VALUES('early','t',1,'reviewer','pass','{}',1)")
        self.db.execute("UPDATE runs SET status='done' WHERE id='run'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'REVIEW_REQUIRED'):
            self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")
        self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref,run_watermark) VALUES('fresh','t',1,'reviewer','pass','{}',1)")
        self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")
        self.assertEqual(self.db.execute("SELECT state FROM tasks WHERE id='t'").fetchone()[0], 'done')
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE runs SET status='running' WHERE id='run'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM runs WHERE id='run'")

    def test_run_must_match_session_version_and_task_revision(self):
        sql = "INSERT INTO runs VALUES(?, 't','worker','fake','high','queued',0,0,'fixture','pending',?,?,?)"
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(sql, ('wrong-bot', 'reviewer-session', 1, 1))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(sql, ('wrong-version', 'worker-session', 2, 1))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(sql, ('stale-task', 'worker-session', 1, 2))
        self.db.execute(sql, ('valid', 'worker-session', 1, 1))
        self.assertEqual(self.db.execute("SELECT session_id,bot_version,task_revision FROM runs WHERE id='valid'").fetchone(), ('worker-session',1,1))

    def test_unsettled_runs_block_completion_even_without_change(self):
        self.db.execute("UPDATE tasks SET change=0,revision=2 WHERE id='t'")
        self.db.execute("INSERT INTO runs VALUES('queued','t','worker','fake','high','queued',0,0,'fixture','pending','worker-session',1,2)")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'REVIEW_REQUIRED'):
            self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")
        self.db.execute("UPDATE runs SET status='unknown' WHERE id='queued'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'REVIEW_REQUIRED'):
            self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")
        self.db.execute("UPDATE runs SET status='failed' WHERE id='queued'")
        self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")

    def test_expiration_without_answer_and_no_audit_erasure(self):
        self.db.execute("INSERT INTO decisions(id,context,options,recommend) VALUES('empty','fixture','[\"yes\"]','yes')")
        self.db.execute("INSERT INTO principals VALUES('human','human','mac_signed')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE decisions SET state='expired',answer='yes',answered_by='human',answered_via='mac_signed' WHERE id='empty'")
        self.db.execute("UPDATE decisions SET state='expired' WHERE id='empty'")
        self.assertEqual(self.db.execute("SELECT answer FROM decisions WHERE id='empty'").fetchone()[0], None)
        self.db.execute("INSERT INTO decisions(id,context,options,recommend) VALUES('answered','fixture','[\"yes\"]','yes')")
        self.db.execute("UPDATE decisions SET state='answered',answer='yes',answered_by='human',answered_via='mac_signed' WHERE id='answered'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE decisions SET state='expired',answer=NULL,answered_by=NULL,answered_via=NULL WHERE id='answered'")

    def test_limit_dimensions_are_independent(self):
        values = [('bot','worker','tokens','day','UTC','2026-11-09T00:00:00Z',100,10,0), ('bot','worker','runs','day','UTC','2026-11-09T00:00:00Z',5,1,0)]
        self.db.executemany('INSERT INTO limits VALUES(?,?,?,?,?,?,?,?,?)', values)
        self.assertEqual(self.db.execute("SELECT count(*) FROM limits WHERE scope='bot' AND key='worker'").fetchone()[0], 2)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO limits VALUES('source','dingtalk','tokens','day','UTC','2026-11-09T00:00:00Z',1,0,0)")

    def test_graph_state_owned(self):
        self.db.execute("UPDATE tasks SET graph_ref='{}' WHERE id='t'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'GRAPH_OWNED'):
            self.db.execute("UPDATE tasks SET state='waiting' WHERE id='t'")

    def test_graph_projection_preserves_truth_and_review_gate(self):
        self.db.execute("UPDATE tasks SET graph_ref=? WHERE id='t'", ('{"project":"p","node":"n"}',))
        self.db.execute("INSERT INTO plugins VALUES('graph','hash',1)")
        self.db.execute("INSERT INTO plugins VALUES('other','hash',1)")
        self.db.execute("INSERT INTO projection_owners VALUES('t','graph')")
        observe = 'INSERT INTO task_projection_observations VALUES(?,?,?,?,?,?)'
        ref = '{"project":"p","node":"n"}'
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute(observe, ('t','graph',ref,1,'blocked','waiting'))
        self.db.execute("INSERT INTO grants VALUES('graph','tasks.project')")
        self.db.execute(observe, ('t','graph',ref,1,'blocked','waiting'))
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'GRAPH_OWNED'):
            self.db.execute("UPDATE tasks SET state='waiting' WHERE id='t'")
        self.db.execute("INSERT INTO task_projection_applications VALUES('t',1)")
        self.assertEqual(self.db.execute("SELECT state FROM tasks WHERE id='t'").fetchone()[0], 'waiting')
        for row in [('t','other',ref,2,'running','running'), ('t','graph','{"project":"p","node":"wrong"}',2,'running','running'), ('t','graph',ref,1,'running','running')]:
            with self.assertRaises(sqlite3.IntegrityError): self.db.execute(observe,row)
        self.db.execute(observe, ('t','graph',ref,2,'accepted','done'))
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'REVIEW_REQUIRED'):
            self.db.execute("INSERT INTO task_projection_applications VALUES('t',2)")
        self.assertEqual(self.db.execute("SELECT source_state FROM task_projection_observations WHERE source_revision=2").fetchone()[0], 'accepted')
        self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref) VALUES('r','t',1,'reviewer','pass','{}')")
        self.db.execute("INSERT INTO task_projection_applications VALUES('t',2)")
        self.assertEqual(self.db.execute("SELECT state FROM tasks WHERE id='t'").fetchone()[0], 'done')
        self.db.execute(observe, ('t','graph',ref,3,'rework','waiting'))
        self.db.execute("INSERT INTO task_projection_applications VALUES('t',3)")
        self.assertEqual(self.db.execute("SELECT state,revision FROM tasks WHERE id='t'").fetchone(), ('waiting',2))
        self.db.execute(observe, ('t','graph',ref,4,'accepted','done'))
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'REVIEW_REQUIRED'):
            self.db.execute("INSERT INTO task_projection_applications VALUES('t',4)")
        self.db.execute("INSERT INTO reviews(id,task_id,revision,reviewer_bot,verdict,notes_ref) VALUES('r2','t',2,'reviewer','pass','{}')")
        self.db.execute("INSERT INTO task_projection_applications VALUES('t',4)")
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("INSERT INTO task_projection_applications VALUES('t',1)")
        self.db.execute("UPDATE plugins SET enabled=0 WHERE id='graph'")
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute(observe, ('t','graph',ref,5,'running','running'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM projection_context').fetchone()[0], 0)

    def test_lifecycle_outbox_only_delivers_subscribed_events(self):
        self.db.execute("INSERT INTO plugins VALUES('graph','hash',1)")
        self.db.execute("INSERT INTO lifecycle_subscriptions VALUES('graph','run.finished')")
        self.db.execute("INSERT INTO lifecycle_events(event_id,kind,data) VALUES('e1','run.finished','{}')")
        self.db.execute("INSERT INTO lifecycle_deliveries VALUES('graph','e1','pending')")
        self.db.execute("UPDATE lifecycle_deliveries SET status='acked' WHERE event_id='e1'")
        self.assertEqual(self.db.execute("SELECT status FROM lifecycle_deliveries WHERE event_id='e1'").fetchone()[0], 'acked')
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("INSERT INTO lifecycle_deliveries VALUES('graph','e1','pending')")
        self.db.execute("INSERT INTO lifecycle_events(event_id,kind,data) VALUES('e2','task.created','{}')")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'FORBIDDEN'):
            self.db.execute("INSERT INTO lifecycle_deliveries VALUES('graph','e2','pending')")
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("UPDATE lifecycle_deliveries SET status='pending' WHERE event_id='e1'")

    def _action_decision(self, answer):
        self.db.execute("INSERT INTO plugins VALUES('plugin','hash',1)")
        action = json.dumps({'target':{'kind':'plugin','plugin_id':'plugin'},'action':'send','arguments':{}},separators=(',',':'))
        self.db.execute("INSERT INTO decisions(id,context,options,recommend,action,action_approve_option) VALUES('d','ctx','[\"yes\",\"no\"]','yes',?,'yes')", (action,))
        self.db.execute("INSERT INTO action_invocations(id,principal,target_kind,plugin_id,action,arguments,effect,outcome,status,shadow,executed,decision_id,created_at) VALUES('a','owner','plugin','plugin','send','{}','external','decision','awaiting_decision',1,0,'d','now')")
        self.db.execute("INSERT INTO action_gate_checks VALUES('a',1,NULL,'decision',1,NULL)")
        self.db.execute("INSERT INTO principals VALUES('human','human','mac_signed')")
        self.db.execute("UPDATE decisions SET state='answered',answer=?,answered_by='human',answered_via='mac_signed' WHERE id='d'", (answer,))

    def test_decision_approval_rechecks_gate_and_external_stays_shadow(self):
        self._action_decision('yes')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'GATE_REQUIRED'):
            self.db.execute("UPDATE action_invocations SET status='shadowed',outcome='allow' WHERE id='a'")
        self.db.execute("INSERT INTO action_gate_checks VALUES('a',2,'d','allow',1,'approval')")
        self.db.execute("UPDATE action_invocations SET status='shadowed',outcome='allow' WHERE id='a'")
        self.assertEqual(self.db.execute("SELECT status,shadow,executed FROM action_invocations WHERE id='a'").fetchone(), ('shadowed',1,0))
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'GATE_REQUIRED'):
            self.db.execute("UPDATE decisions SET state='executed' WHERE id='d'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE action_invocations SET executed=1 WHERE id='a'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE action_invocations SET effect='local' WHERE id='a'")

    def test_rejected_decision_cannot_authorize_action(self):
        self._action_decision('no')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'HUMAN_PROOF_REQUIRED'):
            self.db.execute("INSERT INTO action_gate_checks VALUES('a',2,'d','allow',1,'approval')")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'GATE_REQUIRED'):
            self.db.execute("UPDATE action_invocations SET status='shadowed',outcome='allow' WHERE id='a'")

    def test_owner_denial_is_recorded_with_denial_proof(self):
        self._action_decision('no')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'HUMAN_PROOF_REQUIRED'):
            self.db.execute("INSERT INTO action_gate_checks VALUES('a',2,'d','deny',1,'denial')")
        self.db.execute("INSERT INTO owner_principals VALUES('human')")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'HUMAN_PROOF_REQUIRED'):
            self.db.execute("INSERT INTO action_gate_checks VALUES('a',2,'d','deny',1,'approval')")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'HUMAN_PROOF_REQUIRED'):
            self.db.execute("INSERT INTO action_gate_checks VALUES('a',2,'d','allow',1,'denial')")
        self.db.execute("INSERT INTO action_gate_checks VALUES('a',2,'d','deny',1,'denial')")
        self.db.execute("UPDATE action_invocations SET status='denied',outcome='deny' WHERE id='a'")
        self.assertEqual(self.db.execute("SELECT status,executed FROM action_invocations WHERE id='a'").fetchone(), ('denied',0))
        self.assertEqual(self.db.execute("SELECT decision_proof FROM action_gate_checks WHERE invocation_id='a' AND seq=2").fetchone()[0], 'denial')

    def test_approved_action_can_be_denied_by_rechecked_policy(self):
        self._action_decision('yes')
        self.db.execute("INSERT INTO action_gate_checks VALUES('a',2,'d','deny',1,'approval')")
        self.db.execute("UPDATE action_invocations SET status='denied',outcome='deny' WHERE id='a'")
        self.assertEqual(self.db.execute("SELECT status FROM action_invocations WHERE id='a'").fetchone()[0], 'denied')

    def _queued_approved_local(self):
        action = json.dumps({'target':{'kind':'core'},'action':'candidate.apply','arguments':{}},separators=(',',':'))
        self.db.execute("INSERT INTO decisions(id,context,options,recommend,action,action_approve_option) VALUES('d','ctx','[\"yes\",\"no\"]','yes',?,'yes')", (action,))
        self.db.execute("INSERT INTO action_invocations(id,principal,target_kind,action,arguments,effect,outcome,status,shadow,executed,decision_id,created_at) VALUES('a','owner','core','candidate.apply','{}','local','decision','awaiting_decision',0,0,'d','now')")
        self.db.execute("INSERT INTO action_gate_checks VALUES('a',1,NULL,'decision',0,NULL)")
        self.db.execute("INSERT INTO principals VALUES('human','human','mac_signed')")
        self.db.execute("UPDATE decisions SET state='answered',answer='yes',answered_by='human',answered_via='mac_signed' WHERE id='d'")
        self.db.execute("INSERT INTO action_gate_checks VALUES('a',2,'d','allow',0,'approval')")
        self.db.execute("UPDATE action_invocations SET status='queued',outcome='allow' WHERE id='a'")

    def test_expired_decision_blocks_queued_action_start(self):
        self._queued_approved_local()
        self.db.execute("UPDATE decisions SET state='expired' WHERE id='d'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'GATE_REQUIRED'):
            self.db.execute("UPDATE action_invocations SET status='running',executed=1 WHERE id='a'")
        self.assertEqual(self.db.execute("SELECT status,executed FROM action_invocations WHERE id='a'").fetchone(), ('queued',0))
        self.assertEqual(self.db.execute("SELECT state,answer FROM decisions WHERE id='d'").fetchone(), ('expired','yes'))

    def test_running_action_finishes_after_decision_expires(self):
        self._queued_approved_local()
        self.db.execute("UPDATE action_invocations SET status='running',executed=1 WHERE id='a'")
        self.db.execute("UPDATE decisions SET state='expired' WHERE id='d'")
        self.db.execute("UPDATE action_invocations SET output_ref='{}' WHERE id='a'")
        self.db.execute("UPDATE action_invocations SET status='succeeded' WHERE id='a'")
        self.assertEqual(self.db.execute("SELECT status,executed,output_ref FROM action_invocations WHERE id='a'").fetchone(), ('succeeded',1,'{}'))

    def test_approved_local_action_executes_only_after_recheck(self):
        action = json.dumps({'target':{'kind':'core'},'action':'candidate.apply','arguments':{}},separators=(',',':'))
        self.db.execute("INSERT INTO decisions(id,context,options,recommend,action,action_approve_option) VALUES('d','ctx','[\"yes\",\"no\"]','yes',?,'yes')", (action,))
        self.db.execute("INSERT INTO action_invocations(id,principal,target_kind,action,arguments,effect,outcome,status,shadow,executed,decision_id,created_at) VALUES('a','owner','core','candidate.apply','{}','local','decision','awaiting_decision',0,0,'d','now')")
        self.db.execute("INSERT INTO action_gate_checks VALUES('a',1,NULL,'decision',0,NULL)")
        self.db.execute("INSERT INTO principals VALUES('human','human','mac_signed')")
        self.db.execute("UPDATE decisions SET state='answered',answer='yes',answered_by='human',answered_via='mac_signed' WHERE id='d'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'GATE_REQUIRED'):
            self.db.execute("UPDATE decisions SET state='executed' WHERE id='d'")
        self.db.execute("INSERT INTO action_gate_checks VALUES('a',2,'d','allow',0,'approval')")
        self.db.execute("UPDATE action_invocations SET status='queued',outcome='allow' WHERE id='a'")
        self.db.execute("UPDATE action_invocations SET status='running',executed=1 WHERE id='a'")
        self.db.execute("UPDATE action_invocations SET status='succeeded' WHERE id='a'")
        self.db.execute("UPDATE decisions SET state='executed' WHERE id='d'")
        self.assertEqual(self.db.execute("SELECT state FROM decisions WHERE id='d'").fetchone()[0], 'executed')

    def test_local_action_result_and_unknown_on_restart(self):
        self.db.execute("INSERT INTO action_invocations(id,principal,target_kind,action,arguments,effect,outcome,status,shadow,executed,created_at) VALUES('local','owner','core','workspace.init','{}','local','allow','queued',0,0,'now')")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'GATE_REQUIRED'):
            self.db.execute("UPDATE action_invocations SET status='running',executed=1 WHERE id='local'")
        self.db.execute("INSERT INTO action_gate_checks VALUES('local',1,NULL,'allow',0,NULL)")
        self.db.execute("UPDATE action_invocations SET status='running',executed=1 WHERE id='local'")
        ref = json.dumps({'path':'workspace/result.txt','sha256':'a'*64})
        self.db.execute("UPDATE action_invocations SET status='succeeded',output_ref=? WHERE id='local'", (ref,))
        self.assertEqual(json.loads(self.db.execute("SELECT output_ref FROM action_invocations WHERE id='local'").fetchone()[0]), json.loads(ref))
        self.db.execute("INSERT INTO action_invocations(id,principal,target_kind,action,arguments,effect,outcome,status,shadow,executed,created_at) VALUES('uncertain','owner','core','workspace.init','{}','local','allow','queued',0,0,'now')")
        self.db.execute("INSERT INTO action_gate_checks VALUES('uncertain',1,NULL,'allow',0,NULL)")
        self.db.execute("UPDATE action_invocations SET status='running',executed=1 WHERE id='uncertain'")
        self.db.commit(); self.db.executescript((ROOT/'recover.sql').read_text())
        self.assertEqual(self.db.execute("SELECT status FROM action_invocations WHERE id='uncertain'").fetchone()[0], 'unknown')
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("UPDATE action_invocations SET status='running' WHERE id='uncertain'")

    def test_native_session_lease_fencing_across_resumes(self):
        self.db.execute("INSERT INTO input_resources VALUES('resource','claude','native-1',1)")
        self.db.executemany("INSERT INTO session_input_resources VALUES(?, 'resource')", [('worker-session',),('reviewer-session',)])
        self.db.execute("INSERT INTO input_leases VALUES('resource','lease-1',1,'owner','terminal','later')")
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("INSERT INTO input_resources VALUES('alias','claude','native-1',1)")
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("INSERT INTO input_leases VALUES('resource','lease-2',1,'owner','window','later')")
        self.db.execute("DELETE FROM input_leases WHERE resource_id='resource'")
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("INSERT INTO input_leases VALUES('resource','old-again',1,'owner','window','later')")
        self.db.execute("UPDATE input_resources SET generation=2 WHERE id='resource'")
        self.db.execute("INSERT INTO input_leases VALUES('resource','lease-2',2,'owner','window','later')")
        self.assertEqual(self.db.execute("SELECT generation FROM input_leases").fetchone()[0], 2)

    def test_interrupt_late_events_and_kill_unknown_are_not_success(self):
        self.db.execute("INSERT INTO input_resources VALUES('resource','claude','native-1',1)")
        self.db.execute("INSERT INTO session_input_resources VALUES('worker-session','resource')")
        self.db.execute("INSERT INTO session_turns(id,session_id,state,started_at) VALUES('turn-1','worker-session','running','now')")
        self.db.execute("INSERT INTO turn_events(turn_id,kind,late,payload) VALUES('turn-1','text',0,'{}')")
        self.db.execute("UPDATE session_turns SET state='cancel_pending' WHERE id='turn-1'")
        self.db.execute("INSERT INTO turn_events(turn_id,kind,late,payload) VALUES('turn-1','text',1,'{}')")
        self.db.execute("INSERT INTO turn_stop_evidence VALUES('turn-1','cancel_receipt',?)", (STOP_REF,))
        self.db.execute("UPDATE session_turns SET state='interrupted' WHERE id='turn-1'")
        for kind in ('usage','done'):
            self.db.execute("INSERT INTO turn_events(turn_id,kind,late,payload) VALUES('turn-1',?,1,'{}')", (kind,))
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("INSERT INTO turn_events(turn_id,kind,late,payload) VALUES('turn-1','usage',0,'{}')")
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("UPDATE session_turns SET state='succeeded' WHERE id='turn-1'")
        self.db.execute("INSERT INTO session_turns(id,session_id,state,started_at) VALUES('turn-2','worker-session','running','now')")
        self.db.commit(); self.db.executescript((ROOT/'recover.sql').read_text())
        self.assertEqual(self.db.execute("SELECT state FROM session_turns WHERE id='turn-2'").fetchone()[0], 'unknown')
        self.assertEqual(self.db.execute("SELECT turn_id,kind,late FROM turn_events ORDER BY seq DESC LIMIT 1").fetchone(), ('turn-1','done',1))
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("UPDATE session_turns SET state='succeeded' WHERE id='turn-2'")

    def test_cancel_pending_blocks_same_resource_across_resumes_until_stop(self):
        self.db.execute("INSERT INTO input_resources VALUES('resource','claude','native-1',1)")
        self.db.executemany("INSERT INTO session_input_resources VALUES(?,'resource')", [('worker-session',), ('reviewer-session',)])
        self.db.execute("INSERT INTO session_turns(id,session_id,state,started_at) VALUES('a','worker-session','running','now')")
        self.db.execute("UPDATE session_turns SET state='cancel_pending' WHERE id='a'")
        for session in ('worker-session', 'reviewer-session'):
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'TURN_STOP_UNCONFIRMED'):
                self.db.execute("INSERT INTO session_turns(id,session_id,state,started_at) VALUES('b',?,'running','now')", (session,))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE session_turns SET state='interrupted' WHERE id='a'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE session_turns SET state='succeeded' WHERE id='a'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO turn_stop_evidence VALUES('a','execution_stopped','{}')")
        self.db.execute("INSERT INTO turn_stop_evidence VALUES('a','execution_stopped',?)", (STOP_REF,))
        self.db.execute("UPDATE session_turns SET state='interrupted' WHERE id='a'")
        self.db.execute("INSERT INTO session_turns(id,session_id,state,started_at) VALUES('b','reviewer-session','running','now')")
        self.db.execute("INSERT INTO turn_events(turn_id,kind,late,payload) VALUES('a','usage',1,'{}')")
        self.assertEqual(self.db.execute("SELECT turn_id,late FROM turn_events").fetchone(), ('a',1))

    def test_cancel_timeout_requires_stop_evidence_and_owner_resolution(self):
        self.db.execute("INSERT INTO input_resources VALUES('resource','claude','native-1',1)")
        self.db.executemany("INSERT INTO session_input_resources VALUES(?,'resource')", [('worker-session',), ('reviewer-session',)])
        self.db.execute("INSERT INTO session_turns(id,session_id,state,started_at) VALUES('a','worker-session','running','now')")
        self.db.execute("UPDATE session_turns SET state='cancel_pending' WHERE id='a'")
        self.db.commit(); self.db.executescript((ROOT/'recover.sql').read_text())
        self.assertEqual(self.db.execute("SELECT state FROM session_turns WHERE id='a'").fetchone()[0], 'unknown')
        self.db.execute("INSERT INTO principals VALUES('owner-human','human','mac_signed')")
        self.db.execute("INSERT INTO owner_principals VALUES('owner-human')")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'HUMAN_PROOF_REQUIRED'):
            self.db.execute("INSERT INTO turn_unknown_resolutions VALUES('a','owner-human')")
        self.db.execute("INSERT INTO turn_stop_evidence VALUES('a','execution_stopped',?)", (STOP_REF,))
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'TURN_STOP_UNCONFIRMED'):
            self.db.execute("INSERT INTO session_turns(id,session_id,state,started_at) VALUES('b','worker-session','running','now')")
        self.db.execute("INSERT INTO principals VALUES('other-human','human','mac_signed')")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'HUMAN_PROOF_REQUIRED'):
            self.db.execute("INSERT INTO turn_unknown_resolutions VALUES('a','other-human')")
        self.db.execute("INSERT INTO turn_unknown_resolutions VALUES('a','owner-human')")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'TURN_STOP_UNCONFIRMED'):
            self.db.execute("INSERT INTO session_turns(id,session_id,state,started_at) VALUES('b','worker-session','running','now')")
        self.db.execute("INSERT INTO session_turns(id,session_id,state,started_at) VALUES('b','reviewer-session','running','now')")
        self.assertEqual(self.db.execute("SELECT state FROM session_turns WHERE id='a'").fetchone()[0], 'unknown')

    def test_only_verified_human_answers(self):
        self.db.execute("INSERT INTO decisions(id,context,options,recommend) VALUES('d','fixture','[]','yes')")
        self.db.execute("INSERT INTO principals VALUES('bot','bot','session')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE decisions SET state='answered',answer='yes',answered_by='bot',answered_via='mac_signed' WHERE id='d'")
        self.db.execute("INSERT INTO principals VALUES('human','human','mac_signed')")
        self.db.execute("UPDATE decisions SET state='answered',answer='yes',answered_by='human',answered_via='mac_signed' WHERE id='d'")
        self.assertEqual(self.db.execute('SELECT answered_by FROM decisions').fetchone()[0],'human')

    def test_event_dedupe(self):
        sql = "INSERT INTO events VALUES(?, 'fixture','fixture','{}','k','external',NULL,NULL,'fixture')"
        self.db.execute(sql,('1',))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(sql,('2',))

    def test_migration_rollback(self):
        self.assertEqual(self.db.execute('PRAGMA user_version').fetchone()[0],1)
        self.db.commit()
        self.db.execute('BEGIN')
        self.db.execute('CREATE TABLE migration_probe(id)')
        self.db.rollback()
        self.assertFalse(self.db.execute("SELECT name FROM sqlite_master WHERE name='migration_probe'").fetchall())

class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Handler.cache = {}
        try:
            cls.server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
        except PermissionError:
            cls.server = None
            print('HTTP fixture transport: Unix socketpair (loopback bind unavailable)', file=sys.stderr)
        if cls.server:
            cls.thread = threading.Thread(target=cls.server.serve_forever,daemon=True)
            cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()
            cls.thread.join()

    def setUp(self):
        Handler.cache = {}
        Handler.contents = {}
        Handler.messages = []
        Handler.test_proofs = {}
        Handler.test_resume_proofs = {}
        Handler.answered = set()
        Handler.lease = None
        Handler.lease_generation = 0
        Handler.turns = {}
        Handler.actions = {}
        Handler.resumptions = []

    def request(self, path='/v1/status', method='GET', body=None, headers=None, include_headers=False):
        h = {'Authorization':'Bearer fixture-only','Idempotency-Key':'test-'+self.id()}
        h.update(headers or {})
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port if self.server else 18761)
        thread = peer = None
        if not self.server:
            # HTTP over a socketpair still exercises the real HTTP parser/handler, without a listening port.
            connection.sock, peer = socket.socketpair()
            server = type('FixtureServer', (), {'server_name':'127.0.0.1','server_port':18761})()
            thread = threading.Thread(target=Handler, args=(peer, ('127.0.0.1', 0), server), daemon=True)
            thread.start()
        try:
            connection.request(method, path, json.dumps(body).encode() if body is not None else None, h)
            response = connection.getresponse()
            result = (response.status, json.loads(response.read()))
            return result + (response.headers,) if include_headers else result
        finally:
            connection.close()
            if thread:
                thread.join(timeout=5)
                peer.close()

    def test_auth_and_origin(self):
        self.assertEqual(self.request(headers={'Authorization':'Bearer wrong'})[0],401)
        self.assertEqual(self.request(headers={'Origin':'https://external.invalid'})[0],403)
        self.assertEqual(self.request()[0],200)

    def test_browser_bootstrap_cookie(self):
        _, _, headers = self.request('/v1/auth/browser', 'POST', include_headers=True)
        self.assertIn('HttpOnly',headers['Set-Cookie'])
        self.assertIn('SameSite=Strict',headers['Set-Cookie'])
        self.assertEqual(self.request(headers={'Authorization':'','Cookie':'anpai_browser=fixture-ws-only'})[0],401)

    def test_no_human_proof_in_mock(self):
        self.assertEqual(self.request('/v1/decisions/d/answer','POST',{'answer':'fixture','proof':'fake'})[0],403)

    def test_connector_catalog_query_is_validated_before_the_handler(self):
        for query in ('catalog=2', 'catalog=abc', 'catalog=-1', 'refresh=7', 'catalog=1&refresh=x'):
            with self.subTest(query=query):
                status, body = self.request('/v1/connectors?' + query)
                self.assertEqual((status, body['error']['code']), (400, 'INVALID_REQUEST'))
        for query in ('catalog=0', 'catalog=1', 'refresh=1', 'catalog=1&refresh=1'):
            with self.subTest(query=query):
                status, listing = self.request('/v1/connectors?' + query)
                self.assertEqual(status, 200)
                validate({'$ref': '#/components/schemas/Connector'}, listing['items'][0])  # the mock keeps the legacy shape

    def test_content_upload_session_history_and_authorized_read(self):
        status, ref = self.request('/v1/content', 'POST', {'text':'hello', 'media_type':'text/plain'})
        self.assertEqual(status, 201)
        self.assertEqual(ref['sha256'], hashlib.sha256(b'hello').hexdigest())
        _, lease = self.request('/v1/sessions/fixture/lease/acquire', 'POST', {'holder':'window'})
        lease_headers = {'X-Anpai-Lease':lease['lease_id'], 'X-Anpai-Fence':str(lease['generation'])}
        data = {'mid':'m1', 'thread':'fixture', 'to':'bot', 'kind':'notice', 'body_ref':ref}
        status, receipt = self.request('/v1/sessions/fixture/messages', 'POST', data, lease_headers)
        self.assertEqual(status, 201)
        message = receipt['message']
        status, history = self.request('/v1/sessions/fixture/messages?after=0&limit=1')
        self.assertEqual((status, history['items'][0]['message']), (200, message))
        status, content = self.request('/v1/content/' + ref['sha256'])
        self.assertEqual((status, content['text']), (200, 'hello'))
        self.assertEqual(self.request('/v1/content/' + ref['sha256'], headers={'Authorization':'Bearer fixture-other'})[0], 403)
        self.assertEqual(self.request('/v1/sessions/fixture/messages', headers={'Authorization':'Bearer fixture-other'})[0], 403)
        forged = dict(data, mid='m2', body_ref=dict(ref, path='another/body.txt'))
        self.assertEqual(self.request('/v1/sessions/fixture/messages', 'POST', forged, headers={**lease_headers, 'Idempotency-Key':'forged'})[0], 403)

    def test_mock_image_read_stays_with_the_owner_of_the_fixture_session(self):
        route = '/v1/sessions/{id}/images/{image_id}'
        image = next(f['response'] for f in FIXTURES if f['path'] == route)
        path = route.format(id='fixture', image_id=image['id'])
        self.assertEqual(self.request(path), (200, image))
        self.assertEqual(self.request(path, headers={'Authorization': 'Bearer fixture-other'})[0], 403)
        self.assertEqual(self.request(path, headers={'X-Anpai-Session': 'fixture-callback'})[0], 403)
        self.assertEqual(self.request(route.format(id='other', image_id=image['id']))[0], 404)
        self.assertEqual(self.request(route.format(id='fixture', image_id='f' * 32))[0], 404)

    def test_proof_bound_answer_replay_and_conflicts(self):
        Handler.test_proofs['proof-fixture'] = ('owner', 'd', 'fixture')
        path = '/v1/decisions/d/answer'
        body = {'answer':'fixture','proof':'proof-fixture'}
        self.assertEqual(self.request(path, 'POST', body, {'Authorization':'Bearer fixture-other', 'Idempotency-Key':'other'})[0], 403)
        self.assertEqual(self.request('/v1/decisions/other/answer', 'POST', body, {'Idempotency-Key':'wrong-decision'})[0], 403)
        self.assertEqual(self.request(path, 'POST', dict(body, answer='not-an-option'), {'Idempotency-Key':'invalid'})[0], 400)
        first = self.request(path, 'POST', body, {'Idempotency-Key':'one'})
        self.assertEqual(first[0], 201)
        self.assertEqual(self.request(path, 'POST', body, {'Idempotency-Key':'one'}), first)
        self.assertEqual(self.request(path, 'POST', dict(body, answer='no'), {'Idempotency-Key':'one'})[0], 409)
        self.assertEqual(self.request(path, 'POST', body, {'Idempotency-Key':'different'})[0], 409)

    def test_trust_injection_rejected(self):
        f=next(f for f in FIXTURES if f['path']=='/v1/events' and f['method']=='post')
        self.assertEqual(self.request('/v1/events','POST',dict(f['request'],trust='owner'))[0],400)

    def test_idempotency_conflict(self):
        f=next(f for f in FIXTURES if f['path']=='/v1/bots' and f['method']=='post')
        first=self.request('/v1/bots','POST',f['request'])
        self.assertEqual(first[0],201)
        self.assertEqual(first,self.request('/v1/bots','POST',f['request']))
        self.assertEqual(self.request('/v1/bots','POST',dict(f['request'],name='other'))[0],409)

    def test_lease_blocks_double_writer_and_stale_fence(self):
        path = '/v1/sessions/fixture/lease/'
        status, first = self.request(path+'acquire','POST',{'holder':'terminal'},{'Idempotency-Key':'lease-1'})
        self.assertEqual(status,201)
        self.assertEqual(self.request(path+'acquire','POST',{'holder':'window'},{'Idempotency-Key':'lease-2'})[0],409)
        self.assertFalse(self.request('/v1/sessions/fixture/lease')[1]['can_write'])
        handle = {'lease_id':first['lease_id'],'generation':first['generation']}
        self.assertEqual(self.request(path+'release','POST',handle,{'Idempotency-Key':'release'})[0],201)
        _, second = self.request(path+'acquire','POST',{'holder':'window'},{'Idempotency-Key':'lease-3'})
        self.assertGreater(second['generation'],first['generation'])
        self.assertEqual(self.request(path+'renew','POST',handle,{'Idempotency-Key':'stale'})[0],409)
        _, ref = self.request('/v1/content','POST',{'text':'hi','media_type':'text/plain'})
        body = {'mid':'m','thread':'t','to':'bot','kind':'notice','body_ref':ref}
        stale = {'X-Anpai-Lease':first['lease_id'],'X-Anpai-Fence':str(first['generation'])}
        live = {'X-Anpai-Lease':second['lease_id'],'X-Anpai-Fence':str(second['generation'])}
        self.assertEqual(self.request('/v1/sessions/fixture/messages','POST',body,stale)[0],409)
        self.assertEqual(self.request('/v1/sessions/fixture/messages','POST',body,live)[0],201)

    def test_interrupt_blocks_next_send_until_connector_receipt(self):
        _, ref = self.request('/v1/content','POST',{'text':'hello','media_type':'text/plain'})
        _, lease = self.request('/v1/sessions/fixture/lease/acquire','POST',{'holder':'window'})
        headers = {'X-Anpai-Lease':lease['lease_id'],'X-Anpai-Fence':str(lease['generation'])}
        path = '/v1/sessions/fixture/messages'
        a = {'mid':'a','thread':'t','to':'bot','kind':'notice','body_ref':ref}
        status, receipt = self.request(path,'POST',a,{**headers,'Idempotency-Key':'send-a'})
        self.assertEqual(status,201)
        turn_id = receipt['turn']['id']
        self.assertEqual(self.request('/v1/sessions/fixture/interrupt','POST',headers={**headers,'Idempotency-Key':'interrupt'})[0],201)
        turn_path = '/v1/sessions/fixture/turns/'+turn_id
        pending = self.request(turn_path)[1]
        self.assertEqual(pending['state'],'cancel_pending')
        validate({'$ref':'#/components/schemas/SessionTurn'}, pending)
        b = dict(a,mid='b')
        blocked = self.request(path,'POST',b,{**headers,'Idempotency-Key':'send-b'})
        self.assertEqual((blocked[0],blocked[1]['error']['code']),(409,'TURN_STOP_UNCONFIRMED'))
        validate({'$ref':'#/components/schemas/Error'}, blocked[1])
        self.assertEqual(len(Handler.messages),1)
        Handler.fake_cancel_receipt(turn_id)
        self.assertEqual(self.request(turn_path)[1]['state'],'interrupted')
        status, next_receipt = self.request(path,'POST',b,{**headers,'Idempotency-Key':'send-b'})
        self.assertEqual((status,next_receipt['turn']['state']),(201,'running'))
        self.assertNotEqual(next_receipt['turn']['id'],turn_id)

    def test_concurrent_lease_acquisition_has_one_winner(self):
        barrier = threading.Barrier(2)
        results = []
        def acquire(holder):
            barrier.wait()
            status, _ = self.request('/v1/sessions/fixture/lease/acquire','POST',{'holder':holder},{'Idempotency-Key':holder})
            results.append(status)
        threads = [threading.Thread(target=acquire,args=(holder,)) for holder in ('window','terminal')]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=5)
        self.assertEqual(sorted(results),[201,409])

    def test_explicit_resume_proof_is_bound_and_never_replays(self):
        _, lease = self.request('/v1/sessions/fixture/lease/acquire','POST',{'holder':'window'})
        proof = 'r'*32
        body = {'lease_id':lease['lease_id'],'generation':lease['generation'],'confirm':True,'proof':proof}
        Handler.test_resume_proofs[proof] = ('owner','fixture',lease['lease_id'],lease['generation'])
        path = '/v1/sessions/fixture/resume'
        self.assertEqual(self.request(path,'POST',dict(body,proof='x'*32),{'Idempotency-Key':'bad'})[0],403)
        first = self.request(path,'POST',body,{'Idempotency-Key':'resume'})
        self.assertEqual(first[0],201)
        self.assertEqual(first,self.request(path,'POST',body,{'Idempotency-Key':'resume'}))
        self.assertEqual(self.request(path,'POST',body,{'Idempotency-Key':'again'})[0],403)
        self.assertEqual(Handler.resumptions,['fixture'])
        self.assertEqual(Handler.messages,[])

    def test_action_result_query_and_plugin_path_binding(self):
        local = {'target':{'kind':'core'},'action':'workspace.init','arguments':{}}
        status, action = self.request('/v1/actions','POST',local,{'Idempotency-Key':'local'})
        self.assertEqual((status,action['status'],action['executed']), (201,'succeeded',True))
        validate({'$ref':'#/components/schemas/Action'}, action)
        self.assertEqual(self.request('/v1/actions/'+action['id'])[1],action)
        external = {'target':{'kind':'plugin','plugin_id':'fixture'},'action':'fixture','arguments':{}}
        status, action = self.request('/v1/plugins/fixture/actions/fixture','POST',external,{'Idempotency-Key':'external'})
        self.assertEqual((status,action['shadow'],action['executed']), (201,True,False))
        self.assertEqual(self.request('/v1/plugins/other/actions/fixture','POST',external,{'Idempotency-Key':'mismatch'})[0],409)

    def test_stream_fixture_http(self):
        status,body=self.request('/v1/stream/events?after=0&limit=50')
        self.assertEqual(status,200)
        self.assertEqual(body['items'][0]['seq'],1)
        self.assertEqual(self.request('/v1/stream/events?after=-1')[0],400)

    def test_gap_catchup(self):
        received = [read('ws.fixtures.json')['positive'][0]]
        after = 1
        while True:
            status, page = self.request('/v1/stream/events?after='+str(after)+'&limit=2&epoch=fixture')
            self.assertEqual(status,200)
            received.extend(page['items'])
            if page['next_after'] is None:
                break
            after = page['next_after']
        self.assertEqual([e['seq'] for e in received],list(range(1,len(read('ws.fixtures.json')['positive'])+1)))
        self.assertEqual(self.request('/v1/stream/events?epoch=old')[0],410)
        self.assertEqual(self.request('/v1/stream/events?after=99')[0],400)

# Each fixture yields a separately counted test, including each HTTP interface.
def http_fixture(f):
    def test(self):
        op=API['paths'][f['path']][f['method']]
        if 'requestBody' in op:
            schema=op['requestBody']['content']['application/json']['schema']
            validate(schema,f['request'])
            with self.assertRaises(ValidationError):validate(schema,f['negative_request'])
        if 'query' in f:
            params = [p for p in op['parameters'] if p['in'] == 'query']
            query_schema = {'type': 'object', 'properties': {p['name']: p['schema'] for p in params},
                            'required': [p['name'] for p in params if p.get('required')],
                            'additionalProperties': not op.get('x-anpai-strict-query', False)}
            validate(query_schema, f['query'])
            for invalid in f.get('invalid_queries', []):
                with self.assertRaises(ValidationError):
                    validate(query_schema, invalid)
        schema=next(iter(op['responses'].values()))['content']['application/json']['schema']
        validate(schema,f['response'])
        with self.assertRaises(ValidationError):validate(schema,f['negative_response'])
    return test
for idx,f in enumerate(FIXTURES):
    setattr(SchemaTests,'test_http_%02d_%s'%(idx,f['method']),http_fixture(f))

def schema_fixture(schema,value,good):
    def test(self):
        validator=Draft202012Validator(read(schema),format_checker=FormatChecker())
        if good:validator.validate(value)
        else:
            with self.assertRaises(ValidationError):validator.validate(value)
    return test
for schema,fixtures in [('ws.schema.json','ws.fixtures.json'),('message.schema.json','message.fixtures.json'),('plugin-rpc.schema.json','plugin.fixtures.json'),('plugin-manifest.schema.json','manifest.fixtures.json'),('human-proof.schema.json','human-proof.fixtures.json')]:
    for group,values in read(fixtures).items():
        for idx,value in enumerate(values):
            setattr(SchemaTests,'test_'+schema.split('.')[0]+'_'+group+'_'+str(idx),schema_fixture(schema,value,group=='positive'))

def sql_negative(sql):
    def test(self):
        with self.assertRaises(sqlite3.IntegrityError):self.db.execute(sql)
    return test
for idx,sql in enumerate(read('sql.fixtures.json')['negative']):
    setattr(StoreTests,'test_sql_negative_'+str(idx),sql_negative(sql))

def load_tests(loader, tests, pattern):
    """Run additive MS contracts in the existing smoke entry point."""
    from contracts import test_ms_contracts

    if pattern is None:  # Discovery also loads test_ms_contracts directly.
        tests.addTests(loader.loadTestsFromModule(test_ms_contracts))
    return tests


if __name__=='__main__':unittest.main()
