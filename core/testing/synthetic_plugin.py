"""Offline stdio peer controlled by private cmd.json + AF_UNIX kick.sock.

No inherited accounts, network or actions. Audit contains only protocol metadata.
"""
import json
import os
from pathlib import Path
import select
import signal
import socket
import sys

BAD = {
    'nonjson': b'nope\n', 'version': b'{"jsonrpc":"1.0","id":2000}\n',
    'notification': b'{"jsonrpc":"2.0","method":"event.emit","params":{}}\n',
    'batch': b'[]\n', 'wrong_id': b'{"jsonrpc":"2.0","id":999,"result":{}}\n',
    'reverse': b'{"jsonrpc":"2.0","id":2000,"method":"shutdown","params":{}}\n',
}


class Peer:
    def __init__(self, home):
        if os.environ.get('LC_ALL') != 'C':
            raise RuntimeError('fixture requires LC_ALL=C')
        self.home, self.buf = home, b''
        self.cfg = json.loads((home / 'cmd.json').read_text())
        # The file survives a service restart. Only kicks for this peer may emit.
        self.seq = self.cfg.get('emit_seq', 0)
        self.reading, self.flood = True, None
        (home / 'pid').write_text(str(os.getpid()))
        # argv are synthetic literals. Never evaluate shell metacharacters.
        (home / 'argv.json').write_text(json.dumps(sys.argv))
        path = home / 'kick.sock'
        path.unlink(missing_ok=True)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(str(path))

    def audit(self, event, method=None, rid=None, size=0, **extra):
        row = dict(pid=os.getpid(), event=event, method=method, id=rid, bytes=size, **extra)
        fd = os.open(self.home / 'audit.jsonl', os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(row) + '\n').encode())
        finally:
            os.close(fd)

    def write(self, raw):
        chunks = (raw[i:i+1] for i in range(len(raw))) if self.cfg.get('split') else (raw,)
        for chunk in chunks:
            view = memoryview(chunk)
            while view:
                view = view[os.write(1, view):]

    def send(self, value):
        raw = (json.dumps(value, ensure_ascii=False) + '\n').encode()
        self.audit('tx', value.get('method'), value.get('id'), len(raw))
        self.write(raw)

    def emit(self, item):
        self.send(dict(jsonrpc='2.0', id=item['id'], method=item.get('method', 'event.emit'),
                       params=item.get('params', {k: item[k] for k in
                           ('source', 'sender_id', 'dedupe_key', 'raw_text') if k in item})))

    def reload(self):
        self.cfg = json.loads((self.home / 'cmd.json').read_text())
        for key, fd in (('stdout_text', 1), ('stderr_text', 2)):
            if key in self.cfg:
                raw = self.cfg[key].encode()
                for chunk in ([raw[:len(raw)//2], raw[len(raw)//2:]] if self.cfg.get('split') else [raw]):
                    os.write(fd, chunk)
        if self.seq != self.cfg.get('emit_seq', 0):
            self.seq = self.cfg['emit_seq']
            for item in self.cfg.get('emits', []):
                self.emit(item)
        mode = self.cfg.get('mode')
        if mode == 'sticky':
            self.write(b''.join((json.dumps(dict(jsonrpc='2.0', id=2500+i, method='event.emit', params=dict(
                source='S', sender_id='U', dedupe_key='sticky'+str(i), raw_text='粘包')), ensure_ascii=False)+'\n').encode()
                for i in range(2)))
        if mode == 'crash':
            sys.exit(17)
        if mode == 'noread':
            self.reading = False
            self.audit('noread')
        if mode in ('flood_out', 'flood_err'):
            self.flood = 1 if mode == 'flood_out' else 2
        if mode == 'oversize':
            self.emit(dict(id=2100, source='synthetic', sender_id='U', dedupe_key='huge', raw_text='中' * 400000))
        if mode == 'bad':
            self.write(BAD[self.cfg.get('bad', 'nonjson')])
        if mode == 'duplicate':
            item = dict(id=2200, source='synthetic', sender_id='U', dedupe_key='dup', raw_text='x')
            self.emit(item)
            self.emit(item)

    def handle(self, line):
        msg = json.loads(line)
        method, rid = msg.get('method'), msg.get('id')
        self.audit('rx', method, rid, len(line))
        if method == 'initialize':
            mode = self.cfg.get('on_initialize', 'ok')
            if mode == 'hang':
                return
            if mode == 'crash':
                sys.exit(17)
            if mode == 'preinit':
                self.emit(dict(id=2300, source='synthetic', sender_id='U', dedupe_key='pre', raw_text='x'))
                return
            self.send(dict(jsonrpc='2.0', id=rid, result={'protocol_version': 1, 'capabilities': ['events']}))
            self.reload()
        elif method == 'shutdown':
            if self.cfg.get('on_shutdown') == 'hang':
                return
            if self.cfg.get('on_shutdown') == 'emit':
                self.emit(dict(id=2400, source='synthetic', sender_id='U', dedupe_key='late', raw_text='x'))
            self.send(dict(jsonrpc='2.0', id=rid, result={'accepted': True}))
            sys.exit(0)
        elif method:
            if self.cfg.get('on_request') != 'hang':
                self.send(dict(jsonrpc='2.0', id=rid, result={'accepted': True}))
        else:
            error = msg.get('error', {})
            result = msg.get('result', {})
            self.audit('err' if error else 'ok', rid=rid, code=error.get('code'),
                       conflict=error.get('message') == 'CONFLICT', accepted=result.get('accepted') is True)

    def run(self):
        while True:
            if self.flood:
                os.write(self.flood, b'x' * 4096)
            ready, _, _ = select.select([self.sock] + ([0] if self.reading else []), [], [], .01 if self.flood else None)
            if self.sock in ready:
                self.sock.recv(64)
                self.reload()
            if 0 in ready:
                chunk = os.read(0, 65536)
                if not chunk:
                    return
                self.buf += chunk
                while b'\n' in self.buf:
                    line, self.buf = self.buf.split(b'\n', 1)
                    self.handle(line)


if __name__ == '__main__':
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    Peer(Path(sys.argv[sys.argv.index('--home') + 1])).run()
