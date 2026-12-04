"""Workspace-level Decisions belong to their workspace's default project, in that project's inbox only."""
import asyncio
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from core.api import LocalService
from core.backend import Backend, ledger
from core.store.workspace_checks import selected_path
from core.views import read_view

from test_service import request

START = datetime(2026, 12, 1, 9, 59, tzinfo=UTC)
FIRST = START + timedelta(minutes=1)
DAY = timedelta(days=1)
PLAN = {'id': 'workspace-daily', 'kind': 'health', 'schedule': '0 10 * * *', 'timezone': 'UTC'}
TARGET = {'kind': 'plugin', 'plugin_id': 'workspace'}
MOUNT = {'target': TARGET, 'action': 'mount'}


class WorkspaceHarness(unittest.TestCase):
    """A service on the real built-in schedule and workspace plugins, with one workspace selected."""

    def graph_connectors(self):
        return None

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.root / 'My Workspace'
        self.workspace.mkdir()
        self.data = self.root / 'data'
        self.store = ledger(self.data)
        self.addCleanup(lambda: self.store.close())
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.open_service()
        self.addCleanup(self.close_service)
        self.select('mount', str(self.workspace))
        self.store.update_plugin_access('schedule', expected_revision=1, enabled=True, grants=['events.emit'])
        self.runtime.sync_plugin('schedule')
        status, _, *_ = request(self.service, 'POST', '/v1/plugins/schedule/plans', PLAN,
                                headers={'Idempotency-Key': 'workspace-daily'})
        self.assertEqual(status, 201)

    def open_service(self):
        self.backend = Backend(self.store, self.data, self.graph_connectors())
        self.runtime = self.backend.m3
        self.runtime.schedule_override = START
        self.service = LocalService(self.data, self.backend, self.backend.events).start()
        self.backend.start()

    def close_service(self):
        self.service.close()
        self.backend.close()

    def restart(self):
        self.close_service()
        self.store.close()
        self.store = ledger(self.data)
        self.open_service()

    def select(self, action, path):
        # The durable terminal state of the HTTP action entry, as a ledger from before that entry has it.
        invocation = 'fixture-' + action
        self.store.create_action_invocation(invocation, 'local', TARGET, action, {'path': path},
                                            effect='local', outcome='allow', status='queued', shadow=False)
        self.store.start_local_action(invocation)
        self.store.record_gate_check(invocation, 'allow', shadow=False, status='succeeded')

    def action(self, action, path, key):
        status, saved, *_ = request(self.service, 'POST', '/v1/plugins/workspace/actions/' + action,
                                    {'target': TARGET, 'action': action, 'arguments': {'path': str(path)}},
                                    headers={'Idempotency-Key': key})
        self.assertEqual(status, 201, saved)
        return saved

    def output(self, saved):
        status, content, *_ = request(self.service, 'GET', '/v1/content/' + saved['output_ref']['sha256'])
        self.assertEqual(status, 200)
        return json.loads(content['text'])

    def mount(self, path, key):
        saved = self.action('mount', path, key)
        self.assertEqual(saved['status'], 'succeeded', saved)
        return saved

    def report(self):
        status, report, *_ = request(self.service, 'GET', '/v1/workspace/check')
        self.assertEqual(status, 200)
        return report

    def tick(self, when):
        async def scan():
            while self.runtime.schedule_builtin.state == 'initializing':
                await asyncio.sleep(.01)
            return await self.runtime.scan_schedules(when, manual=True)
        return asyncio.run_coroutine_threadsafe(scan(), self.runtime.loop).result(12)

    def decisions(self):
        status, page, *_ = request(self.service, 'GET', '/v1/decisions')
        self.assertEqual(status, 200)
        return page['items']

    def inbox(self, project, headers=None):
        status, body, *_ = request(self.service, 'GET', '/v1/views/inbox?project=' + project, headers=headers)
        return status, body['markdown'] if status == 200 else body

    def owned(self, project):
        return [row['id'] for row in read_view(self.store, 'inbox', project=project)]

    def failed_check(self, when, name='extra.tmp'):
        """A failing daily check of the selected workspace at `when`; returns its Decision's id."""
        (self.workspace / name).touch()
        self.assertTrue(self.tick(when))
        failed, = self.store.m5.list_workspace_checks(event_key=PLAN['id'] + ':' + when.strftime('%Y-%m-%dT%H:%M:%SZ'))
        self.assertFalse(failed['passed'])
        return failed['decision_id']


