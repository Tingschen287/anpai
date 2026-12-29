"""Read-only workspace tools through the typed supervisor route and durable identities."""
import os
import uuid
from unittest.mock import patch

from core.api import APIError
from core.backend.registry import validate
from core.connectors.supervisor import WORKSPACE_READ_ENV

from tests.core.backend.test_tasks import TaskFixture


class WorkspaceReadTests(TaskFixture):
    def setUp(self):
        super().setUp()
        driver = self.backend.connectors['fake']
        driver.supervisor_capabilities |= {'workspace_read'}
        self.root = self.directory.parent.resolve() / 'workspace' / 'test'
        (self.root / '看板.md').write_text('第一行\n第二行\n第三行', encoding='utf-8')
        (self.root / 'sub').mkdir()
        (self.root / 'sub' / 'note.txt').write_text('note', encoding='utf-8')
        self.owner = self.register('owner')
        self.session_row, self.headers = self.session(self.owner)

    def register(self, name, *, trust='owner', kind='supervisor', **fields):
        definition = {'name': name, 'avatar': 'A', 'type': kind, 'mode': 'resident',
                      'executors': [{'cli': 'fake', 'model': 'm1', 'effort': 'low'}],
                      'studio': 'test', 'brief': 'test/brief.md', 'workspace': 'test',
                      'listen': {'version': 1, 'rules': []}, 'trust': trust, **fields}
        return self.call('post_bots', definition)[1]

    def update(self, bot, **fields):
        definition = {key: val for key, val in bot.items() if key not in ('id', 'version')}
        return self.call('put_bots_id', definition | fields, id=bot['id'],
                         headers={'If-Match': f'"{bot["version"]}"'})[1]

    def tool(self, name, body, headers=None, *, callback=True):
        return self.backend.handle('post_supervisor_tool', {}, {}, {'tool': name, 'input': body},
                                   self.headers if headers is None else headers, session_callback=callback)

    def refuse(self, name, body, status, headers=None, *, callback=True):
        with self.assertRaises(APIError) as caught:
            self.tool(name, body, headers, callback=callback)
        error = caught.exception
        self.assertEqual((error.status, error.code),
                         (status, 'FORBIDDEN' if status == 403 else 'INVALID_REQUEST'))
        self.assertNotIn(str(self.root), error.message)
        return error.message

    def assert_ineligible(self, session, headers):
        self.assertNotIn(WORKSPACE_READ_ENV, self.backend.environment(session['id']))
        self.refuse('read_file', {'path': '看板.md'}, 403, headers)
        self.refuse('list_dir', {}, 403, headers, callback=False)
        self.refuse('read_file', {}, 403, headers)

    def test_read_utf8_and_slice_lines(self):
        self.assertEqual(self.backend.environment(self.session_row['id'])[WORKSPACE_READ_ENV], '1')
        expected = dict(path='看板.md', start_line=1, end_line=3, total_lines=3, truncated=False,
                        content='第一行\n第二行\n第三行')
        self.assertEqual(self.tool('read_file', {'path': './看板.md'}), (200, expected))
        self.assertEqual(self.tool('read_file', {'path': '看板.md', 'start_line': 2, 'end_line': 2}),
                         (200, expected | dict(start_line=2, end_line=2, content='第二行\n')))
        self.assertEqual(self.tool('read_file', {'path': '看板.md', 'start_line': 10}),
                         (200, expected | dict(start_line=10, end_line=9, content='')))
        (self.root / 'mixed.txt').write_bytes(b'one\rtwo\r\nthree\nfour')
        self.assertEqual(self.tool('read_file', {'path': 'mixed.txt', 'start_line': 2, 'end_line': 3}),
                         (200, dict(path='mixed.txt', start_line=2, end_line=3, total_lines=4,
                                    truncated=False, content='two\r\nthree\n')))
        validate('WorkspaceReadResult', expected)

    def test_line_and_utf8_byte_caps(self):
        (self.root / 'lines').write_text('x\n' * 401, encoding='utf-8')
        result = self.tool('read_file', {'path': 'lines'})[1]
        self.assertEqual((result['end_line'], result['total_lines'], result['truncated']), (400, 401, True))
        self.assertEqual(result['content'], 'x\n' * 400)
        self.assertFalse(self.tool('read_file', {'path': 'lines', 'end_line': 400})[1]['truncated'])
        (self.root / 'wide').write_text('界' * 24_000 + '\n', encoding='utf-8')
        result = self.tool('read_file', {'path': 'wide'})[1]
        self.assertEqual(result['content'], '界' * (65_536 // 3))
        self.assertEqual((result['end_line'], result['total_lines'], result['truncated']), (1, 1, True))
        with (self.root / 'big').open('wb') as file:
            file.truncate(2 * 1024 * 1024 + 1)
        self.refuse('read_file', {'path': 'big'}, 400)

    def test_list_root_and_subdirectory(self):
        (self.root / 'link').symlink_to(self.directory.parent / 'outside')
        root = dict(path='.', entries=[dict(name='link', kind='symlink', size=None),
                                       dict(name='sub', kind='dir', size=None),
                                       dict(name='看板.md', kind='file', size=len('第一行\n第二行\n第三行'.encode()))],
                    truncated=False)
        for request in ({}, {'path': ''}, {'path': '.'}):
            self.assertEqual(self.tool('list_dir', request), (200, root))
        self.assertEqual(self.tool('list_dir', {'path': 'sub//./'}),
                         (200, dict(path='sub', entries=[dict(name='note.txt', kind='file', size=4)],
                                    truncated=False)))
        validate('WorkspaceListResult', root)

    def test_listing_bounds_sorted_visible_entries(self):
        sub = self.root / 'sub'
        for number in range(200, -1, -1):
            (sub / f'{number:03d}.txt').touch()
        (sub / '.env').touch()
        result = self.tool('list_dir', {'path': 'sub'})[1]
        self.assertEqual([entry['name'] for entry in result['entries']], [f'{n:03d}.txt' for n in range(200)])
        self.assertTrue(result['truncated'])
        (sub / '200.txt').unlink()
        (sub / 'note.txt').unlink()
        self.assertFalse(self.tool('list_dir', {'path': 'sub'})[1]['truncated'])

    def test_rejects_invalid_paths_and_input(self):
        for path in ('/etc/passwd', '../secret.txt', 'a/../../b', 'a\0b', r'sub\note.txt', 'a' * 513):
            for tool in ('read_file', 'list_dir'):
                with self.subTest(path=path, tool=tool):
                    self.refuse(tool, {'path': path}, 400)
        for value in ({}, {'path': ''}, {'path': '看板.md', 'start_line': 0},
                      {'path': '看板.md', 'start_line': True}, {'path': '看板.md', 'end_line': 1, 'start_line': 2},
                      {'path': '看板.md', 'workspace': 'other'}):
            self.refuse('read_file', value, 400)

    def test_refuses_symlinks_at_every_level_special_files_and_hard_links(self):
        outside = self.root.parent / 'outside'
        outside.mkdir()
        fixture = outside / 'fixture.txt'
        fixture.write_text('outside fixture', encoding='utf-8')
        (self.root / 'link.txt').symlink_to(fixture)
        (self.root / 'link-dir').symlink_to(outside, target_is_directory=True)
        (self.root / 'internal-link').symlink_to(self.root / 'sub', target_is_directory=True)
        os.link(fixture, self.root / 'alias.txt')
        os.mkfifo(self.root / 'pipe')
        for path in ('link.txt', 'link-dir/fixture.txt', 'internal-link/note.txt', 'sub', 'pipe', 'alias.txt'):
            with self.subTest(path=path):
                self.refuse('read_file', {'path': path}, 403)
        for path in ('link-dir', 'link-dir/sub', 'internal-link', '看板.md'):
            self.refuse('list_dir', {'path': path}, 403)

    def test_rejects_and_hides_sensitive_names(self):
        names = ('.env', '.env.local', 'secret.key', 'id_rsa', 'ledger.sqlite3', 'TOKEN', 'ID_ED25519.pub',
                 'a.PEM', 'a.p12', 'a.pfx', 'a.sqlite', 'a.db', 'CREDENTIALS.json', 'a.token')
        for name in names:
            (self.root / name).touch()
            for tool in ('read_file', 'list_dir'):
                with self.subTest(name=name, tool=tool):
                    self.assertIn('受保护', self.refuse(tool, {'path': name}, 403))
        (self.root / '.git').mkdir()
        (self.root / '.git' / 'config').touch()
        self.assertIn('受保护', self.refuse('read_file', {'path': '.git/config'}, 403))
        self.assertIn('受保护', self.refuse('list_dir', {'path': './.git'}, 403))
        self.assertEqual([entry['name'] for entry in self.tool('list_dir', {})[1]['entries']],
                         ['sub', '看板.md'])

    def test_database_sidecars_and_nested_sensitive_names_are_protected(self):
        names = ('ledger.sqlite3-wal', 'ledger.sqlite3-shm', 'ledger.sqlite-journal', 'dump.sqlite.sql',
                 'data.sqlite.bak', 'data.DB-wal', 'data.db-shm', 'data.db-journal',
                 'sub/ledger.sqlite3-wal', 'sub/.git/config', 'foo/.ENV', 'dir/server.KEY')
        for name in names:
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()
            for tool in ('read_file', 'list_dir'):
                with self.subTest(path=name, tool=tool):
                    self.assertIn('受保护', self.refuse(tool, {'path': name}, 403))

        expected = {'.': ['dir', 'foo', 'sub', '看板.md'], 'sub': ['note.txt'], 'foo': [], 'dir': []}
        for path, visible in expected.items():
            with self.subTest(path=path):
                self.assertEqual([entry['name'] for entry in self.tool('list_dir', {'path': path})[1]['entries']],
                                 visible)

    def test_redacts_configured_and_issued_values_without_masking_source_keywords(self):
        configured, window, issued = ('synthetic-config-fixture', 'synthetic-window-fixture',
                                      'synthetic-session-fixture')
        self.backend.intake.files.secrets = (configured,)
        self.backend.set_window_redaction_value(window)
        code = 'token = derive_value()\n'
        path = self.root / 'notes.txt'
        path.write_text(f'{code}{configured}\n{window}\n{issued}\n', encoding='utf-8')
        with patch.object(self.backend.identities, 'redaction_values', return_value=(issued,)):
            content = self.tool('read_file', {'path': path.name})[1]['content']
        self.assertTrue(content == code + '[REDACTED]\n' * 3, 'exact credential masking failed')

        prefix = 'x' * (65_536 - 3)
        path.write_text(prefix + configured, encoding='utf-8')
        result = self.tool('read_file', {'path': path.name})[1]
        self.assertTrue(result['truncated'])
        self.assertTrue(result['content'] == prefix + '[RE', 'credential fragment escaped the byte cap')

    def test_redacts_multiline_value_before_selecting_source_lines(self):
        fixture = 'fixture-header\r\nfixture-body'
        self.backend.intake.files.secrets = (fixture,)
        (self.root / 'notes.txt').write_bytes(f'first\n{fixture}\nlast\n'.encode())
        result = self.tool('read_file', {'path': 'notes.txt', 'start_line': 3, 'end_line': 4})[1]
        self.assertEqual((result['start_line'], result['end_line'], result['total_lines']), (3, 4, 4))
        self.assertTrue(result['content'] == '[REDACTED]\nlast\n', 'credential fragment escaped the line range')

    def test_binary_and_non_utf8_files_are_rejected(self):
        for content in (b'a\x00b', b'a\xffb', b'a' * 8191 + '界'.encode() + b'\0'):
            (self.root / 'binary').write_bytes(content)
            self.assertIn('UTF-8', self.refuse('read_file', {'path': 'binary'}, 400))
        (self.root / 'edge').write_bytes(b'a' * 8191 + '界'.encode())
        self.assertEqual(self.tool('read_file', {'path': 'edge'})[1]['content'], 'a' * 8191 + '界')

    def test_human_owner_supervisor_required(self):
        for name, trust, kind in (('external', 'external', 'supervisor'), ('worker', 'owner', 'worker')):
            self.assert_ineligible(*self.session(self.register(name, trust=trust, kind=kind)))
        # A legacy/unrecognized trust label must fail closed too.
        definition = self.store.get_bot(self.owner['id'])['definition'] | {'trust': 'colleague'}
        colleague = self.store.create_bot(uuid.uuid4().hex, 'colleague', definition)
        self.assert_ineligible(*self.session(colleague))
        for origin in ('event', 'dispatch'):
            session = self.store.create_session(uuid.uuid4().hex, self.owner['id'], 'fake', origin, 'test')
            token = self.backend.identities.issue(session['id'], self.owner['id'], 'owner')
            self.assert_ineligible(session, {'X-Anpai-Session': token})
        self.refuse('list_dir', {}, 403, {}, callback=False)

    def test_locked_and_current_trust_and_workspace_are_required(self):
        renamed = self.update(self.owner, name='renamed')
        self.assertEqual(self.tool('list_dir', {})[0], 200)
        self.update(renamed, trust='external')
        self.assert_ineligible(self.session_row, self.headers)

        external = self.register('promoted', trust='external')
        old_session, headers = self.session(external)
        promoted = self.update(external, trust='owner')
        self.assert_ineligible(old_session, headers)
        new_session, new_headers = self.session(promoted)
        self.assertEqual(self.tool('list_dir', {}, new_headers)[0], 200)
        self.update(promoted, workspace='test/sub')
        self.assert_ineligible(new_session, new_headers)

    def test_invalid_workspace_and_ended_session_fail_closed(self):
        (self.root / 'root-link').symlink_to(self.root / 'sub', target_is_directory=True)
        for path in ('/', 'missing', 'test/看板.md', 'test/root-link', ' '):
            with self.subTest(path=path):
                self.assert_ineligible(*self.session(self.register('bad root', workspace=path)))
        no_root = self.bot('legacy', kind='supervisor')
        self.assert_ineligible(*self.session(no_root))
        absolute = self.register('absolute', workspace=str(self.root))
        session, headers = self.session(absolute)
        self.assertEqual(self.tool('list_dir', {}, headers)[0], 200)
        ended = self.store.transition_session(session['id'], 'ended')
        self.assert_ineligible(ended, headers)

    def test_rechecks_authorization_after_read(self):
        from core.backend import workspace_read

        read_file = workspace_read._read_file

        def revoke(backend, fd, body):
            result = read_file(backend, fd, body)
            self.update(self.owner, trust='external')
            return result

        with patch.object(workspace_read, '_read_file', side_effect=revoke):
            self.refuse('read_file', {'path': '看板.md'}, 403)
