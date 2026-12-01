"""P20: per-item migration preview from a synthetic CLI cache, pure and through memory_preview."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend.events import rows
from core.backend.memory_actions import MEMORY_PREVIEW, load_preview, startup
from core.memory import EXCLUDED_DIRS, KINDS, REASONS, check_root, classify, preview
from core.memory.scan import Entry

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'api'))
from test_service import request  # noqa: E402


def cache(root):
    """The acceptance fixture layout: six synthetic files, one per shareable kind or exclusion."""
    markers = {}
    for kind in (*KINDS, *REASONS):
        base = root / ('studio' if kind == 'role' else '06.team' if kind == 'team' else 'memory')
        markers[kind] = f'M5-SYNTHETIC-{kind}-ONLY'
        base.mkdir(parents=True, exist_ok=True)
        (base / f'{kind}.md').write_text(f'---\nkind: {kind}\n---\n{markers[kind]}\n', encoding='utf-8')
    return markers


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def snapshot(root):
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob('*')) if path.is_file() and not path.is_symlink()}


class Memory(dict):
    """In-memory content store keyed by the text's hash."""

    def __call__(self, text):
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        self[digest] = text
        return {'path': f'content/{digest[:2]}/{digest}.txt', 'sha256': digest}


def flagged(text):
    return 'password=' in text


