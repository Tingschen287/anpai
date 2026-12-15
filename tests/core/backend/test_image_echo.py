"""Image echo regressions through the service, subprocess and persistent ledger."""
import base64
import hashlib
import json
import sys
import unittest

from core.backend.events import rows
from tests.core.backend import test_connector_images as wiring


# A separate peer reads only the actual stream-json frame or the controlled copy.
PEER = r'''
import base64
import hashlib
import json
from pathlib import Path
import sys

args = sys.argv[1:]
codex = Path(sys.argv[0]).name == 'codex'
if args == ['--version']:
    print('codex-cli 0.177.5' if codex else '2.1.322 (Claude Code)')
    sys.exit()

def emit(**fields):
    print(json.dumps(fields), flush=True)

if codex:
    sys.stdin.read()
    data = Path(args[args.index('--image') + 1]).read_bytes()
    native = 'synthetic-echo'
    emit(type='thread.started', thread_id=native)
else:
    frame = json.load(sys.stdin)
    native = frame['session_id']
    data = base64.b64decode(frame['message']['content'][-1]['source']['data'])

mode = Path('mode').read_text()
if mode == 'inline':
    encoded = base64.b64encode(data).decode()
    parts = [encoded[i:i+48] for i in range(0, len(encoded), 48)]
    block = dict(type='tool_use', id='tool', name='read', input={'inline': ' '.join(parts)})
    emit(type='assistant', message={'content': [block]})
else:
    if mode == 'digest':
        text = hashlib.sha256(data).hexdigest() + '\n' + bytes(range(128)).hex() + '\n'
    else:
        encoded = base64.urlsafe_b64encode(data).decode().rstrip('=')
        text = '前文\n' + ' \n\t'.join(encoded[i:i+17] for i in range(0, len(encoded), 17)) + '\n后文'
    for i in range(0, len(text), 13):
        if codex:
            emit(type='item.updated', item=dict(type='agent_message', id='msg', text=text[:i+13]))
        else:
            emit(type='stream_event', event=dict(type='content_block_delta',
                  delta=dict(type='text_delta', text=text[i:i+13])))
if codex:
    emit(type='turn.completed')
else:
    emit(type='result', session_id=native, is_error=False)
'''


class ImageEchoTests(unittest.TestCase):
    def run_peer(self, mode, cli='claude-code'):
        service = wiring.ImageWiringTests()
        self.addCleanup(service.doCleanups)
        service.setUp()
        script = service.bin / ('claude' if cli == 'claude-code' else cli)
        script.write_text(f'#!{sys.executable}\n' + PEER)
        service.session(cli)
        tid = service.submit(mode=mode, text='核对')
        self.assertEqual(service.store.get_turn(tid)['state'], 'succeeded')
        self.events = rows(service.store, 'SELECT kind,payload FROM turn_events WHERE turn_id=? ORDER BY seq', tid)
        self.stream = rows(service.store, 'SELECT data FROM stream_events ORDER BY seq')
        self.reply = ''.join(json.loads(e['payload'])['chunk'] for e in self.events if e['kind'] == 'text')
        history = service.history(service.s)
        if len(history) > 1:
            path = history[-1]['message']['body_ref']['path']
            self.assertEqual((service.dir / path).read_text(), self.reply)

    def test_tool_inline_split_every_48_characters_cannot_reconstruct_image(self):
        self.run_peer('inline')
        tool, = [json.loads(e['payload']) for e in self.events if e['kind'] == 'tool_call']
        inline = tool['input']['inline']
        encoded = base64.b64encode(wiring.NORMAL[-1]['data']).decode()
        self.assertFalse(encoded in ''.join(inline.split()), 'tool input still contains the entire image')
        self.assertTrue('图片内容已隐藏' in inline)
        self.assertFalse(any(encoded in ''.join(e['data'].split()) for e in self.stream))

    def test_keep_sha256_and_long_hex_reply_verbatim(self):
        self.run_peer('digest')
        expected = hashlib.sha256(wiring.NORMAL[-1]['data']).hexdigest() + '\n' + bytes(range(128)).hex() + '\n'
        self.assertEqual(self.reply, expected)

    def test_streamed_urlsafe_unpadded_whitespace_across_lines(self):
        for cli in ('claude-code', 'codex'):
            with self.subTest(cli=cli):
                self.run_peer('wrapped', cli)
                self.assertTrue(self.reply == '前文\n〔图片内容已隐藏〕\n后文', 'wrapped echo was not masked exactly')

    def test_only_exact_sent_bytes_are_masked(self):
        from core.connectors.image_input import safe_output

        png, jpeg = [base64.b64encode(p['data']).decode() for p in wiring.NORMAL]
        near = png[:-2] + ('A' if png[-2] != 'A' else 'E') + '='
        escaped = jpeg.replace('/', '\\/')
        body = f'{near}\n前 {png} 中 {escaped} 后\n' + '\n'.join(png.rstrip('='))
        events = ({'type': 'session.output', 'data': {'chunk': c}} for c in body)
        hidden = '〔图片内容已隐藏〕'
        encodings = {png.rstrip('='), jpeg.rstrip('=')}
        result = ''.join(e['data']['chunk'] for e in safe_output(events, None, encodings))
        self.assertEqual(result, f'{near}\n前 {hidden} 中 {hidden} 后\n{hidden}')
