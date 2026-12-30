"""Real ledger, service and subprocess transport, with ephemeral test-only capability rows."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, ledger, seed
from core.backend.events import rows
from core.backend.images import binding, process_image
from core.connectors.claude import ConnectorError
from core.connectors.image_input import ImageInput
from core.connectors.wiring import production_connectors
from tests.core.connectors.test_acp_opencode import FAKE as OPENCODE_FAKE
from tests.core.backend import test_images, test_connector_wiring


CLIS = {'claude-code': '2.1.322', 'codex': '0.177.5', 'acp': '2.6.3', 'grok': '2.0.13'}
PICTURES = [test_images.png(2, 3, extra=[test_images.chunk(b'tEXt', b'key\0removed')]),
            test_images.jpeg(13, 7, app=[test_images.exif_app('removed')])]
NORMAL = [process_image(data) for data in PICTURES]


class ImageWiringTests(unittest.TestCase):
    # Reuse the upload client and synthesize proofs only in its temporary directory.
    call = test_images.ImageTests.call
    lease = test_images.ImageTests.lease
    start = test_images.ImageTests.start
    put = test_images.ImageTests.put
    upload = test_images.ImageTests.upload
    refs = test_images.ImageTests.refs
    send = test_images.ImageTests.send
    proof = test_images.ImageTests.proof
    turn = test_images.ImageTests.turn
    history = test_images.ImageTests.history
    wait_for = test_connector_wiring.ConnectorWiringTests.wait_for

    def setUp(self):
        test_images.ImageTests.setUp(self)
        self.bin = self.work / 'bin'
        self.bin.mkdir()
        script = (Path(__file__).parents[1] / 'connectors' / 'image_cli.py').read_text()
        for name in ('claude', 'codex', 'kimi', 'grok'):
            path = self.bin / name
            path.write_text(f'#!{sys.executable}\n' + script)
            path.chmod(0o700)
        (self.bin / 'ps').symlink_to('/bin/ps')
        self.enterContext(patch.dict(os.environ, {'PATH': str(self.bin), 'HOME': str(self.work)}, clear=True))
        self.store = self.enterContext(ledger(self.dir))
        self.store.register_principal('local', 'human', 'mac_signed')
        self.registry = lambda: production_connectors(self.store, self.work, [str(self.bin / 'claude')])
        self.backend = Backend(self.store, self.dir, self.registry())
        self.addCleanup(self.backend.close)
        self.copies = self.dir / 'images' / 'turns'

    def session(self, cli, *, limit=2, verified=True):
        self.cli = cli
        self.driver = self.backend.connectors[cli]
        self.cwd = self.work / ('work-' + str(len(list(self.work.glob('work-*')))))
        self.cwd.mkdir()
        executor = dict(cli=cli, model='test-model', effort='low')
        bot = self.call('post_bots', {**seed.DEFAULT, 'name': self.cwd.name, 'type': 'worker', 'executors': [executor]})[1]
        self.s = self.call('post_sessions', {'bot_id': bot['id'], 'workdir': self.cwd.name})[1]
        self.fence = self.lease(self.s)
        if verified:
            self.backend.image_support = {
                launch: dict(cli=cli, version=CLIS[cli], model='test-model', launch=launch, max_images=limit,
                             formats=['image/jpeg', 'image/png'],
                             evidence=[self.proof(), {**self.proof(), 'kind': 'isolated_image_only'}])
                for launch in ('new', 'resume')}

    def submit(self, count=2, text=None, mode='ok', *, wait=True):
        (self.cwd / 'mode').write_text(mode)
        (self.cwd / 'received').unlink(missing_ok=True)
        refs = self.refs(self.s, *(self.upload(self.s, data) for data in PICTURES[:count])) if count else None
        response = self.send(self.s, self.fence, refs, text=text)[1]
        tid = response['turn']['id']
        if wait:
            self.wait_for(lambda: self.store.get_turn(tid)['state'] not in ('running', 'cancel_pending'))
        return tid

    def received(self):
        return json.loads((self.cwd / 'received').read_text())

    def test_order_and_normalized_bytes_on_new_and_resume(self):
        for cli in CLIS:
            for text in ('按顺序说明', None):
                with self.subTest(cli=cli, text=text):
                    self.session(cli)
                    for launch in ('new', 'resume'):
                        tid = self.submit(text=text)
                        self.assertEqual(self.store.get_turn(tid)['state'], 'succeeded')
                        report = self.received()
                        self.assertEqual(report['pictures'], [[p['media_type'], p['sha256']] for p in NORMAL])
                        self.assertEqual(report['launch'], launch)
                        self.assertEqual(report['text'], (text + '\n' if text and cli == 'codex' else text or ''))
                        self.assertEqual(report['flags'].count('--image'), 2 if cli in ('codex', 'grok') else 0)
                        self.assertEqual(self.turn(self.s, tid)['delivery']['state'], 'unconfirmed')
                        self.assertFalse((self.copies / tid).exists())

    def test_opencode_image_handshake_and_redaction(self):
        executable = self.bin / 'opencode'
        executable.write_text(f'#!{sys.executable}\nimport sys\n'
                              'if sys.argv[1:] == ["--version"]:\n'
                              '    print("opencode v2.6.7")\n    sys.exit()\n' + OPENCODE_FAKE)
        executable.chmod(0o700)
        with patch.dict(CLIS, opencode='2.6.7'):
            self.session('opencode')
        (self.cwd / 'behavior').write_text('echo-images')
        pictures = [dict(type='image', mimeType=p['media_type'], data=base64.b64encode(p['data']).decode())
                    for p in NORMAL]
        checked = []
        check = ImageInput.check

        def observe(batch):
            check(batch)
            if batch.session.native_id and batch.session.turn is not None and batch.session.turn.images is batch:
                scope = binding(self.backend, batch.turn.session, before_turn=batch.turn.id)
                checked.append((scope['launch'], batch))

        for launch, method in [('new', 'session/new'), ('resume', 'session/load')]:
            with self.subTest(launch=launch), patch.object(ImageInput, 'check', observe):
                checked.clear()
                tid = self.submit(text='图文')
                self.assertEqual(self.store.get_turn(tid)['state'], 'succeeded')
                calls = (self.cwd / 'calls.jsonl').read_text().splitlines()
                self.assertEqual(json.loads(calls[-5])[0], method)
                self.assertEqual(self.received(), [dict(type='text', text='图文'), *pictures])
                self.assertEqual({mode for mode, _ in checked}, {launch})
                self.assertEqual(checked[-1][1].encodings, {p['data'].rstrip('=') for p in pictures})
                history = repr(rows(self.store, 'SELECT payload FROM turn_events WHERE turn_id=?', tid))
                self.assertIn('图片内容已隐藏', history)
                for picture in pictures:
                    self.assertNotIn(picture['data'][:32], history)

    def test_reject_mismatched_image_protocol(self):
        for scope, protocol in [('opencode', 'claude-code'), ('codex', 'acp'), ('claude-code', 'acp'),
                                ('opencode', 'opencode')]:
            with self.subTest(scope=scope, protocol=protocol):
                batch = ImageInput.__new__(ImageInput)
                batch.scope = {'cli': scope}
                batch.records = []
                with self.assertRaises(ConnectorError):
                    batch.blocks(protocol, '图文')

    def test_claude_plain_text_shape(self):
        self.session('claude-code')
        self.submit(0, text='普通文字')
        self.assertEqual(self.received()['text'], '普通文字')

    def test_unverified_and_help_only_disabled(self):
        for cli in CLIS:
            self.session(cli, verified=False)
            view = self.call('get_session_image_capability', id=self.s['id'])[1]
            self.assertEqual((view['state'], view['max_images']), ('unverified', 0))
            self.assertTrue(view['reason'])
            self.assertEqual(view['binding']['version'], CLIS[cli])
            with self.assertRaises(APIError) as caught:
                self.submit()
            self.assertEqual(caught.exception.code, 'IMAGE_CAPABILITY_CHANGED')
        self.session('grok')
        self.backend.image_support['new']['evidence'][0]['kind'] = 'help'
        with self.assertRaises(APIError):
            self.submit(1)

    def test_grok_single_proof_cannot_enable_two(self):
        self.session('grok', limit=1)
        for launch in ('new', 'resume'):
            with self.assertRaises(APIError) as caught:
                self.submit()
            self.assertIn('最多看 1 张', caught.exception.message)
            self.submit(1, text='单图')
            self.assertEqual(self.received()['launch'], launch)
            self.assertEqual(len(self.received()['pictures']), 1)

    def test_negative_transport_receipts_never_prove_delivery(self):
        for cli in ('codex', 'grok'):
            for mode, count in [('ignore', 0), ('first', 1)]:
                self.session(cli)
                tid = self.submit(mode=mode, text='图文')
                self.assertEqual(len(self.received()['pictures']), count)
                self.assertEqual(self.turn(self.s, tid)['delivery']['state'], 'unconfirmed')
                self.assertEqual(self.store.get_turn(tid)['state'], 'succeeded')

    def test_rejection_never_retries_as_text(self):
        for cli, mode in [*((cli, 'reject') for cli in CLIS), ('acp', 'no-image'), ('acp', 'model-switch')]:
            with self.subTest(cli=cli, mode=mode):
                self.session(cli)
                tid = self.submit(mode=mode, text='图文')
                self.assertEqual(self.store.get_turn(tid)['state'], 'failed')
                delivery = self.turn(self.s, tid)['delivery']
                self.assertEqual(delivery['state'], 'rejected')
                if mode == 'reject':
                    self.assertEqual(delivery['reason'], '模型拒绝看图')
                    self.assertEqual(len(self.received()['pictures']), 2)
                else:
                    self.assertFalse((self.cwd / 'received').exists())
                self.assertEqual(len(self.history(self.s, features=True)[0]['message']['images']), 2)

    def test_codex_empty_stdin_needs_its_own_proof(self):
        self.session('codex')
        self.backend.image_support['new']['evidence'].pop()
        tid = self.submit()
        self.assertEqual(self.turn(self.s, tid)['delivery']['state'], 'rejected')
        self.assertFalse((self.cwd / 'received').exists())

    def test_first_refusal_without_native_session_retries_as_new(self):
        for cli in CLIS:
            with self.subTest(cli=cli):
                self.session(cli)
                resume = self.backend.image_support.pop('resume')
                if cli == 'codex':
                    self.backend.image_support['new']['evidence'].pop()
                    tid = self.submit()
                elif cli in ('claude-code', 'grok'):
                    # An assigned --session-id alone is not a started native session.
                    with patch('core.connectors.image_input.MAX_FRAME', 1):
                        tid = self.submit(text='图文')
                else:
                    tid = self.submit(mode='no-image')
                self.assertEqual(self.turn(self.s, tid)['delivery']['state'], 'rejected')
                self.assertFalse((self.cwd / 'received').exists())
                view = self.call('get_session_image_capability', id=self.s['id'])[1]
                self.assertEqual((view['binding']['launch'], view['state']), ('new', 'available'))

                # ACP can confirm its new native ID before the first prompt write.
                retry = self.submit(text='重试')
                self.assertEqual(self.store.get_turn(retry)['state'], 'succeeded')
                self.assertEqual(self.received()['launch'], 'new')
                self.assertEqual(len(self.received()['pictures']), 2)
                view = self.call('get_session_image_capability', id=self.s['id'])[1]
                self.assertEqual((view['binding']['launch'], view['state']), ('resume', 'unverified'))
                self.backend.image_support['resume'] = resume
                followup = self.submit(text='继续')
                self.assertEqual(self.store.get_turn(followup)['state'], 'succeeded')
                self.assertEqual(self.received()['launch'], 'resume')

    def test_kimi_bare_version_is_scoped_to_acp(self):
        for cli, name, banner, expected in [
                ('acp', 'kimi', '2.6.3', '2.6.3'),
                ('acp', 'kimi', '2.6.3-beta', None),
                ('acp', 'kimi', 'other 2.6.3', None),
                ('codex', 'codex', '2.6.3', None)]:
            with self.subTest(cli=cli, banner=banner):
                path = self.bin / name
                path.write_text(f'#!{sys.executable}\nprint({banner!r})\n')
                self.assertEqual(self.registry()[cli].version, expected)

    def test_jpeg_sent_to_cli_is_complete_and_can_be_decoded_again(self):
        self.session('grok')
        self.submit(text='图文')
        normalized = NORMAL[1]['data']
        self.assertEqual(self.received()['pictures'][1], ['image/jpeg', hashlib.sha256(normalized).hexdigest()])
        self.assertEqual(normalized, test_images.jpeg(13, 7))
        self.assertEqual(process_image(normalized)['data'], normalized)

    def test_version_downgrade_and_unknown_banner_invalidate_binding(self):
        self.session('codex')
        path = self.bin / 'codex'
        original = path.read_text()
        for banner, version in [('codex-cli 0.177.4', '0.177.4'), ('unknown', None)]:
            path.write_text(original.replace('codex-cli 0.177.5', banner))
            view = self.call('get_session_image_capability', id=self.s['id'])[1]
            self.assertEqual(view['binding']['version'], version)
            self.assertEqual(view['state'], 'unverified')
            with self.assertRaises(APIError):
                self.submit()
        self.assertFalse((self.cwd / 'received').exists())
        self.assertEqual(self.history(self.s), [])

    def test_stale_model_or_copy_at_launch_sends_nothing(self):
        from core.connectors.image_input import ImageInput
        paths = ImageInput.paths

        def change(batch):
            result = paths(batch)
            if mode == 'model':
                batch.session.model = 'different'
            else:
                Path(result[0]).chmod(0o600)
            return result

        for mode in ('model', 'unsafe'):
            self.session('codex')
            with patch.object(ImageInput, 'paths', change):
                tid = self.submit(text='图文')
            self.assertEqual(self.turn(self.s, tid)['delivery']['state'], 'rejected')
            self.assertFalse((self.cwd / 'received').exists())
            self.assertFalse((self.copies / tid).exists())

    def test_spawn_failure_removes_copies(self):
        for cli in ('codex', 'grok'):
            self.session(cli)
            self.assertEqual(self.driver.version, CLIS[cli])
            if cli == 'grok':
                self.driver.driver.command = (str(self.bin / 'grok'),)
                self.driver.driver._output_format(os.environ)
            with patch('subprocess.Popen', side_effect=OSError) as spawn:
                tid = self.submit(text='图文')
            self.assertTrue(spawn.called)
            self.assertEqual(self.turn(self.s, tid)['delivery']['state'], 'rejected')
            self.assertFalse((self.copies / tid).exists())

    def test_cancel_only_removes_copies_after_stop(self):
        self.session('codex')
        tid = self.submit(mode='wait', text='图文', wait=False)
        self.wait_for(lambda: (self.cwd / 'waiting').exists())
        self.assertEqual(len(list((self.copies / tid).iterdir())), 2)
        self.call('post_sessions_id_interrupt', headers=self.fence, id=self.s['id'])
        self.wait_for(lambda: self.store.get_turn(tid)['state'] != 'cancel_pending')
        self.assertEqual(self.store.get_turn(tid)['state'], 'interrupted')
        self.assertFalse((self.copies / tid).exists())

    def test_uncertain_stop_retains_copies_until_registry_recovery(self):
        self.session('grok')
        with patch.object(self.driver.driver, '_inspect_stop', return_value=(set(), 'process_exit_unconfirmed')):
            tid = self.submit(text='图文')
        self.assertEqual(self.store.get_turn(tid)['state'], 'unknown')
        self.assertEqual(len(list((self.copies / tid).iterdir())), 2)
        self.assertEqual(self.turn(self.s, tid)['delivery']['state'], 'unconfirmed')
        other = self.work / 'outside'
        other.mkdir()
        marker = other / ('e' * 32 + '.png')
        marker.touch()
        (self.copies / ('f' * 32)).symlink_to(other)
        self.registry()
        self.assertFalse((self.copies / tid).exists())
        self.assertTrue(marker.exists())
        self.assertTrue(list((self.dir / 'images' / 'orig').glob('*/*')))

    def test_nested_tool_data_and_streamed_echo_are_private(self):
        for cli in ('claude-code', 'codex'):
            self.session(cli)
            tid = self.submit(mode='echo', text='图文')
            self.assertEqual(self.store.get_turn(tid)['state'], 'succeeded')
            history = repr(rows(self.store, 'SELECT payload FROM turn_events WHERE turn_id=?', tid))
            history += repr(rows(self.store, 'SELECT data FROM stream_events'))
            history += ''.join(p.read_text() for p in (self.dir / 'content').glob('*/*.txt'))
            self.assertIn('图片内容已隐藏', history)
            self.assertNotIn('/images/turns/', history)
            self.assertNotIn('data:image', history)
            for p in NORMAL:
                self.assertNotIn(base64.b64encode(p['data']).decode()[:32], history)

    def test_frame_budget_is_applied_after_serialization(self):
        for cli in ('claude-code', 'acp'):
            self.session(cli)
            with patch('core.connectors.image_input.MAX_FRAME', sum(len(p['data']) for p in NORMAL) + 30):
                tid = self.submit(text='图文')
            self.assertEqual(self.turn(self.s, tid)['delivery']['state'], 'rejected')
            self.assertFalse((self.cwd / 'received').exists())

    def test_claude_first_write_capability_change_stops_before_delivery(self):
        self.session('claude-code')
        gate = self.driver.claude.gate
        write = gate.write

        def remove_proof(*args, **kwargs):
            self.backend.image_support.clear()
            return write(*args, **kwargs)

        with patch.object(gate, 'write', remove_proof):
            tid = self.submit(text='图文')
        self.assertEqual(self.turn(self.s, tid)['delivery']['state'], 'rejected')
        self.assertFalse((self.cwd / 'received').exists())
        self.assertEqual(self.driver.sessions[self.s['id']].state, 'idle')

    def test_retry_does_not_launch_twice(self):
        self.session('grok')
        refs = self.refs(self.s, *(self.upload(self.s, data) for data in PICTURES))
        request = dict(mid='a' * 32, key='b' * 32, text='确认')
        response = self.send(self.s, self.fence, refs, **request)[1]
        tid = response['turn']['id']
        self.wait_for(lambda: self.store.get_turn(tid)['state'] == 'succeeded')
        with patch.object(self.driver.driver, 'send') as launch:
            again = self.send(self.s, self.fence, refs, **request)[1]
        self.assertEqual(response, again)
        launch.assert_not_called()