class WorkspaceProjectTests(WorkspaceHarness):
    def test_failed_daily_check_decision_is_owned_by_the_workspace_project_only(self):
        decision_id = self.failed_check(FIRST)
        decision, = self.decisions()
        # Ownership is a ledger fact: the Decision is still a plain question with no action.
        self.assertEqual((decision['id'], decision['action'], decision['action_approve_option']), (decision_id, None, None))
        self.assertEqual(self.store.m5.workspace_project(str(self.workspace)), 'my-workspace')
        # The workspace report names that project, so a window opens the right inbox without asking.
        report = self.report()
        self.assertEqual(({key: value for key, value in report.items() if key != 'default_project'},
                          report['default_project']),
                         ({'id': report['id'], 'passed': False,
                           'issues': [{'code': 'root_extra', 'path': 'extra.tmp'}]}, 'my-workspace'))
        self.assertTrue(report['id'].startswith('workspace:'))
        status, markdown = self.inbox('my-workspace')
        self.assertEqual(status, 200)
        self.assertIn(f'| {decision_id} | open | [{decision_id}](/v1/decisions#{decision_id}) |\n', markdown)
        for other in ('other-project', 'my-workspace-2'):
            status, markdown = self.inbox(other)
            self.assertEqual(status, 200, markdown)
            self.assertNotIn(decision_id, markdown)
        # The public read keeps its contract: project required, window bearer only.
        status, _, *_ = request(self.service, 'GET', '/v1/views/inbox')
        self.assertEqual(status, 400)
        self.assertEqual(request(self.service, 'GET', '/v1/views/inbox', auth=False)[0], 401)
        self.assertEqual(self.inbox('my-workspace', headers={'X-Anpai-Session': 'not-issued'})[0], 403)
        self.assertEqual(request(self.service, 'GET', '/v1/views/inbox?project=my-workspace', auth=False)[0], 401)

    def test_setup_receipts_and_the_report_name_the_project_that_is_kept(self):
        # An explicit check is the plugin's report of a path: it sets nothing up and names no project.
        checked = self.action('check', self.workspace, 'check-only')
        checked_output = self.output(checked)
        self.assertEqual(checked['status'], 'succeeded')
        self.assertIsNone(self.store.m5.workspace_project(str(self.workspace)))
        report = self.report()
        self.assertEqual(checked_output, {key: value for key, value in report.items() if key != 'default_project'})
        self.assertEqual(report['default_project'], 'my-workspace')

        other = self.root / 'Other Space'
        other.mkdir()
        mounted = self.mount(other, 'mount-other')
        self.assertEqual((self.output(mounted)['default_project'], self.report()['default_project']),
                         ('other-space', 'other-space'))
        missing = self.root / 'missing'
        failed = self.action('mount', missing, 'mount-missing')
        self.assertEqual((failed['status'], self.output(failed)), ('failed', {'error': {'code': 'path_not_found'}}))
        self.assertEqual(self.store.m5.list_workspace_projects(path=str(missing)), [])
        # Mounting again keeps the first project, and both reads still name it.
        again = self.mount(self.workspace, 'mount-again')
        self.assertEqual((self.output(again)['default_project'], self.report()['default_project']),
                         ('my-workspace', 'my-workspace'))
        # So does a receipt replayed after a restart.
        self.restart()
        replay = self.action('mount', self.workspace, 'mount-again')
        self.assertEqual((self.output(replay), self.report()['default_project']), (self.output(again), 'my-workspace'))

    def test_workspace_projects_and_decision_ownership_survive_restart_and_keep_workspaces_apart(self):
        first = self.failed_check(FIRST)
        self.restart()
        self.assertEqual(self.store.m5.workspace_project(str(self.workspace)), 'my-workspace')
        self.assertEqual(self.owned('my-workspace'), [first])
        (self.workspace / 'extra.tmp').unlink()
        second = self.failed_check(FIRST + DAY, 'another.tmp')
        self.assertEqual(self.owned('my-workspace'), [first, second])

        other = self.root / 'Other Space'
        other.mkdir()
        self.mount(other, 'mount-other')
        self.assertEqual(selected_path(self.store), str(other))
        (other / 'extra.tmp').touch()
        self.assertTrue(self.tick(FIRST + 2 * DAY))
        third, = self.owned('other-space')
        self.assertEqual(self.store.m5.workspace_project(str(other)), 'other-space')
        self.assertEqual(self.owned('my-workspace'), [first, second])
        self.assertEqual({row['path']: row['project'] for row in self.store.m5.list_workspace_projects()},
                         {str(self.workspace): 'my-workspace', str(other): 'other-space'})

    def test_workspace_selected_before_default_projects_gets_one_at_startup_and_old_decisions_move(self):
        self.close_service()
        self.store.create_decision('d-old-check', '工作空间日检发现 1 项问题（检查 check-old）。',
                                   ['已处理', '稍后处理'], '稍后处理')
        self.store.create_decision('d-unrelated', '确认外部事件草稿', ['批准', '拒绝'], '拒绝')
        self.store.m5.record_workspace_check('check-old', str(self.workspace), False,
                                             [{'code': 'root_extra', 'path': 'extra.tmp'}],
                                             event_key='old-daily', decision_id='d-old-check')
        self.assertIsNone(self.store.m5.workspace_project(str(self.workspace)))
        self.assertEqual(self.owned('my-workspace'), [])
        # A build that knows default projects assigns the selected workspace's project when it starts,
        # and the workspace's older projectless check Decisions move with it. Others stay as they were.
        self.restart()
        self.assertEqual(self.store.m5.workspace_project(str(self.workspace)), 'my-workspace')
        self.assertEqual(self.report()['default_project'], 'my-workspace')
        self.assertEqual(self.owned('my-workspace'), ['d-old-check'])
        self.assertEqual({d['id'] for d in self.decisions()}, {'d-old-check', 'd-unrelated'})
        new = self.failed_check(FIRST, 'new.tmp')
        self.assertEqual(self.owned('my-workspace'), ['d-old-check', new])
        self.restart()
        self.assertEqual(self.owned('my-workspace'), ['d-old-check', new])


