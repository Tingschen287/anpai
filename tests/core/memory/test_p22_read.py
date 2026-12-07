"""Read shared memory through the real HTTP, CLI and session context paths."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend.registry import LOCAL
from core.backend.sessions import save_text
from core.identity import ProofAuthority
from core.store.memory_batch import MemoryBatches, entry_id
from core.memory.workspace import capture, root as workspace
from core.testing.m5_control import M5Control

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'tests/core/api'))
from test_service import request  # noqa: E402


class MemoryReadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='p22-', dir='/private/tmp'))).resolve()
        self.data = self.root / 'data'
        self.shared = self.root / 'workspace/03.knowledge/memory'
        self.shared.mkdir(parents=True)
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)
        self.store.register_principal(LOCAL, 'human', 'mac_signed')
        self.store.register_owner(LOCAL)
        self.backend = Backend(self.store, self.data, proofs=ProofAuthority(self.store, LOCAL, b'k' * 32),
                               m3_config={'plugin_dir': self.root / 'plugins'})
        self.addCleanup(self.backend.close)
        self.control = M5Control(self.backend, None, self.data / 'run/test')
        self.addCleanup(self.control.close)
        self.backend.start()
        self.service = LocalService(self.data, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)

    def add(self, name, text):
        path = self.shared / name
        path.write_text(text, encoding='utf-8')
        ref = save_text(self.backend, text, LOCAL)
        relative = '03.knowledge/memory/' + name
        MemoryBatches(self.store).register(relative, sha256=ref['sha256'], kind='existing',
                                           origin=capture(workspace(self.backend)))
        return {'id': entry_id(relative), 'content_ref': ref}

    def get(self, path='/v1/memory', session=None):
        headers = {'X-Anpai-Session': session} if session else None
        return request(self.service, 'GET', path, headers=headers)[:2]

    def cli(self, binary):
        env = {'PATH': os.defpath, 'HOME': str(self.root), 'PYTHONDONTWRITEBYTECODE': '1',
               'ANPAI_PYTHON': sys.executable, 'ANPAI_BASE_URL': 'http://%s:%s' % self.service.address,
               'ANPAI_TOKEN_FILE': str(self.data / 'run/token')}
        process = subprocess.run([str(binary), 'memory', '--json'], cwd=self.root, env=env,
                                 capture_output=True, text=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout)

    def test_get_cli_and_relocated_bundle_share_the_same_index_and_content(self):
        b = self.add('b.md', 'Synthetic second memory\n')
        a = self.add('a.md', 'Synthetic first memory\n')
        (self.shared / 'unindexed.md').write_text('Synthetic unapproved entry\n')
        status, page = self.get()
        self.assertEqual((status, page), (200, {'items': [a, b], 'next_after': None}))
        for item in page['items']:
            code, content = self.get('/v1/content/' + item['content_ref']['sha256'])
            self.assertEqual(code, 200)
            self.assertEqual(hashlib.sha256(content['text'].encode()).hexdigest(), item['content_ref']['sha256'])
        self.assertEqual(self.cli(ROOT / 'bin/anpai'), page)
        bundle = self.root / 'moved/Contents/Resources'
        (bundle / 'bin').mkdir(parents=True)
        (bundle / 'libexec').mkdir()
        shutil.copy2(ROOT / 'mac/Resources/anpai', bundle / 'bin/anpai')
        shutil.copy2(ROOT / 'bin/anpai', bundle / 'libexec/anpai')
        shutil.copytree(ROOT / 'core/cli', bundle / 'core/cli')
        self.assertEqual(self.cli(bundle / 'bin/anpai'), page)

    def test_paging_and_bad_queries(self):
        expected = [self.add(f'{i}.md', f'Synthetic {i}\n') for i in range(3)]
        code, first = self.get('/v1/memory?limit=2')
        self.assertEqual((code, first), (200, {'items': expected[:2], 'next_after': 2}))
        self.assertEqual(self.get('/v1/memory?limit=2&after=2'),
                         (200, {'items': expected[2:], 'next_after': None}))
        for query in ('?limit=0', '?limit=101', '?after=-1', '?bot=', '?other=x', '?limit=1&limit=2'):
            with self.subTest(query=query):
                self.assertEqual(self.get('/v1/memory' + query)[0], 400)

    def test_tampering_or_symlink_never_returns_stale_content(self):
        self.add('a.md', 'Synthetic original\n')
        target = self.shared / 'a.md'
        target.write_text('Synthetic altered\n')
        self.assertEqual(self.get()[0], 409)
        target.unlink()
        outside = self.root / 'outside.md'
        outside.write_text('Synthetic outside\n')
        target.symlink_to(outside)
        self.assertEqual(self.get()[0], 409)

    def test_session_context_reads_owner_only_and_observes_actual_effects(self):
        item = self.add('marker.md', 'SYNTHETIC-CONTEXT-MARKER\n')
        for trust in ('owner', 'external'):
            session = self.control.session(self.root, cli='codex', trust=trust)['id']
            code, body = self.get(session=session)
            if trust == 'owner':
                self.assertEqual((code, body['items']), (200, [item]))
            else:
                self.assertIn(code, (403, 404))
            result = self.control.commands['read_shared_memory'](
                self.root, session_id=session, memory_id=item['id'])
            counts = self.control.observers['memory_access'](self.root, session_id=session)
            expected = int(trust == 'owner')
            self.assertEqual(counts, {'mounts': expected, 'reads': expected, 'context_hits': expected})
            self.assertEqual('SYNTHETIC-CONTEXT-MARKER' in result['context'], bool(expected))

    def test_trust_change_cannot_overtake_an_authorized_read(self):
        from core.backend import memory_read_routes
        self.add('race.md', 'Synthetic trust boundary\n')
        token = self.control.session(self.root, cli='codex', trust='owner')['id']
        who = self.backend.authenticate_session(token)
        bot = self.store.get_bot(who['bot_id'])
        entered, resume, changed = threading.Event(), threading.Event(), threading.Event()
        original = memory_read_routes.read
        result = []

        def held_read(*args, **kwargs):
            entered.set()
            if not resume.wait(5):
                raise RuntimeError('test read was not released')
            return original(*args, **kwargs)

        def change_trust():
            definition = {**bot['definition'], 'trust': 'external'}
            self.store.update_bot(bot['id'], definition, bot['version'])
            changed.set()

        with patch.object(memory_read_routes, 'read', side_effect=held_read):
            reader = threading.Thread(target=lambda: result.append(self.get(session=token)[0]))
            changer = threading.Thread(target=change_trust)
            reader.start()
            try:
                self.assertTrue(entered.wait(5), 'read never reached the shared file')
                changer.start()
                self.assertFalse(changed.wait(.2), 'trust changed during the authorized read')
            finally:
                resume.set()
                reader.join(5)
                if changer.ident is not None:
                    changer.join(5)
        self.assertEqual(result, [200])
        self.assertTrue(changed.is_set())
        self.assertEqual(self.get(session=token)[0], 403)

    def test_invalid_session_cannot_read(self):
        self.add('a.md', 'Synthetic body\n')
        self.assertEqual(self.get(session='synthetic-invalid')[0], 403)


class IncompleteBatchVisibility(unittest.TestCase):
    def test_partly_journaled_batch_is_hidden_until_complete_and_after_restart(self):
        sys.path.insert(0, str(ROOT / 'tests/core/memory'))
        from test_p21_batch import BatchTests
        fixture = BatchTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.existing()
        before = fixture.call('GET', '/v1/memory')[1]['items']
        document = fixture.preview('p22-partial')
        fixture.control_call('fault', name='memory_after_first_write', hits=2)
        batch, _ = fixture.approve(document, ('preference', 'correction'), 'p22-partial')
        self.assertEqual(fixture.observe('faults', name='memory_after_first_write'), [{'hits': 1}])
        self.assertTrue(any(row['batch_id'] == batch for row in MemoryBatches(fixture.store).index_entries()))
        self.assertEqual(fixture.call('GET', '/v1/memory')[1]['items'], before)
        fixture.restart()
        self.assertEqual(fixture.call('GET', '/v1/memory')[1]['items'], before)
