"""Test-only observations at call boundaries and CPython network/process audit exits."""
import asyncio
from pathlib import Path
import socket
import subprocess
import sys
import threading


class ProbeHit(RuntimeError):
    pass


class Effects:
    def __init__(self, fixture):
        self.fixture, self.calls = fixture, []
        self.lock = threading.Lock()
        self.local = threading.local()
        self.entries = {}
        backend = fixture.tm.backend
        host = backend.m3.host
        for name in ('request', '_request', '_send', 'start'):
            self.wrap(host, name, 'plugin.' + name)
        for cli, driver in backend.connectors.items():
            for name in ('start', 'resume', 'send'):
                self.wrap(driver, name, 'connector.' + cli + '.' + name)
        self.wrap(backend.action_gate, 'save_draft', 'draft.save')
        # Accepted HTTP/WS sockets only send responses; outbound connections,
        # datagrams and all stdlib subprocess paths emit these audit events.
        sys.addaudithook(self.audit)

    def record(self, kind, args=()):
        checking = getattr(self.local, 'checking', None)
        if checking is not None:
            checking.append(kind)
            raise ProbeHit(kind)
        item = {'kind': kind}
        if kind == 'plugin._send' and len(args) == 2:
            packet = args[1]
            if (isinstance(packet, dict) and set(packet) == {'jsonrpc', 'id', 'result'}
                    and packet['jsonrpc'] == '2.0'
                    and type(packet['id']) is int and packet['result'] == {'accepted': True}):
                item['event_ack_id'] = packet['id']
        if kind == 'socket.sendto' and args[0].family == socket.AF_UNIX and isinstance(args[1], str):
            address = Path(args[1])
            if address.name == 'kick.sock' and address.parent.parent == self.fixture.plugins:
                item['synthetic_kick'] = True
        if kind == 'subprocess.Popen' and len(args) >= 2:
            item['argv'] = list(args[1])
        if kind.startswith('connector.') and args:
            value = args[0]
            session = value if isinstance(value, dict) else getattr(value, 'session', {})
            item['origin'] = session.get('origin')
        with self.lock:
            self.calls.append(item)

    def wrap(self, obj, name, kind):
        original = getattr(obj, name)
        if asyncio.iscoroutinefunction(original):
            async def call(*args, **kwargs):
                self.record(kind, args)
                return await original(*args, **kwargs)
        else:
            def call(*args, **kwargs):
                self.record(kind, args)
                return original(*args, **kwargs)
        setattr(obj, name, call)
        self.entries[kind] = call

    def audit(self, event, args):
        if event in ('socket.connect', 'socket.sendto', 'socket.sendmsg', 'socket.getaddrinfo',
                     'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo',
                     'subprocess.Popen', 'os.system',
                     'os.posix_spawn', 'os.spawn', 'os.exec', 'os.fork', 'os.forkpty'):
            self.record(event, args)

    def selftest(self):
        checked = {}
        operations = dict(self.entries)
        operations.update({'socket.connect': lambda: self.connect_test(),
                           'subprocess.Popen': lambda: subprocess.Popen([sys.executable, '-c', 'pass'])})
        operations['socket.sendto'] = lambda: self.datagram_test(False)
        if hasattr(socket.socket, 'sendmsg'):
            operations['socket.sendmsg'] = lambda: self.datagram_test(True)
        operations['socket.getaddrinfo'] = lambda: socket.getaddrinfo('127.0.0.1', 0)
        for kind, call in operations.items():
            observed = []
            self.local.checking = observed
            try:
                if asyncio.iscoroutinefunction(call):
                    asyncio.run(call())
                else:
                    call()
            except ProbeHit:
                pass  # Raised only AFTER the real instrumented boundary was counted.
            finally:
                del self.local.checking
            if observed != [kind]:
                raise AssertionError('effect probe selftest: ' + kind)
            checked[kind] = len(observed)
        return checked

    @staticmethod
    def connect_test():
        with socket.socket() as sock:
            sock.connect(('127.0.0.1', 0))  # audit aborts before any connection

    @staticmethod
    def datagram_test(message):
        with socket.socket(type=socket.SOCK_DGRAM) as sock:
            if message:
                sock.sendmsg([b'probe'], [], 0, ('127.0.0.1', 0))
            else:
                sock.sendto(b'probe', ('127.0.0.1', 0))

    def snapshot(self):
        with self.lock:
            return list(self.calls)
