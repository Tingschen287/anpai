"""Transparent real Claude subprocess guard: Sonnet only, <=10 starts per ledger."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from driver import dump, ps


def append(path, record, reserve=False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, 'a+', encoding='utf-8') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        starts = sum(json.loads(s)['event'] == 'start' for s in stream if s.strip())
        if reserve and starts >= 10:
            raise RuntimeError('real Claude call budget exhausted (10)')
        stream.write(json.dumps(record) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def run(cfg, argv):
    def flag(name):
        return argv[argv.index(name) + 1] if name in argv else None
    if not cfg['real_enabled'] or flag('--model') != 'sonnet' or not cfg['claude']:
        raise RuntimeError('real Claude disabled, unavailable or model is not Sonnet')
    native = flag('--session-id') or flag('--resume')
    if not native:
        raise RuntimeError('native session id required for every real invocation')
    path = Path(cfg['calls'])
    call_id = str(time.time_ns())
    info = ps(os.getpid())
    append(path, {'event': 'start', 'call_id': call_id, 'point': cfg['point'],
                  'fixture': cfg['fixture_root'], 'session_id': native, 'model': 'sonnet',
                  'pid': os.getpid(), 'birth': info['birth']}, reserve=True)
    # Store the issued opaque session association privately, never in the call ledger.
    identity = os.environ.get('ANPAI_SESSION')
    if identity:
        dump(Path(cfg['fixture_root']) / ('identity-' + native + '.json'), {'anpai_session': identity})
    proc = subprocess.Popen([cfg['claude'], *argv], stdin=sys.stdin.buffer, stdout=subprocess.PIPE,
                            stderr=sys.stderr.buffer)
    # Service SIGINT targets the whole group; let Claude receive it and forward its receipt.
    signal.signal(signal.SIGINT, lambda *_: None)
    streamed, snapshots = [], []
    for line in proc.stdout:
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
        try:
            value = json.loads(line)
            model = value.get('model') if value.get('type') == 'system' else None
            event = value.get('event', {})
            if event.get('type') == 'content_block_delta' and event.get('delta', {}).get('type') == 'text_delta':
                streamed.append(event['delta']['text'])
            if value.get('type') == 'assistant':
                snapshots.extend(b['text'] for b in value.get('message', {}).get('content', []) if b.get('type') == 'text')
            if event.get('type') == 'message_start':
                model = event['message'].get('model')
            if model:
                append(path, {'event': 'model', 'call_id': call_id, 'observed_model': model})
        except (ValueError, KeyError, TypeError):
            pass  # protocol errors are still forwarded for the product to judge
    code = proc.wait()
    append(path, {'event': 'exit', 'call_id': call_id, 'returncode': code,
                  'stream_sha256': hashlib.sha256(''.join(streamed).encode()).hexdigest(),
                  'snapshot_sha256': hashlib.sha256(''.join(snapshots).encode()).hexdigest()})
    return code


if __name__ == '__main__':
    try:
        raise SystemExit(run(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2:]))
    except Exception:
        print('M1 real Claude guard refused or failed; see private call ledger', file=sys.stderr)
        raise SystemExit(1)
