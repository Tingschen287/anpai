"""Loopback service. Business authorization and transactions belong to the backend."""
import errno
import fcntl
import hmac
import json
import os
import re
import secrets
import socket
import stat
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import websocket
from .events import APIError, MemoryEvents

MAX_BODY = 1024 * 1024
SPEC = Path(__file__).resolve().parents[2] / 'contracts' / 'openapi.json'
_PAGE = [
    {'name': 'after', 'in': 'query', 'schema': {'type': 'integer', 'maximum': 2**63 - 1}},
    {'name': 'limit', 'in': 'query', 'schema': {'type': 'integer', 'minimum': 1, 'maximum': 100}},
]
SCORECARD_PATHS = {'/v1/runs/{id}/scorecard': {'get': {'operationId': 'get_run_scorecard'}}}
INBOX_PATHS = {
    '/v1/inbox/{bot_id}/items': {'get': {'operationId': 'get_inbox_items', 'parameters': _PAGE}},
    '/v1/inbox/{bot_id}/resume': {'post': {'operationId': 'post_inbox_resume',
        'parameters': [{'name': 'Idempotency-Key', 'in': 'header', 'required': True, 'schema': {'minLength': 1}}],
        'requestBody': {'required': True}}},
}


_IDEMPOTENCY = {'name': 'Idempotency-Key', 'in': 'header', 'required': True, 'schema': {'minLength': 1}}
_NO_BINDING_WRITE = {method: {'operationId': 'reject_thread_binding_write'}
                     for method in ('post', 'put', 'patch', 'delete')}
BINDING_PATHS = {
    '/v1/events/{id}/assign': {'post': {'operationId': 'post_event_assign',
        'parameters': [_IDEMPOTENCY], 'requestBody': {'required': True}}},
    '/v1/thread-bindings': _NO_BINDING_WRITE,
    '/v1/thread-bindings/{id}': {**_NO_BINDING_WRITE, 'get': {'operationId': 'get_thread_binding'}},
    '/v1/thread-bindings/{id}/revoke': {'post': {'operationId': 'post_thread_binding_revoke',
        'parameters': [_IDEMPOTENCY], 'requestBody': {'required': True}}},
    '/v1/thread-bindings/{id}/deliveries': {**_NO_BINDING_WRITE,
        'get': {'operationId': 'get_thread_deliveries', 'parameters': _PAGE}},
}
RUN_RESOLUTION_PATHS = {
    '/v1/runs/{id}/resolution': {
        'get': {'operationId': 'get_run_resolution'},
        'post': {'operationId': 'post_run_resolution', 'parameters': [_IDEMPOTENCY],
                 'requestBody': {'required': True}},
    },
}
OWNER_REVIEW_PATHS = {
    '/v1/tasks/{id}/owner-review': {'post': {'operationId': 'post_task_owner_review',
        'parameters': [_IDEMPOTENCY], 'requestBody': {'required': True}}},
    '/v1/tasks/{id}/owner-reviews': {'get': {'operationId': 'get_task_owner_reviews', 'parameters': _PAGE}},
}
SUPERVISOR_PATHS = {
    '/v1/supervisor/tools': {'post': {'operationId': 'post_supervisor_tool',
                                    'requestBody': {'required': True}}},
    '/v1/connectors/{id}/supervisor-capability': {'get': {'operationId': 'get_supervisor_capability'}},
}
DISPATCH_PATHS = {
    '/v1/tasks/{id}/dispatch': {'post': {'operationId': 'post_task_dispatch',
        'parameters': [_IDEMPOTENCY], 'requestBody': {'required': True}}},
    '/v1/runs/{id}/interrupt': {'post': {'operationId': 'post_run_interrupt',
        'parameters': [_IDEMPOTENCY], 'requestBody': {'required': True}}},
    '/v1/tasks/{id}/dispatch-blocks': {'get': {'operationId': 'get_task_dispatch_blocks', 'parameters': [
        {'name': 'request_id', 'in': 'query', 'schema': {'minLength': 1}},
        {'name': 'after', 'in': 'query', 'schema': {'type': 'integer', 'maximum': 2**63 - 1}},
        {'name': 'limit', 'in': 'query', 'schema': {'type': 'integer', 'minimum': 1, 'maximum': 100}},
    ]}},
    '/v1/dispatch/rules': {
        'get': {'operationId': 'get_dispatch_rules'},
        'put': {'operationId': 'put_dispatch_rules', 'parameters': [_IDEMPOTENCY,
            {'name': 'If-Match', 'in': 'header', 'required': True, 'schema': {'minLength': 1}}],
            'requestBody': {'required': True}},
    },
}


