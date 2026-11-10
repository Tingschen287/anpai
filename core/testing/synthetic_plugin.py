"""Controllable stdio plugin for M3 fixtures. Not a product plugin and not a public API.

The host starts it from the manifest argv (no shell). It speaks NDJSON JSON-RPC on
stdio, takes commands from `--home`/cmd.json, and writes audit.jsonl with pid, method,
request id and byte counts only — never a body. The kick socket is AF_UNIX. This
process does not open a network connection.
"""
import json
import os
import select
import signal
import socket
import sys
from pathlib import Path

BAD = {
    'nonjson': b'nope\n',
    'version': b'{"jsonrpc":"1.0","id":2000}\n',
    'notification': b'{"jsonrpc":"2.0","method":"event.emit","params":{}}\n',
    'batch': b'[]\n',
    'wrong_id': b'{"jsonrpc":"2.0","id":999,"result":{"accepted":true}}\n',
    'reverse': b'{"jsonrpc":"2.0","id":2000,"method":"shutdown","params":{}}\n',
    'duplicate': None,
}


def _home():
    args = sys.argv[1:]
    if '--home' not in args:
        sys.exit(2)
    return Path(args[args.index('--home') + 1])


class Peer:
    def __init__(self, home):
        self.home = home
        self.cmd_path = home / 'cmd.json'
        self.audit_path = home / 'audit.jsonl'
        self.cmd = json.loads(self.cmd_path.read_text(encoding='utf-8'))
        self.seen_seq = 0
        self.reading = True
        self.flood = None
        (home / 'pid').write_text(str(os.getpid()), encoding='ascii')
        if self.cmd.get('record_argv'):
            (home / 'argv.json').write_text(json.dumps(sys.argv), encoding='utf-8')
        kick = home / 'kick.sock'
        kick.unlink(missing_ok=True)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(str(kick))
        self.sock.setblocking(False)
        self.stdin = sys.stdin.buffer
        self.buf = b''

    def audit(self, event, method, rid, nbytes, **extra):
        row = {'pid': os.getpid(), 'event': event, 'method': method, 'id': rid, 'bytes': nbytes}
        for key, value in extra.items():
            if key == 'message' and (not isinstance(value, str) or not value.isascii() or len(value) > 40):
                row['message_len'] = len(value) if isinstance(value, str) else None
            else:
                row[key] = value
        fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(row, ensure_ascii=True) + '\n').encode())
        finally:
            os.close(fd)

    def send(self, obj, split=None):
        raw = (json.dumps(obj, ensure_ascii=False) + '\n').encode()
        method = obj.get('method') or ('result' if 'result' in obj else 'error')
        self.audit('tx', method, obj.get('id'), len(raw) - 1)
        out = sys.stdout.buffer
        if split if split is not None else self.cmd.get('split'):
            for byte in raw:
                os.write(1, bytes((byte,)))
        else:
            out.write(raw)
            out.flush()

    def emit(self, item, split=False):
        self.send({'jsonrpc': '2.0', 'id': item['id'], 'method': 'event.emit', 'params': {
            'source': item['source'], 'sender_id': item['sender_id'],
            'dedupe_key': item['dedupe_key'], 'raw_text': item['raw_text']}}, split)

    def reload(self):
        self.cmd = json.loads(self.cmd_path.read_text(encoding='utf-8'))
        seq = self.cmd.get('emit_seq', 0)
        if seq != self.seen_seq:
            self.seen_seq = seq
            for item in self.cmd.get('emits') or []:
                self.emit(item, split=self.cmd.get('split', False))
        if self.cmd.get('on_initialize') == 'flood_out':
            self.flood = 1
        elif self.cmd.get('on_initialize') == 'flood_err':
            self.flood = 2

    def reply_init(self):
        self.send({'jsonrpc': '2.0', 'id': self._init_id, 'result': {
            'protocol_version': 1, 'capabilities': ['events']}})

    def oversize(self):
        # Byte length, not character length: 400k CJK code points exceed the 1 MiB line cap.
        text = '中' * 400000
        raw = (json.dumps({'jsonrpc': '2.0', 'id': 2000, 'method': 'event.emit', 'params': {
            'source': 'synthetic', 'sender_id': 'u', 'dedupe_key': 'oversize', 'raw_text': text}},
            ensure_ascii=False) + '\n').encode()
        self.audit('tx', 'event.emit', 2000, len(raw) - 1)
        sys.stdout.buffer.write(raw)
        sys.stdout.buffer.flush()

    def bad(self):
        name = self.cmd.get('bad') or 'nonjson'
        if name == 'duplicate':
            item = {'id': 2000, 'source': 'synthetic', 'sender_id': 'u', 'dedupe_key': 'dup', 'raw_text': 'x'}
            self.emit(item)
            self.emit(item)
            return
        raw = BAD[name]
        self.audit('tx', 'bad', None, len(raw))
        sys.stdout.buffer.write(raw)
        sys.stdout.buffer.flush()

    def on_init(self, req):
        self._init_id = req.get('id')
        mode = self.cmd.get('on_initialize', 'ok')
        if mode == 'hang':
            return
        if mode == 'crash':
            sys.exit(17)
        if mode == 'preinit':
            self.emit({'id': 2000, 'source': 'synthetic', 'sender_id': 'u', 'dedupe_key': 'pre', 'raw_text': 'x'})
            return
        self.reply_init()
        if mode == 'noread':
            self.reading = False
        elif mode == 'flood_out':
            self.flood = 1
        elif mode == 'flood_err':
            self.flood = 2
        elif mode == 'split':
            one = {'id': 2000, 'source': 'synthetic', 'sender_id': 'u', 'dedupe_key': 's1', 'raw_text': '分片'}
            two = {'id': 2001, 'source': 'synthetic', 'sender_id': 'u', 'dedupe_key': 's2', 'raw_text': '粘包'}
            raw = (json.dumps({'jsonrpc': '2.0', 'id': one['id'], 'method': 'event.emit', 'params': {
                'source': one['source'], 'sender_id': one['sender_id'], 'dedupe_key': one['dedupe_key'],
                'raw_text': one['raw_text']}}, ensure_ascii=False) + '\n').encode()
            raw += (json.dumps({'jsonrpc': '2.0', 'id': two['id'], 'method': 'event.emit', 'params': {
                'source': two['source'], 'sender_id': two['sender_id'], 'dedupe_key': two['dedupe_key'],
                'raw_text': two['raw_text']}}, ensure_ascii=False) + '\n').encode()
            self.audit('tx', 'event.emit', 2000, len(raw))
            for byte in raw:
                os.write(1, bytes((byte,)))
        elif mode == 'oversize':
            self.oversize()
        elif mode == 'bad':
            self.bad()
        elif self.cmd.get('emit_after_init'):
            self.reload()

    def on_request(self, req):
        method, rid = req.get('method'), req.get('id')
        if method == 'shutdown':
            mode = self.cmd.get('on_shutdown', 'ok')
            if mode == 'hang':
                return
            if mode == 'emit':
                self.emit({'id': 2002, 'source': 'synthetic', 'sender_id': 'u', 'dedupe_key': 'late', 'raw_text': 'x'})
            self.send({'jsonrpc': '2.0', 'id': rid, 'result': {'accepted': True}})
            sys.exit(0)
        if self.cmd.get('on_request') == 'hang':
            return
        self.send({'jsonrpc': '2.0', 'id': rid, 'result': {'output_ref': {
            'path': 'fixture/output.txt', 'sha256': 'a' * 64}}})

    def on_response(self, msg):
        err = msg.get('error')
        if err:
            message = err.get('message') if isinstance(err, dict) else None
            code = err.get('code') if isinstance(err, dict) else None
            self.audit('err', None, msg.get('id'), 0, code=code, message=message)
        else:
            result = msg.get('result') if isinstance(msg.get('result'), dict) else {}
            accepted = result.get('accepted')
            self.audit('ok', None, msg.get('id'), 0, accepted=accepted if isinstance(accepted, bool) else None)

    def handle(self, line):
        self.audit('rx', None, None, len(line))
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            return
        if 'method' in msg:
            self.audit('rx', msg.get('method'), msg.get('id'), len(line))
            if msg.get('method') == 'initialize':
                self.on_init(msg)
            else:
                self.on_request(msg)
        else:
            self.on_response(msg)

    def run(self):
        while True:
            if self.flood:
                os.write(self.flood, b'x' * 4096)
            watch = [self.sock] + ([self.stdin] if self.reading else [])
            ready, _, _ = select.select(watch, [], [], 0.05 if self.flood else None)
            if self.sock in ready:
                try:
                    self.sock.recv(64)
                except BlockingIOError:
                    pass
                self.reload()
            if self.reading and self.stdin in ready:
                chunk = os.read(self.stdin.fileno(), 65536)
                if not chunk:
                    return
                self.buf += chunk
                if len(self.buf) > 2 << 20:
                    sys.exit(75)
                while b'\n' in self.buf:
                    line, self.buf = self.buf.split(b'\n', 1)
                    self.handle(line.decode('utf-8', 'replace'))


def main():
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    Peer(_home()).run()


if __name__ == '__main__':
    main()