_DEFAULT = object()


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.markers = cache(self.root)
        self.before = snapshot(self.root)
        self.memory = Memory()

    def preview(self, root=None):
        return preview(root or self.root, flagged, self.memory)

    def test_items_cover_four_kinds_and_exclusions_carry_no_content(self):
        preview_id, text = self.preview()
        document = json.loads(text)
        self.assertEqual(document['id'], preview_id)
        self.assertEqual({item['kind'] for item in document['items']}, set(KINDS))
        self.assertEqual(len(document['items']), 4)
        self.assertEqual({row['reason'] for row in document['excluded']}, set(REASONS))
        self.assertEqual({row['path'] for row in document['excluded']},
                         {'studio/role.md', '06.team/team.md', 'memory/sensitive.md', 'memory/unrelated.md'})
        self.assertTrue(all(set(row) == {'path', 'reason'} for row in document['excluded']))
        for kind in REASONS:
            self.assertNotIn(self.markers[kind], text)
        for item in document['items']:
            with self.subTest(kind=item['kind']):
                original = self.memory[item['content_ref']['sha256']]
                self.assertIn(self.markers[item['kind']], original)
                self.assertEqual(item['id'], item['content_ref']['sha256'])
                self.assertEqual((item['path'], item['source']),
                                 (f'03.knowledge/memory/{item["kind"]}.md', f'memory/{item["kind"]}.md'))
                lines = original.splitlines(keepends=True)
                expected = (f'--- /dev/null\n+++ b/{item["path"]}\n@@ -0,0 +1,{len(lines)} @@\n'
                            + ''.join('+' + line for line in lines))
                self.assertEqual(item['diff'], expected)
                self.assertEqual(item['diff_sha256'], hashlib.sha256(expected.encode()).hexdigest())
        self.assertEqual(snapshot(self.root), self.before, 'preview rewrote the source tree')

    def test_preview_id_is_the_body_hash_and_reloadable(self):
        preview_id, text = self.preview()
        self.assertEqual(preview_id, hashlib.sha256(self.memory[preview_id].encode()).hexdigest())
        body, document = json.loads(self.memory[preview_id]), json.loads(text)
        self.assertEqual((body['items'], body['excluded']), (document['items'], document['excluded']))
        self.assertEqual(self.preview()[0], preview_id, 'same cache must give the same preview id')
        write(self.root / 'memory/preference.md', '---\nkind: preference\n---\nchanged\n')
        self.assertNotEqual(self.preview()[0], preview_id)

    def test_flagged_content_team_paths_and_unreadable_files_never_migrate(self):
        write(self.root / 'memory/leak.md', '---\nkind: preference\n---\npassword=hunter2\n')
        write(self.root / '06.team/notes/preference.md', '---\nkind: preference\n---\nteam only\n')
        write(self.root / 'memory/CLAUDE.md', 'no frontmatter here\n')
        write(self.root / 'memory/notes.jsonl', '{"kind": "preference"}\n')
        write(self.root / 'memory/.hidden.md', '---\nkind: preference\n---\nhidden\n')
        write(self.root / 'memory/binary.md', 'x').write_bytes(b'\xff\xfe\x00')
        (self.root / 'memory/huge.md').write_bytes(b'x' * 65537)
        (self.root / 'memory/link.md').symlink_to(self.root / 'memory/preference.md')
        (self.root / 'memory/nested').mkdir()
        (self.root / 'memory/nested/deep.md').symlink_to(self.root / 'memory')
        before = snapshot(self.root)
        document = json.loads(self.preview()[1])
        self.assertEqual([item['source'] for item in document['items']],
                         ['memory/correction.md', 'memory/external_pointer.md',
                          'memory/preference.md', 'memory/project_constraint.md'])
        self.assertEqual({row['path']: row['reason'] for row in document['excluded']}, {
            '06.team/notes/preference.md': 'team', '06.team/team.md': 'team', 'memory/CLAUDE.md': 'unrelated',
            'memory/binary.md': 'unrelated', 'memory/huge.md': 'unrelated', 'memory/leak.md': 'sensitive',
            'memory/link.md': 'unrelated', 'memory/sensitive.md': 'sensitive', 'memory/unrelated.md': 'unrelated', 'studio/role.md': 'role'})
        self.assertNotIn('hunter2', json.dumps(document), 'excluded content leaked into the preview')
        self.assertEqual(snapshot(self.root), before, 'preview rewrote the source tree')

    def test_identical_memories_collapse_and_target_names_stay_unique(self):
        write(self.root / 'memory/copy.md', f'---\nkind: preference\n---\n{self.markers["preference"]}\n')
        write(self.root / 'memory/elsewhere/correction.md', '---\nkind: correction\n---\nsecond correction\n')
        document = json.loads(self.preview()[1])
        self.assertEqual(sorted(item['source'] for item in document['items']),
                         ['memory/copy.md', 'memory/correction.md', 'memory/elsewhere/correction.md',
                          'memory/external_pointer.md', 'memory/project_constraint.md'])
        renamed = [item for item in document['items'] if item['source'] == 'memory/elsewhere/correction.md']
        self.assertEqual([item['path'] for item in renamed],
                         [f'03.knowledge/memory/correction-{renamed[0]["id"][:8]}.md'])
        paths = [item['path'] for item in document['items']]
        self.assertEqual(len(set(paths)), len(paths))
        self.assertTrue(all(path.startswith('03.knowledge/memory/') and '..' not in path for path in paths))

    def test_check_root_refuses_relative_missing_and_broad_paths(self):
        for bad in ('relative/path', '', None, str(self.root / 'memory/preference.md'), '/nonexistent/dir'):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                check_root(bad, forbidden=())
        with self.assertRaises(ValueError):
            check_root(str(self.root), forbidden=(self.root / 'memory',))
        self.assertEqual(check_root(str(self.root / 'memory'), forbidden=()), (self.root / 'memory').resolve())
        self.assertEqual(classify(Entry('studio/x.md', '---\nkind: preference\n---\n'), flagged), 'role')
        self.assertEqual(sorted(EXCLUDED_DIRS), ['06.team', 'studio'])


class ActionTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = ledger(directory)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.backend = Backend(self.store, directory)
        self.service = LocalService(directory, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)
        self.source = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'claude-cache'
        self.markers = cache(self.source)
        self.before = snapshot(self.source)

    def call(self, method, path, data=None, **options):
        headers = {'Idempotency-Key': options.pop('key', 'preview-key'), **options.pop('headers', {})}
        return request(self.service, method, path, data, headers=headers,
                       auth=options.pop('auth', True))[:2]

    def preview(self, path=_DEFAULT, **options):
        body = {'target': {'kind': 'core'}, 'action': 'memory_preview',
                'arguments': {'path': str(self.source if path is _DEFAULT else path)}}
        return self.call('POST', '/v1/actions', body, **options)

    def content(self, action):
        return self.call('GET', '/v1/content/' + action['output_ref']['sha256'])[1]['text']

    def test_preview_is_a_succeeded_local_action_with_readable_output(self):
        status, action = self.preview()
        self.assertEqual(status, 201)
        self.assertEqual((action['status'], action['executed'], action['shadow'], action['outcome'],
                          action['effect'], action['target'], action['action']),
                         ('succeeded', True, False, 'allow', 'local', {'kind': 'core'}, 'memory_preview'))
        document = json.loads(self.content(action))
        self.assertEqual({item['kind'] for item in document['items']}, set(KINDS))
        self.assertEqual(load_preview(self.backend, document['id'])['items'], document['items'])
        for item in document['items']:
            with self.subTest(kind=item['kind']):
                status, stored = self.call('GET', '/v1/content/' + item['content_ref']['sha256'])
                self.assertEqual((status, hashlib.sha256(stored['text'].encode()).hexdigest()),
                                 (200, item['content_ref']['sha256']))
                self.assertIn(self.markers[item['kind']], stored['text'])
        self.assertEqual(self.call('GET', '/v1/actions/' + action['id'])[1]['status'], 'succeeded')
        self.assertEqual({row['id'] for row in self.call('GET', '/v1/actions')[1]['items']},
                         {'memory_preview', 'notify'})
        self.assertEqual(snapshot(self.source), self.before, 'preview rewrote the source cache')
        self.assertFalse((self.backend.data_dir / 'workspace').exists(), 'preview wrote a shared area')

    def test_same_key_replays_the_preview_without_a_second_invocation(self):
        first, second = self.preview(key='same')[1], self.preview(key='same')[1]
        self.assertEqual(first, second)
        self.assertEqual(len(self.store.list_action_invocations()['items']), 1)
        other = self.preview(key='other')[1]
        self.assertEqual(json.loads(self.content(other))['id'], json.loads(self.content(first))['id'])
        self.assertEqual(len(self.store.list_action_invocations()['items']), 2)

    def test_invalid_input_is_refused_before_recording(self):
        for bad in ('relative/path', '', None, str(self.source / 'memory/preference.md')):
            with self.subTest(path=bad):
                status, error = self.preview(path=bad)
                self.assertEqual((status, error['error']['code']), (400, 'INVALID_REQUEST'))
        body = {'target': {'kind': 'core'}, 'action': 'memory_preview',
                'arguments': {'path': str(self.source), 'extra': 1}}
        self.assertEqual(self.call('POST', '/v1/actions', body)[1]['error']['code'], 'INVALID_REQUEST')
        self.assertEqual(self.preview(auth=False)[0], 401)
        self.store.create_bot('bot', 'Fixture', {'type': 'worker', 'trust': 'owner'})  # a bot session never
        self.store.create_session('session', 'bot', 'codex', 'human', '/fixture')  # inherits the window's rights
        issued = self.backend.identities.issue('session', 'bot', 'owner')
        self.assertEqual(self.preview(headers={'X-Anpai-Session': issued})[0], 403)
        self.assertEqual(self.store.list_action_invocations()['items'], [])
        self.assertEqual(rows(self.store, 'SELECT sha256 FROM content_objects'), [])

    def test_content_the_filter_would_alter_is_excluded_instead_of_failing_the_preview(self):
        write(self.source / 'memory/tricky.md', '---\nkind: preference\n---\nrotate the token:\n')
        status, action = self.preview()
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        document = json.loads(self.content(action))
        self.assertNotIn('tricky.md', [item['source'] for item in document['items']])
        self.assertEqual([row for row in document['excluded'] if row['path'] == 'memory/tricky.md'],
                         [{'path': 'memory/tricky.md', 'reason': 'sensitive'}])

    def test_trusted_deny_policy_records_a_shadow_without_storing_content(self):
        startup(self.backend)
        self.backend.action_gate.set_outcome(MEMORY_PREVIEW, 'deny')
        status, action = self.preview()
        self.assertEqual((status, action['status'], action['shadow'], action['executed'], action['output_ref']),
                         (201, 'denied', True, False, None))
        self.assertEqual(self.call('GET', '/v1/content/' + '0' * 64)[0], 404)
        self.assertEqual(rows(self.store, 'SELECT sha256 FROM content_objects'), [])


if __name__ == '__main__':
    unittest.main()