class WorkspaceGraphProjectTests(WorkspaceHarness):
    """With the built-in Graph configured, the workspace's first bound project is its default."""

    # The Graph workspace is the parent of the mounted workspaces: a project can sit inside one
    # workspace, and another outside both.
    def graph_connectors(self):
        return {'claude-code': SimpleNamespace(workspace=self.root)}

    def configure_graph(self, projects, *, enabled=True):
        for name in projects.values():
            (self.root / name).mkdir(parents=True, exist_ok=True)
        (self.data / 'plugins/graph/projects.json').write_text(json.dumps(projects), encoding='utf-8')
        access = self.store.get_plugin_access('graph')
        self.store.update_plugin_access('graph', expected_revision=access['revision'], enabled=enabled, grants=[])

    def test_the_first_configured_project_under_the_workspace_is_its_default(self):
        self.configure_graph({'zeta': 'My Workspace/00.projects/zeta', 'outside': 'elsewhere/project',
                              'alpha': 'My Workspace/00.projects/alpha'})
        decision_id = self.failed_check(FIRST)
        self.assertEqual(self.store.m5.workspace_project(str(self.workspace)), 'alpha')
        self.assertEqual((self.report()['default_project'], self.owned('alpha')), ('alpha', [decision_id]))
        for other in ('zeta', 'outside', 'my-workspace'):
            self.assertEqual(self.owned(other), [], other)

    def test_the_configuration_binds_a_disabled_graph_as_well_as_an_enabled_one(self):
        self.configure_graph({'alpha': 'My Workspace/00.projects/alpha'}, enabled=False)
        decision_id = self.failed_check(FIRST)
        self.assertEqual((self.report()['default_project'], self.owned('alpha')), ('alpha', [decision_id]))

    def test_a_workspace_without_a_project_is_named_after_itself_unless_that_id_is_taken(self):
        self.configure_graph({'zeta': 'elsewhere/project', 'zeta-2': 'elsewhere/other'})
        taken = self.root / 'Zeta'
        taken.mkdir()
        self.mount(taken, 'mount-zeta')
        self.assertEqual(self.store.m5.workspace_project(str(taken)), 'zeta-3')
        free = self.root / '安排'
        free.mkdir()
        self.mount(free, 'mount-free')
        self.assertEqual(self.store.m5.workspace_project(str(free)), 'workspace')

    def test_an_unreadable_graph_configuration_binds_no_project(self):
        self.configure_graph({'alpha': 'My Workspace/00.projects/alpha', 'bad': '../escape'})
        self.assertEqual(self.store.m5.workspace_project(str(self.workspace)), None)
        decision_id = self.failed_check(FIRST)
        self.assertEqual(self.store.m5.workspace_project(str(self.workspace)), 'my-workspace')
        self.assertEqual(self.owned('my-workspace'), [decision_id])


if __name__ == '__main__':
    unittest.main()
