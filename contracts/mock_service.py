"""Fixture HTTP server for UI work; no real actions, identity or connector backend."""
import argparse
import json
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

    def log_message(self, *_):
        pass

    def handle_request(self):
        from urllib.parse import urlsplit, parse_qs
        url = urlsplit(self.path)
        if self.headers.get('Authorization') != 'Bearer ' + self.token:
            return self.respond(401, error('UNAUTHENTICATED'))
        if self.headers.get('Origin') not in (None, 'http://127.0.0.1:18761'):
            return self.respond(403, error('FORBIDDEN'))
        method = self.command.lower()
        fixture = next((f for f in FIXTURES if f['method'] == method and
                        self.matches(f['path'], url.path)), None)
        if fixture is None:
            return self.respond(404, error('NOT_FOUND'))
        operation = API['paths'][fixture['path']][method]
        try:
            for param in operation['parameters']:
                if param['in'] == 'query':
                    raw = parse_qs(url.query).get(param['name'], [None])[0]
                    if raw is not None:
                        validate(param['schema'], int(raw) if param['schema'].get('type') == 'integer' else raw)
                elif param['in'] == 'header' and param.get('required'):
                    validate(param['schema'], self.headers.get(param['name']))
            data = None
            if 'requestBody' in operation:
                data = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
                validate(operation['requestBody']['content']['application/json']['schema'], data)
        except Exception:
            return self.respond(400, error('INVALID_REQUEST'))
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
            return self.respond(403, error('HUMAN_PROOF_REQUIRED'))
        if method != 'get':
            key = (method, url.path, self.headers['Idempotency-Key'])
            fingerprint = json.dumps(data, sort_keys=True)
            if key in self.cache and self.cache[key] != fingerprint:
                return self.respond(409, error('IDEMPOTENCY_CONFLICT'))
            self.cache[key] = fingerprint
        status = int(next(iter(operation['responses'])))
        return self.respond(status, fixture['response'])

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
