"""Real pipe peer: explicit modes, requests and acknowledgements, no timing sleeps."""
import json
import os
import signal
import subprocess
import sys
import time

mode = sys.argv[1]
waiting_action = None
next_event = 2000
def send(p):
    sys.stdout.buffer.write(json.dumps(p, ensure_ascii=False).encode() + b'\n')
    sys.stdout.buffer.flush()

def event(rid=2000, **changes):
    p = dict(source='synthetic', sender_id='u', raw_text='中文', dedupe_key='k')
    p.update(changes)
    return dict(jsonrpc='2.0', id=rid, method='event.emit', params=p)

for line in sys.stdin:
    req = json.loads(line)
    if 'method' not in req:
        if waiting_action is not None:
            send(dict(jsonrpc='2.0', id=waiting_action, result={'output_ref': {
                'path': 'denied' if 'error' in req else 'accepted', 'sha256': 'a' * 64}}))
            waiting_action = None
        continue
    method = req['method']
    if method == 'initialize':
        if mode == 'init_hang':
            signal.pause()
        if mode == 'crash':
            sys.exit(17)
        if mode == 'preinit':
            send(event())
            signal.pause()
        if mode == 'bad_init_result':
            send(dict(jsonrpc='2.0', id=req['id'], result={'accepted': True}))
            continue
        send(dict(jsonrpc='2.0', id=req['id'], result={
            'protocol_version': 1, 'capabilities': ['events', 'actions']}))
        if mode == 'noread':
            signal.pause()
        if mode == 'stderr':
            while True:
                os.write(2, b'password=secret\n' * 1000)
        if mode == 'valid_flood':
            os.write(1, b''.join((json.dumps(event(i)) + '\n').encode() for i in range(2000, 4000)))
        if mode == 'stdout':
            while True:
                os.write(1, b'x' * 4096)
        if mode == 'grandchild':
            child = subprocess.Popen([sys.executable, '-c', 'import signal; signal.pause()'])
            send(event(raw_text=str(child.pid)))
        if mode == 'env':
            send(event(raw_text=json.dumps({'env': dict(os.environ), 'argv': sys.argv[2:], 'pid': os.getpid()})))
        if mode == 'event':
            send(event())
        if mode == 'split':
            raw = (json.dumps(event(), ensure_ascii=False) + '\n' + json.dumps(event(2001)) + '\n').encode()
            for b in raw:
                os.write(1, bytes([b]))
        if mode == 'oversize':
            os.write(1, (json.dumps(event(raw_text='中' * 400000), ensure_ascii=False) + '\n').encode())
        bad = {
            'nonjson': b'nope\n', 'version': b'{"jsonrpc":"1.0","id":2000}\n',
            'notification': b'{"jsonrpc":"2.0","method":"event.emit","params":{}}\n',
            'batch': b'[]\n', 'wrong_id': b'{"jsonrpc":"2.0","id":999,"result":{"accepted":true}}\n',
            'reverse': b'{"jsonrpc":"2.0","id":2000,"method":"shutdown","params":{}}\n',
            'duplicate': (json.dumps(event()) + '\n' + json.dumps(event()) + '\n').encode(),
            'plugin_id': (json.dumps(event(plugin_id='other')) + '\n').encode(),
            'trust': (json.dumps(event(trust='owner')) + '\n').encode(),
            'source': (json.dumps(event(source='other')) + '\n').encode(),
        }
        if mode in bad:
            os.write(1, bad[mode])
    elif method == 'shutdown':
        if mode == 'shutdown_slow':
            time.sleep(.2)
        if mode == 'postshutdown':
            send(event())
            signal.pause()
        if mode == 'shutdown_hang':
            signal.pause()
        send(dict(jsonrpc='2.0', id=req['id'], result={'accepted': True}))
        sys.exit(0)
    else:
        if mode == 'controlled':
            waiting_action = req['id']
            send(event(next_event))
            next_event += 2000
            continue
        if mode == 'request_hang':
            signal.pause()
        send(dict(jsonrpc='2.0', id=req['id'], result={'output_ref': {
            'path': 'output.txt', 'sha256': 'a' * 64}}))
