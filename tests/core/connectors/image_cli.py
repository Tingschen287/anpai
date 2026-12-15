"""Synthetic subprocess for the four protocols. Record digests and public flags only."""
import base64
import hashlib
import json
from pathlib import Path
import signal
import stat
import sys
import uuid

name = Path(sys.argv[0]).name
args = sys.argv[1:]
if args == ['--version']:
    print({'claude': '2.1.322 (Claude Code)', 'codex': 'codex-cli 0.177.5',
           'kimi': 'kimi, version 2.6.3', 'grok': 'grok 2.0.13'}[name])
    sys.exit()

mode = Path('mode').read_text() if Path('mode').exists() else 'ok'
native = 'synthetic-' + Path.cwd().name
pictures = []
text = ''
launch = 'new'


def emit(**event):
    print(json.dumps(event), flush=True)


def record(data, media):
    pictures.append([media, hashlib.sha256(data).hexdigest()])


def capture(blocks=None):
    global text
    if blocks is not None:
        for i, block in enumerate(blocks):
            if block['type'] == 'text':
                assert i == 0 and block['text']
                text = block['text']
                continue
            assert block['type'] == 'image'
            if name == 'claude':
                source = block['source']
                assert source['type'] == 'base64'
                media = source['media_type']
            else:
                source = block
                media = block['mimeType']
            record(base64.b64decode(source['data'], validate=True), media)
    if text.strip():
        assert all(text.strip() not in arg for arg in args)
    report = dict(launch=launch, pictures=pictures, text=text, flags=[a for a in args if a.startswith('-')])
    Path('received').write_text(json.dumps(report))


if name == 'kimi':
    for line in sys.stdin:
        req = json.loads(line)
        method = req['method']
        if method == 'initialize':
            result = dict(protocolVersion=1, agentCapabilities=dict(
                loadSession=True, promptCapabilities=dict(image=mode != 'no-image')))
        elif method in ('session/new', 'session/load'):
            if method == 'session/load':
                launch = 'resume'
                assert req['params']['sessionId'] == native
            model = 'different' if mode == 'model-switch' else args[args.index('--model') + 1]
            result = dict(sessionId=native, configOptions=[dict(id='model', currentValue=model)])
        elif method == 'session/set_mode':
            result = {}
        else:
            assert method == 'session/prompt' and req['params']['sessionId'] == native
            capture(req['params']['prompt'])
            result = dict(stopReason='refusal' if mode == 'reject' else 'end_turn')
        emit(jsonrpc='2.0', id=req['id'], result=result)
    sys.exit()

if name in ('grok', 'claude'):
    launch = 'resume' if '--resume' in args else 'new'
    native = args[args.index('--resume' if launch == 'resume' else '--session-id') + 1]

if name == 'claude':
    assert args[args.index('--input-format') + 1] == 'stream-json'
    lines = sys.stdin.buffer.readlines()
    assert len(lines) == 1 and lines[0].endswith(b'\n')
    frame = json.loads(lines[0])
    assert frame['type'] == 'user' and frame['session_id'] == native
    assert frame['parent_tool_use_id'] is None and frame['message']['role'] == 'user'
    content = frame['message']['content']
    if isinstance(content, str):
        text = content
        capture()
    else:
        capture(content)
    if mode == 'echo':
        data = content[-1]['source']['data']
        emit(type='assistant', message=dict(content=[dict(type='tool_use', id='tool', name='read',
                                                         input=dict(nested=content, inline=data))]))
        for piece in ['data:ima', 'ge/jpeg;base64,', data[:40], data[40:]]:
            emit(type='stream_event', event=dict(type='content_block_delta', delta=dict(type='text_delta', text=piece)))
    emit(type='result', session_id=native, is_error=mode == 'reject', error=dict(code='unsupported_image'))
    sys.exit()

# Read copies immediately on startup, before touching the prompt stream.
paths = [Path(args[i + 1]) for i, value in enumerate(args) if value == '--image']
assert len(paths) == len(set(paths))
for path in paths[:{'ignore': 0, 'first': 1}.get(mode)]:
    assert path.is_absolute() and path.parent.parent.name == 'turns'
    assert stat.S_IMODE(path.stat().st_mode) == 0o400 and path.stat().st_nlink == 1
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert uuid.UUID(hex=path.stem).version == 4
    record(path.read_bytes(), {'.jpg': 'image/jpeg', '.png': 'image/png'}[path.suffix])

if name == 'codex':
    assert args[0] == 'exec' and args[-1] == '-'
    if args[1] == 'resume':
        launch = 'resume'
        assert args[-2] == native
    text = sys.stdin.read()
    capture()
    emit(type='thread.started', thread_id=native)
    if mode == 'echo':
        emit(type='item.completed', item=dict(type='command_execution', id='tool', command=str(paths[0])))
        emit(type='item.completed', item=dict(type='agent_message', id='msg', text=str(paths[1])))
    if mode == 'wait':
        signal.signal(signal.SIGINT, lambda *_: sys.exit(1))
        Path('waiting').touch()
        signal.alarm(8)
        signal.pause()
    if mode == 'reject':
        emit(type='turn.failed', error=dict(code='unsupported_image'))
    else:
        emit(type='turn.completed')
else:
    assert name == 'grok'
    prompt = args[args.index('--prompt-file') + 1]
    assert prompt.startswith('/dev/fd/')
    text = Path(prompt).read_text()
    capture()
    emit(type='system', subtype='init', session_id=native)
    if mode == 'reject':
        emit(type='result', session_id=native, is_error=True, subtype='error_during_execution',
             error=dict(code='unsupported_image'))
    else:
        emit(type='result', session_id=native, is_error=False, subtype='success', stop_reason='end_turn')
