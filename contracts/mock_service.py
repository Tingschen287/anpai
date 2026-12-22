"""Fixture HTTP server for UI work; no real actions, identity or connector backend."""
import argparse
import copy
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).parent
API = json.loads((ROOT / 'openapi.json').read_text())
FIXTURES = json.loads((ROOT / 'http.fixtures.json').read_text())

def validate(schema, value):
    Draft202012Validator(dict(schema, components=API['components']), format_checker=FormatChecker()).validate(value)

def error(code):
    return {'error': {'code': code, 'message': code, 'request_id': 'mock'}}

class Handler(BaseHTTPRequestHandler):
    token = 'fixture-only'
    cache = {}
    contents = {}
    messages = []
    # Only tests can seed these in-process. The mock exposes no proof issuer.
    test_proofs = {}
    test_resume_proofs = {}
    answered = set()
    lease = None
    lease_generation = 0
    lease_lock = threading.Lock()
    turns = {}
    actions = {}
    resumptions = []

    def log_message(self, *_):
        pass

    @classmethod
    def fake_cancel_receipt(cls, turn_id):
        """Simulate a trusted connector callback; never exposed as an HTTP endpoint."""
        with cls.lease_lock:
            turn = cls.turns[turn_id]
            if turn['state'] != 'cancel_pending':
                raise ValueError('turn is not awaiting a cancellation receipt')
            turn['state'] = 'interrupted'

    def handle_request(self):
        from urllib.parse import urlsplit, parse_qs
        url = urlsplit(self.path)
        principal = {'Bearer fixture-only': 'owner', 'Bearer fixture-other': 'other'}.get(self.headers.get('Authorization'))
        if principal is None:
            return self.respond(401, error('UNAUTHENTICATED'))
        if self.headers.get('Origin') not in (None, 'http://127.0.0.1:18761'):
            return self.respond(403, error('FORBIDDEN'))
        method = self.command.lower()
        fixture = next((f for f in FIXTURES if f['method'] == method and
                        self.matches(f['path'], url.path)), None)
        if fixture is None:
            return self.respond(404, error('NOT_FOUND'))
        if fixture['path'].startswith('/v1/sessions/{id}/images'):
            if principal != 'owner' or self.headers.get('X-Anpai-Session'):
                return self.respond(403, error('FORBIDDEN'))
            if url.path.split('/')[3] != 'fixture':
                return self.respond(404, error('NOT_FOUND'))
            if fixture['path'].endswith('/{image_id}') and url.path.rsplit('/', 1)[1] != fixture['response']['id']:
                return self.respond(404, error('NOT_FOUND'))
        operation = API['paths'][fixture['path']][method]
        try:
            for param in operation['parameters']:
                if param['in'] == 'query':
                    flag = param['name'] in ('catalog', 'refresh')
                    raw = parse_qs(url.query, keep_blank_values=flag).get(param['name'], [None])[0]
                    if flag and raw is not None and raw not in ('0', '1'):
                        return self.respond(400, error('INVALID_REQUEST'))
                    if raw is not None:
                        validate(param['schema'], int(raw) if param['schema'].get('type') == 'integer' else raw)
                elif param['in'] == 'header' and param.get('required'):
                    raw = self.headers.get(param['name'])
                    validate(param['schema'], int(raw) if raw is not None and param['schema'].get('type') == 'integer' else raw)
                elif param['in'] == 'path':
                    index = fixture['path'].split('/').index('{' + param['name'] + '}')
                    validate(param['schema'], url.path.split('/')[index])
            data = None
            if 'requestBody' in operation:
                data = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
                validate(operation['requestBody']['content']['application/json']['schema'], data)
        except Exception:
            return self.respond(400, error('INVALID_REQUEST'))
        cache_key = None
        fingerprint = json.dumps(data, sort_keys=True, ensure_ascii=False)
        if method != 'get':
            cache_key = (principal, method, url.path, self.headers['Idempotency-Key'])
            if cache_key in self.cache:
                saved_fingerprint, status, body = self.cache[cache_key]
                if saved_fingerprint != fingerprint:
                    return self.respond(409, error('IDEMPOTENCY_CONFLICT'))
                return self.respond(status, body)

        def success(status, body):
            if cache_key is not None:
                self.cache[cache_key] = (fingerprint, status, copy.deepcopy(body))
            return self.respond(status, body)

        if fixture['path'].startswith('/v1/sessions/{id}/lease'):
            with self.lease_lock:
                if url.path.split('/')[3] != 'fixture':
                    return self.respond(404, error('NOT_FOUND'))
                verb = url.path.rsplit('/', 1)[1]
                current = Handler.lease
                if verb == 'acquire':
                    if current is not None:
                        return self.respond(409, error('CONFLICT'))
                    Handler.lease_generation += 1
                    current = {'session_id':'fixture', 'held':True, 'holder':data['holder'],
                               'lease_id':'lease-'+str(Handler.lease_generation), 'generation':Handler.lease_generation,
                               'expires_at':'2026-11-09T00:00:30Z', 'can_write':True, '_principal':principal}
                    Handler.lease = current
                elif verb in ('renew', 'release'):
                    if current is None or current['_principal'] != principal or data != {k:current[k] for k in ('lease_id','generation')}:
                        return self.respond(409, error('CONFLICT'))
                    if verb == 'release':
                        Handler.lease = current = None
                if current is None:
                    view = {'session_id':'fixture', 'held':False, 'holder':None, 'lease_id':None,
                            'generation':Handler.lease_generation, 'expires_at':None, 'can_write':False}
                else:
                    view = {k:v for k,v in current.items() if k != '_principal'}
                    if verb == 'lease' and not (principal == current['_principal'] and self.headers.get('X-Anpai-Lease') == current['lease_id'] and self.headers.get('X-Anpai-Fence') == str(current['generation'])):
                        view.update(lease_id=None, can_write=False)
                return success(201, view) if method == 'post' else self.respond(200, view)

        if fixture['path'] == '/v1/sessions/{id}/resume':
            session_id = url.path.split('/')[3]
            current = Handler.lease
            binding = (principal, session_id, data['lease_id'], data['generation'])
            if current is None or (current['_principal'], session_id, current['lease_id'], current['generation']) != binding:
                return self.respond(409, error('CONFLICT'))
            if self.test_resume_proofs.get(data['proof']) != binding:
                return self.respond(403, error('HUMAN_PROOF_REQUIRED'))
            del self.test_resume_proofs[data['proof']]
            Handler.resumptions.append(session_id)
            body = dict(fixture['response'], id='resumed-'+str(len(self.resumptions)), state='starting')
            return success(201, body)

        if fixture['path'] == '/v1/sessions/{id}/interrupt':
            session_id = url.path.split('/')[3]
            if session_id != 'fixture':
                return self.respond(404, error('NOT_FOUND'))
            with self.lease_lock:
                lease = Handler.lease
                if lease is None or lease['_principal'] != principal or self.headers.get('X-Anpai-Lease') != lease['lease_id'] or self.headers.get('X-Anpai-Fence') != str(lease['generation']):
                    return self.respond(409, error('CONFLICT'))
                active = next((t for t in self.turns.values() if t['session_id'] == session_id and t['state'] == 'running'), None)
                if active is None:
                    return self.respond(409, error('CONFLICT'))
                active['state'] = 'cancel_pending'
                return success(201, dict(fixture['response'], state='busy'))

        if fixture['path'] == '/v1/sessions/{id}/turns/{turn_id}':
            session_id, turn_id = url.path.split('/')[3], url.path.split('/')[5]
            turn = self.turns.get(turn_id)
            if session_id != 'fixture' or turn is None or turn['session_id'] != session_id:
                return self.respond(404, error('NOT_FOUND'))
            return self.respond(200, turn)

        if fixture['path'] in ('/v1/actions', '/v1/plugins/{id}/actions/{action}') and method == 'post':
            if fixture['path'].startswith('/v1/plugins/'):
                parts = url.path.split('/')
                if data['target'] != {'kind':'plugin','plugin_id':parts[3]} or data['action'] != parts[5]:
                    return self.respond(409, error('CONFLICT'))
            if data['target']['kind'] == 'core' and data['action'] == 'workspace.init':
                effect, outcome, status, shadow, executed, decision = 'local', 'allow', 'succeeded', False, True, None
                output = {'path':'fixture/output.txt','sha256':'a'*64}
            elif data['target'] == {'kind':'plugin','plugin_id':'fixture'} and data['action'] == 'fixture':
                effect, outcome, status, shadow, executed, decision, output = 'external', 'decision', 'awaiting_decision', True, False, 'fixture', None
            else:
                return self.respond(404, error('NOT_FOUND'))
            action = {'id':'action-'+str(len(self.actions)+1), **data, 'effect':effect, 'outcome':outcome,
                      'status':status, 'shadow':shadow, 'executed':executed, 'output_ref':output,
                      'decision_id':decision, 'created_at':'2026-11-09T00:00:00Z'}
            self.actions[action['id']] = action
            return success(201, action)
        if fixture['path'] == '/v1/actions/{id}':
            action = self.actions.get(url.path.rsplit('/', 1)[1])
            return self.respond(200, action) if action else self.respond(404, error('NOT_FOUND'))

        if fixture['path'] == '/v1/content' and method == 'post':
            digest = hashlib.sha256(data['text'].encode('utf-8')).hexdigest()
            ref = {'path': 'bodies/' + digest + '.txt', 'sha256': digest}
            item = self.contents.setdefault(digest, {'body_ref': ref, 'text': data['text'], 'media_type': 'text/plain', 'owners': set()})
            item['owners'].add(principal)
            return success(201, ref)
        if fixture['path'] == '/v1/content/{sha256}':
            item = self.contents.get(url.path.rsplit('/', 1)[1])
            if item is None:
                return self.respond(404, error('NOT_FOUND'))
            if principal not in item['owners']:
                return self.respond(403, error('FORBIDDEN'))
            return self.respond(200, {k: item[k] for k in ('body_ref', 'text', 'media_type')})
        if fixture['path'] == '/v1/sessions/{id}/messages':
            session_id = url.path.split('/')[3]
            if session_id != 'fixture':
                return self.respond(404, error('NOT_FOUND'))
            if principal != 'owner':
                return self.respond(403, error('FORBIDDEN'))
            if method == 'get':
                query = parse_qs(url.query)
                after = int(query.get('after', ['0'])[0])
                limit = int(query.get('limit', ['50'])[0])
                remaining = [item for item in self.messages if item['seq'] > after]
                page = remaining[:limit]
                return self.respond(200, {'items': page, 'next_after': page[-1]['seq'] if len(remaining) > limit else None})
            with self.lease_lock:
                lease = Handler.lease
                if lease is None or lease['_principal'] != principal or self.headers.get('X-Anpai-Lease') != lease['lease_id'] or self.headers.get('X-Anpai-Fence') != str(lease['generation']):
                    return self.respond(409, error('CONFLICT'))
                if 'images' in data:
                    return self.respond(409, error('IMAGE_CAPABILITY_CHANGED'))
                item = self.contents.get(data['body_ref']['sha256'])
                if item is None or principal not in item['owners'] or item['body_ref'] != data['body_ref']:
                    return self.respond(403, error('FORBIDDEN'))
                if not item['text'].strip():
                    return self.respond(400, error('INVALID_REQUEST'))
                if any(entry['message']['mid'] == data['mid'] for entry in self.messages):
                    return self.respond(409, error('CONFLICT'))
                if any(t['state'] in ('running', 'cancel_pending', 'unknown') for t in self.turns.values()):
                    return self.respond(409, error('TURN_STOP_UNCONFIRMED'))
                message = dict(data, **{'from': 'fixture-human', 'trust': 'owner', 'hop': 0})
                self.messages.append({'seq': len(self.messages)+1, 'session_id': session_id, 'created_at': '2026-11-09T00:00:00Z', 'message': message})
                turn = {'id':'turn-'+str(len(self.messages)), 'session_id':session_id, 'state':'running', 'started_at':'2026-11-09T00:00:00Z'}
                self.turns[turn['id']] = turn
                return success(201, {'message':message, 'turn':turn})
        if fixture['path'] == '/v1/auth/browser':
            return self.respond(200, {'expires_in':300}, {'Set-Cookie':'anpai_browser=fixture-ws-only; HttpOnly; SameSite=Strict; Path=/v1; Max-Age=300'})
        if fixture['path'] == '/v1/stream/events':
            query = parse_qs(url.query)
            epoch = query.get('epoch', ['fixture'])[0]
            after = int(query.get('after', ['0'])[0])
            limit = int(query.get('limit', ['50'])[0])
            if epoch != 'fixture':
                return self.respond(410, error('CURSOR_EXPIRED'))
            events = json.loads((ROOT / 'ws.fixtures.json').read_text())['positive']
            if after > events[-1]['seq']:
                return self.respond(400, error('INVALID_REQUEST'))
            remaining = [e for e in events if e['seq'] > after]
            page = remaining[:limit]
            return self.respond(200, {'items': page, 'next_after': page[-1]['seq'] if len(remaining) > limit else None})
        if fixture['path'].endswith('/answer'):
            decision_id = url.path.split('/')[3]
            binding = self.test_proofs.get(data['proof'])
            if decision_id in self.answered:
                return self.respond(409, error('CONFLICT'))
            if data['answer'] not in fixture['response']['options']:
                return self.respond(400, error('INVALID_REQUEST'))
            if binding != (principal, decision_id, data['answer']):
                return self.respond(403, error('HUMAN_PROOF_REQUIRED'))
            del self.test_proofs[data['proof']]
            self.answered.add(decision_id)
            body = dict(fixture['response'], answer=data['answer'])
            return success(201, body)
        status = int(next(iter(operation['responses'])))
        return success(status, fixture['response']) if cache_key is not None else self.respond(status, fixture['response'])

    @staticmethod
    def matches(template, path):
        a, b = template.split('/'), path.split('/')
        return len(a) == len(b) and all(x == y or x.startswith('{') and bool(y) for x, y in zip(a, b))

    def respond(self, status, value, headers=None):
        body = json.dumps(value).encode()
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_PATCH = handle_request

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=18761)
    args = parser.parse_args()
    ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()