def operation_paths(api):
    """The service and backend share contract paths and local extensions."""
    return {**api['paths'], **INBOX_PATHS, **DISPATCH_PATHS, **SUPERVISOR_PATHS,
            **SCORECARD_PATHS, **RUN_RESOLUTION_PATHS, **BINDING_PATHS, **OWNER_REVIEW_PATHS}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def private_file(path):
    flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise OSError('unsafe runtime file')
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


class LocalService:
    """Only binds IPv4 loopback. Call start(), then close() when finished.

    backend.handle(operation_id, path_params, query, body, headers) returns
    (HTTP status, JSON value). It must authorize callers, validate business
    inputs, and perform idempotency/concurrency checks in its transaction.
    The event source supplies snapshot() and page(after, limit, epoch) from
    the same transactional event history. MemoryEvents is for tests only.
    """

    def __init__(self, data_dir, backend=None, events=None, port=0,
                 allowed_origins=None, cookie_ttl=300, spec_path=SPEC, fallback_port=False):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.backend = backend
        self.events = events if events is not None else MemoryEvents()
        self.port = port
        self.fallback_port = fallback_port
        self._default_origins = allowed_origins is None
        self.allowed_origins = None if allowed_origins is None else set(allowed_origins)
        if not 0 < cookie_ttl <= 300:
            raise ValueError('cookie lifetime must be between 0 and 300 seconds')
        self.cookie_ttl = cookie_ttl
        self.api = json.loads(Path(spec_path).read_text(encoding='utf-8'))
        self._routes = []
        paths = operation_paths(self.api) if Path(spec_path) == SPEC else self.api['paths']
        for path, methods in paths.items():
            fields = re.findall(r'\{([^{}]+)\}', path)
            pattern = re.escape(path)
            for field in fields:
                pattern = pattern.replace(re.escape('{' + field + '}'), '([^/]+)')
            self._routes.append((re.compile('^' + pattern + '$'), fields, methods))
        # More specific static paths must win over /{id} paths.
        self._routes.sort(key=lambda route: len(route[1]))
        self._lock_fd = None
        self._port_identity = None
        self._server = None
        self._thread = None
        self._stop = threading.Event()
        self._cookies = {}
        self._cookie_keys = {}
        self._cookie_lock = threading.Lock()
        self._connections = set()
        self._connections_lock = threading.Lock()

    def start(self):
        if self._server is not None:
            raise RuntimeError('service already started')
        run = self.data_dir / 'run'
        run.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory_fd = os.open(run, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
        try:
            if os.fstat(directory_fd).st_uid != os.geteuid():
                raise OSError('runtime directory has wrong owner')
            os.fchmod(directory_fd, 0o700)
        finally:
            os.close(directory_fd)
        fd = private_file(run / 'service.lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise RuntimeError('data directory already has a service') from exc
        self._lock_fd = fd
        self._port_identity = None
        try:
            candidates = [self.port]
            if self.fallback_port and self.port > 0:
                candidates += list(range(self.port + 1, min(self.port + 20, 65535) + 1)) + [0]
            server = None
            for index, candidate in enumerate(candidates):
                try:
                    server = ThreadingHTTPServer(('127.0.0.1', candidate), Handler)
                    break
                except OSError as exc:
                    if exc.errno != errno.EADDRINUSE or index == len(candidates) - 1:
                        raise
            server.daemon_threads = False
            server.service = self
            self._server = server
            self.address = server.server_address
            self.authority = '%s:%s' % self.address
            self.origin = 'http://' + self.authority
            if self._default_origins:
                self.allowed_origins = {self.origin}
            self._stop.clear()
            with self._cookie_lock:
                self._cookies.clear()
                self._cookie_keys.clear()
            self.token = secrets.token_urlsafe(32)
            register = getattr(self.backend, 'set_window_redaction_value', None)
            if register is not None:
                register(self.token)
            token_fd = private_file(run / 'token')
            try:
                os.ftruncate(token_fd, 0)
                os.write(token_fd, (self.token + '\n').encode('ascii'))
            finally:
                os.close(token_fd)
            port_fd = private_file(run / 'port')
            try:
                info = os.fstat(port_fd)
                self._port_identity = (info.st_dev, info.st_ino)
                os.ftruncate(port_fd, 0)
                data = ('%d\n' % self.address[1]).encode('ascii')
                view = memoryview(data)
                while view:
                    view = view[os.write(port_fd, view):]
                os.fsync(port_fd)
            finally:
                os.close(port_fd)
            self._thread = threading.Thread(target=server.serve_forever, daemon=True)
            self._thread.start()
            return self
        except BaseException:
            try:
                self._remove_port_file(run)
            finally:
                if self._server is not None:
                    self._server.server_close()
                    self._server = None
                os.close(fd)
                self._lock_fd = None
            raise

    def close(self):
        if self._server is None:
            return
        self._stop.set()
        self._server.shutdown()
        with self._connections_lock:
            for conn in tuple(self._connections):
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self._server.server_close()
        self._thread.join()
        self._server = None
        try:
            self._remove_port_file(self.data_dir / 'run')
        finally:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    def _remove_port_file(self, run):
        identity = self._port_identity
        self._port_identity = None
        if identity is None:
            return
        try:
            info = os.lstat(run / 'port')
        except FileNotFoundError:
            return
        if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == identity:
            try:
                os.unlink(run / 'port')
            except FileNotFoundError:
                pass

    def route(self, method, path):
        for pattern, fields, methods in self._routes:
            match = pattern.fullmatch(path)
            if match and method in methods:
                params = dict(zip(fields, map(unquote, match.groups())))
                if any(not value or '/' in value or '\x00' in value for value in params.values()):
                    break
                return methods[method], params
        raise APIError(404, 'NOT_FOUND')

    def authorize(self, handler, is_ws):
        headers = handler.headers
        if headers.get_all('Host', []) != [self.authority]:
            raise APIError(403, 'FORBIDDEN')
        origins = headers.get_all('Origin', [])
        if len(origins) > 1 or origins and origins[0] not in self.allowed_origins:
            raise APIError(403, 'FORBIDDEN')
        auth = headers.get_all('Authorization', [])
        if len(auth) > 1:
            raise APIError(401, 'UNAUTHENTICATED')
        if auth:
            authorization = auth[0].encode('latin-1')
            if hmac.compare_digest(authorization, ('Bearer ' + self.token).encode('ascii')):
                return None, False
            # A session credential is usable only with its matching session
            # header. Dropping that header cannot acquire window privileges.
            session = headers.get_all('X-Anpai-Session', [])
            authenticate = getattr(self.backend, 'authenticate_session', None)
            if (not is_ws and len(session) == 1 and session[0]
                    and hmac.compare_digest(authorization, ('Bearer ' + session[0]).encode('latin-1'))
                    and authenticate and authenticate(session[0])):
                return None, True
            raise APIError(401, 'UNAUTHENTICATED')
        if is_ws and origins == [self.origin]:
            cookie = SimpleCookie()
            try:
                values = headers.get_all('Cookie', [])
                if len(values) != 1:
                    raise ValueError('bad cookie')
                cookie.load(values[0])
                token = cookie['anpai_browser'].value
                with self._cookie_lock:
                    expires = self._cookies.get(token)
                if expires and time.monotonic() < expires:
                    return expires, False
            except (KeyError, ValueError):
                pass
        raise APIError(401, 'UNAUTHENTICATED')

    def browser_cookie(self, key):
        with self._cookie_lock:
            now = time.monotonic()
            token = self._cookie_keys.get(key)
            if token is None:
                token = secrets.token_urlsafe(32)
                self._cookies[token] = now + self.cookie_ttl
                self._cookie_keys[key] = token
            return token


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    rbufsize = 0
    server_version = 'Anpai'
    sys_version = ''

    def log_message(self, *_):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(5)
        svc = self.server.service
        with svc._connections_lock:
            svc._connections.add(self.connection)

    def finish(self):
        try:
            super().finish()
        finally:
            svc = self.server.service
            with svc._connections_lock:
                svc._connections.discard(self.connection)

    def respond(self, status, body, extra=None):
        data = encoded(body)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def body(self):
        lengths = self.headers.get_all('Content-Length', [])
        if self.headers.get_all('Transfer-Encoding', []) or len(lengths) > 1:
            raise APIError(400, 'INVALID_REQUEST')
        if not lengths:
            return None
        if len(lengths[0]) > 10 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise APIError(400, 'INVALID_REQUEST')
        length = int(lengths[0])
        if length > MAX_BODY:
            raise APIError(400, 'INVALID_REQUEST')
        if not length:
            return None
        try:
            raw = websocket.read_exact(self.connection, length)
            return json.loads(raw.decode('utf-8'), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except (UnicodeError, ValueError, EOFError, TimeoutError):
            raise APIError(400, 'INVALID_REQUEST') from None

    def parameters(self, operation, query):
        parameters = operation.get('parameters', [])
        if operation.get('x-anpai-strict-query') and query.keys() - {
                param['name'] for param in parameters if param['in'] == 'query'}:
            raise APIError(400, 'INVALID_REQUEST')
        for param in parameters:
            name, where = param['name'], param['in']
            if where == 'path':
                continue
            values = self.headers.get_all(name, []) if where == 'header' else query.get(name, [])
            if len(values) > 1 or (param.get('required') and not values):
                raise APIError(400, 'INVALID_REQUEST')
            if not values:
                continue
            value, schema = values[0], param.get('schema', {})
            if schema.get('type') == 'integer':
                # An enum is matched as the exact text the contract wrote. Anything else must be
                # a short run of digits, so an enormous number can never reach int() and every
                # malformed value stays a 400.
                choices = [str(item) for item in schema.get('enum', [])]
                valid = value in choices if choices else re.fullmatch(r'[0-9]{1,19}', value) is not None
                if not valid:
                    raise APIError(400, 'INVALID_REQUEST')
                number = int(value)
                if number < schema.get('minimum', 0) or number > schema.get('maximum', number):
                    raise APIError(400, 'INVALID_REQUEST')
            elif len(value) < schema.get('minLength', 0):
                raise APIError(400, 'INVALID_REQUEST')

    def request(self):
        svc = self.server.service
        try:
            target = urlsplit(self.path)
            if target.scheme or target.netloc or target.fragment or not target.path.startswith('/'):
                raise APIError(400, 'INVALID_REQUEST')
            is_ws = self.command == 'GET' and target.path == '/v1/stream'
            expires, session_callback = svc.authorize(self, is_ws)
            sessions = self.headers.get_all('X-Anpai-Session', [])
            if sessions:
                # Only a value the backend issued to a live session; it never adds window rights.
                check = getattr(svc.backend, 'authenticate_session', None)
                if is_ws or len(sessions) != 1 or check is None or check(sessions[0]) is None:
                    if self.command == 'POST' and target.path == '/v1/limits/reset':
                        runtime = getattr(svc.backend, 'm3', None)
                        if runtime is not None:
                            runtime.audit_limit_denial()  # never retain the untrusted credential
                    raise APIError(403, 'FORBIDDEN')
            operation, params = svc.route(self.command.lower(), target.path)
            op = operation['operationId']
            query = parse_qs(target.query, keep_blank_values=True)
            self.parameters(operation, query)
            # Declared duplicates were rejected above. The attempts route also checks all unknown keys.
            query = {key: values[0] for key, values in query.items()
                     if len(values) == 1 or op == 'get_schedule_attempts'}
            body = self.body()
            if operation.get('requestBody', {}).get('required') and body is None:
                raise APIError(400, 'INVALID_REQUEST')
            if sessions and op in ('post_BrowserAuth', 'get_stream_events', 'get_Snapshot'):
                raise APIError(403, 'FORBIDDEN')  # whole-ledger reads stay with the window
            if op == 'post_BrowserAuth':
                if self.headers.get_all('Origin', []) != [svc.origin]:
                    raise APIError(403, 'FORBIDDEN')
                token = svc.browser_cookie(self.headers['Idempotency-Key'])
                cookie = 'anpai_browser=%s; HttpOnly; SameSite=Strict; Secure; Path=/v1; Max-Age=%d' % (token, svc.cookie_ttl)
                return self.respond(200, {'expires_in': svc.cookie_ttl}, {'Set-Cookie': cookie})
            if op == 'get_stream_events':
                if 'bot' in query:
                    if svc.backend is not None:
                        return self.respond(*svc.backend.handle(op, params, query, body, self.headers))
                    raise APIError(501, 'NOT_IMPLEMENTED')
                return self.respond(200, svc.events.page(int(query.get('after', 0)), int(query.get('limit', 50)), query.get('epoch')))
            if op == 'get_Snapshot':
                return self.respond(200, svc.events.snapshot())
            if op == 'get_stream':
                return self.upgrade(query, expires)
            if svc.backend is None:
                if op == 'get_status':
                    return self.respond(200, {'service': 'anpai', 'contract_version': '1.0.0-draft.1',
                                              'connectors': [], 'plugins': [], 'tripped': False})
                if op in ('post_decisions_id_answer', 'post_session_resume', 'post_inbox_resume',
                          'post_run_interrupt', 'get_run_resolution', 'post_run_resolution',
                          'post_task_owner_review'):
                    raise APIError(403, 'HUMAN_PROOF_REQUIRED')
                raise APIError(501, 'NOT_IMPLEMENTED')
            auth = {'session_callback': True} if session_callback else {}
            status, result = svc.backend.handle(op, params, query, body, self.headers, **auth)
            return self.respond(status, result)
        except APIError as exc:
            self.respond(exc.status, {'error': {'code': exc.code, 'message': exc.message,
                                                'request_id': secrets.token_hex(16)}})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            self.respond(500, {'error': {'code': 'INTERNAL_ERROR', 'message': 'INTERNAL_ERROR',
                                         'request_id': secrets.token_hex(16)}})

    def upgrade(self, query, expires):
        svc = self.server.service
        if set(query) != {'epoch', 'after'}:
            raise APIError(400, 'INVALID_REQUEST')
        after = int(query['after'])
        svc.events.page(after, 1, query['epoch'])
        keys = self.headers.get_all('Sec-WebSocket-Key', [])
        accept = websocket.accept_key(keys[0]) if len(keys) == 1 else None
        connection = ','.join(self.headers.get_all('Connection', [])).lower().split(',')
        upgrades = self.headers.get_all('Upgrade', [])
        if (not accept or len(upgrades) != 1 or upgrades[0].lower() != 'websocket' or
                'upgrade' not in [part.strip() for part in connection] or
                self.headers.get_all('Sec-WebSocket-Version', []) != ['13']):
            raise APIError(400, 'INVALID_REQUEST')
        self.send_response(101, 'Switching Protocols')
        self.send_header('Upgrade', 'websocket')
        self.send_header('Connection', 'Upgrade')
        self.send_header('Sec-WebSocket-Accept', accept)
        self.end_headers()
        try:
            websocket.serve(self.connection, svc.events, query['epoch'], after, expires, svc._stop, encoded)
        finally:
            self.close_connection = True

    do_GET = do_POST = do_PUT = do_PATCH = request
