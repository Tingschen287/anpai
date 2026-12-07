"""Legacy handoff index: exercise ledger records through the public read endpoint."""
import http.client
import json
import re
import tempfile
import unittest
from pathlib import Path

from core.api import LocalService
from core.backend import Backend, ledger, views_routes
from core.backend.sessions import save_text
from core.views import render_legacy


HEADERS = ('会话', '归哪个主会话', '交接', '停点')


def old_table_cells(line):
    # Equivalent to the old main-session hook's table_cells helper.
    line = line.strip()
    if '|' not in line:
        return []
    if line.startswith('|'):
        line = line[1:]
    if line.endswith('|') and not line.endswith(r'\|'):
        line = line[:-1]
    return [cell.strip().replace(r'\|', '|') for cell in re.split(r'(?<!\\)\|', line)]


def old_index_rows(markdown):
    # The hook locates the required header and separator, then reads rows by column.
    lines = markdown.splitlines()
    for index, line in enumerate(lines[:-1]):
        headers = old_table_cells(line)
        if not all(header in headers for header in HEADERS):
            continue
        separator = old_table_cells(lines[index + 1])
        if len(separator) != len(headers) or not all(
            re.fullmatch(r':?-{3,}:?', cell.replace(' ', '')) for cell in separator
        ):
            continue
        columns = {key: headers.index(key) for key in HEADERS}
        result = []
        for row in lines[index + 2:]:
            cells = old_table_cells(row)
            if not cells:
                break
            if len(cells) <= max(columns.values()):
                continue
            result.append(tuple(cells[columns[key]] for key in HEADERS))
        return headers, result
    raise AssertionError('legacy index table not found')


class HandoffIndexExportTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        self.store = ledger(self.root / 'data')
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.root / 'data')
        self.addCleanup(self.backend.close)
        self.service = LocalService(self.root / 'data', self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)
        self.store.create_bot('worker', 'Worker', {'type': 'worker'})
        self.store.create_bot('manager-id', 'manager-a', {'type': 'manager'})
        self.store.create_bot('manager-pipe', 'manager|a', {'type': 'manager'})
        self.store.create_bot('manager-other', 'manager-b', {'type': 'manager'})
        for session in ('session-alpha', 'session-clean', 'session-other', 'session-cross'):
            self.store.create_session(session, 'worker', 'fake', 'human', '.')
            self.store.register_input_resource(session, 'fake')
            self.store.link_session_resource(session, session)
        for task, project, owner in (('task-a', 'project-a', 'manager-pipe'),
                                      ('task-a2', 'project-a', 'manager-id'),
                                      ('task-b', 'project-b', 'manager-other')):
            self.store.create_task(task, {'title': task, 'owner_bot': owner, 'change': False,
                                         'graph_ref': {'project': project, 'node': task}}, 'local')
            with self.store._write():
                self.store._conn.execute("INSERT INTO projection_context VALUES(?,'running')", (task,))
                self.store._conn.execute("UPDATE tasks SET state='running',revision=2 WHERE id=?", (task,))
                self.store._conn.execute('DELETE FROM projection_context WHERE task_id=?', (task,))
        self.refs = {}
        self.stop('stop-a', 'session-alpha', 'task-a')
        self.handoff('handoff-one', 'session-alpha', 'task-a', 'manager-id')
        self.handoff('handoff-two', 'session-alpha', 'task-a2', 'manager-pipe')
        self.handoff('handoff-clean', 'session-clean', 'task-a2', 'manager-id')
        self.stop('stop-b', 'session-other', 'task-b')
        self.handoff('handoff-other', 'session-other', 'task-b', 'manager-other')
        self.stop('stop-cross-b', 'session-cross', 'task-b')
        self.handoff('handoff-cross-a', 'session-cross', 'task-a2', 'manager-id')

    def run_turn(self, identifier, session, task):
        self.store.create_run(identifier, {'task_id': task, 'executor': 'worker', 'model': 'fixture',
            'effort': 'low', 'session_id': session, 'bot_version': 1, 'task_revision': 2}, status='running')
        self.store.create_turn(identifier, session)

    def stop(self, identifier, session, task):
        self.run_turn(identifier, session, task)
        ref = save_text(self.backend, 'Synthetic stop ' + identifier, 'local')
        self.store.transition_turn(identifier, 'cancel_pending')
        self.store.add_turn_stop_evidence(identifier, 'execution_stopped', ref)
        self.store.transition_turn(identifier, 'interrupted')
        self.store.transition_run(identifier, 'failed')

    def handoff(self, identifier, session, task, recipient, *, thread=None):
        self.run_turn(identifier, session, task)
        ref = save_text(self.backend, 'Synthetic handoff ' + identifier, 'local')
        self.refs[identifier] = ref
        self.store.transition_turn(identifier, 'succeeded')
        self.store.append_message(session, {'mid': identifier, 'thread': thread or task, 'from': 'worker',
            'to': recipient, 'kind': 'handoff', 'trust': 'owner', 'hop': 0, 'body_ref': ref},
            turn_id=identifier)
        self.store.transition_run(identifier, 'done')

    def call(self, path, *, method='GET', body=None, key='fixture-key'):
        connection = http.client.HTTPConnection(*self.service.address, timeout=4)
        headers = {'Authorization': 'Bearer ' + self.service.token,
                   'Content-Type': 'application/json', 'Idempotency-Key': key}
        try:
            connection.request(method, path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def export(self, project):
        status, body = self.call('/v1/views/handoff/export?project=' + project)
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {'markdown'})
        return body['markdown']

    def test_fields_are_ledger_values_and_old_reader_finds_every_project_row(self):
        text = self.export('project-a')
        self.assertTrue(text.startswith('<!-- 由安排生成，勿手改 -->\n'))
        headers, rows = old_index_rows(text)
        self.assertEqual(headers, list(HEADERS))
        expected = [('session-alpha', 'manager|a', 'handoff-one', 'interrupted'),
                    ('session-alpha', 'manager-a', 'handoff-two', 'interrupted'),
                    ('session-clean', 'manager-a', 'handoff-clean', '暂无停点'),
                    ('session-cross', 'manager-a', 'handoff-cross-a', '暂无停点')]
        self.assertEqual(rows, [(session, recipient, self.refs[mid]['path'], stop)
                                for session, recipient, mid, stop in expected])
        self.assertNotIn('manager-b', text)
        self.assertNotIn(self.refs['handoff-other']['sha256'], text)
        self.assertTrue(all(row[3] for row in rows))

    def test_all_splitlines_separators_keep_one_readable_four_column_row(self):
        separators = ('\n', '\r', '\r\n', '\v', '\f', '\x1c', '\x1d', '\x1e',
                      '\x85', '\u2028', '\u2029')
        for separator in separators:
            with self.subTest(separator=repr(separator)):
                bot = self.store.get_bot('manager-id')
                self.store.update_bot('manager-id', bot['definition'], bot['version'],
                                      name='before' + separator + 'after')
                headers, records = old_index_rows(self.export('project-a'))
                self.assertEqual(headers, list(HEADERS))
                self.assertEqual(len(records), 4)
                expected_name = 'before' + ('  ' if separator == '\r\n' else ' ') + 'after'
                matching = [row for row in records if row[2] == self.refs['handoff-clean']['path']]
                self.assertEqual(matching, [('session-clean', expected_name,
                                             self.refs['handoff-clean']['path'], '暂无停点')])

    def test_each_relative_reference_resolves_to_the_original_content(self):
        _, rows = old_index_rows(self.export('project-a'))
        expected = ['handoff-one', 'handoff-two', 'handoff-clean', 'handoff-cross-a']
        for row, mid in zip(rows, expected):
            with self.subTest(mid=mid):
                relative = row[2]
                self.assertFalse(relative.startswith('/'))
                self.assertNotIn('..', Path(relative).parts)
                self.assertEqual((self.root / 'data' / relative).read_text(), 'Synthetic handoff ' + mid)
                status, body = self.call('/v1/content/' + self.refs[mid]['sha256'])
                self.assertEqual(status, 200)
                self.assertEqual(body['body_ref'], self.refs[mid])
                self.assertEqual(body['text'], 'Synthetic handoff ' + mid)

    def test_turn_run_identifies_project_when_thread_is_not_a_task(self):
        self.handoff('linked-run-handoff', 'session-clean', 'task-a2', 'manager-pipe', thread='free-thread')
        self.handoff('cross-thread-handoff', 'session-clean', 'task-a2', 'manager-pipe', thread='task-b')
        _, rows = old_index_rows(self.export('project-a'))
        other = self.export('project-b')
        for mid in ('linked-run-handoff', 'cross-thread-handoff'):
            self.assertIn(('session-clean', 'manager-a', self.refs[mid]['path'], '暂无停点'), rows)
            self.assertNotIn(self.refs[mid]['path'], other)

    def test_empty_project_has_only_generated_header_and_table_header(self):
        self.assertEqual(self.export('project-empty'), '<!-- 由安排生成，勿手改 -->\n'
                         '| 会话 | 归哪个主会话 | 交接 | 停点 |\n|---|---|---|---|\n')

    def test_two_rebuilds_keep_export_bytes_identical(self):
        views_routes.startup(self.backend)
        views_routes.configure(self.backend, self.root / 'exports')
        request = {'target': {'kind': 'core'}, 'action': 'rebuild_views',
                   'arguments': {'project': 'project-a'}}
        first = self.export('project-a').encode('utf-8')
        for number in range(2):
            status, action = self.call('/v1/actions', method='POST', body=request, key='rebuild-' + str(number))
            self.assertEqual((status, action['status']), (201, 'succeeded'))
            self.assertEqual(first, self.export('project-a').encode('utf-8'))

    def test_unscoped_export_keeps_handoffs_with_no_known_project(self):
        ref = save_text(self.backend, 'Synthetic unassigned handoff', 'local')
        self.store.append_message('session-clean', {'mid': 'unassigned', 'thread': 'no-task',
            'from': 'worker', 'to': 'manager-id', 'kind': 'handoff', 'trust': 'owner',
            'hop': 0, 'body_ref': ref})
        _, rows = old_index_rows(render_legacy(self.store))
        self.assertIn(('session-clean', '未记录归属', ref['path'], '暂无停点'), rows)
        self.assertNotIn(ref['sha256'], self.export('project-a'))

    def test_unscoped_handoff_never_inherits_an_unassigned_task_stop(self):
        self.store.create_task('task-unassigned', {'title': 'unassigned',
            'owner_bot': 'manager-id', 'change': False}, 'local')
        with self.store._write():
            self.store._conn.execute("UPDATE tasks SET state='running',revision=2 WHERE id='task-unassigned'")
        self.stop('stop-unassigned', 'session-clean', 'task-unassigned')
        self.handoff('unassigned-run', 'session-clean', 'task-unassigned', 'manager-id')
        ref = save_text(self.backend, 'Synthetic unassigned without task', 'local')
        self.store.append_message('session-clean', {'mid': 'unassigned-no-task', 'thread': 'no-task',
            'from': 'worker', 'to': 'manager-id', 'kind': 'handoff', 'trust': 'owner',
            'hop': 0, 'body_ref': ref})
        _, records = old_index_rows(render_legacy(self.store))
        self.assertIn(('session-clean', 'manager-a', self.refs['unassigned-run']['path'], '暂无停点'), records)
        self.assertIn(('session-clean', '未记录归属', ref['path'], '暂无停点'), records)
        self.assertIn(('session-alpha', 'manager|a', self.refs['handoff-one']['path'], 'interrupted'), records)

    def test_old_reader_also_reads_an_independent_old_sample(self):
        sample = ('# 旧索引\n| 会话 | 归哪个主会话 | 交接 | 停点 |\n'
                  '|---|---|---|---|\n| old-session | old-manager | notes/old.md | 未开工 |\n')
        headers, rows = old_index_rows(sample)
        self.assertEqual(headers, list(HEADERS))
        self.assertEqual(rows, [('old-session', 'old-manager', 'notes/old.md', '未开工')])
        pending = [(row[0], row[2]) for row in rows if 'old-manager' in row[1] and '未开工' in row[3]]
        self.assertEqual(pending, [('old-session', 'notes/old.md')])


if __name__ == '__main__':
    unittest.main()
