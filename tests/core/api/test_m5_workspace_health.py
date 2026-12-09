"""M5 daily checks through the real schedule and workspace stdio plugins."""
import asyncio
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from core.api import LocalService
from core.backend import Backend, ledger
from core.store.schedule_rules import utc_stamp

from test_service import request


START = datetime(2026, 12, 1, 9, 59, tzinfo=UTC)
FIRST = START + timedelta(minutes=1)
PLAN = {'id': 'workspace-daily', 'kind': 'health', 'schedule': '0 10 * * *', 'timezone': 'UTC'}


class WorkspaceHealthTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.data = self.root / 'data'
        self.store = ledger(self.data)
        self.addCleanup(lambda: self.store.close())
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.open_service()
        self.addCleanup(self.close_service)
        self.select_workspace('mount')
        self.store.update_plugin_access('schedule', expected_revision=1, enabled=True, grants=['events.emit'])
        self.runtime.sync_plugin('schedule')
        status, _, *_ = request(self.service, 'POST', '/v1/plugins/schedule/plans', PLAN,
                                headers={'Idempotency-Key': 'workspace-daily'})
        self.assertEqual(status, 201)

    def open_service(self):
        self.backend = Backend(self.store, self.data)
        self.runtime = self.backend.m3
        self.runtime.schedule_override = START
        self.service = LocalService(self.data, self.backend, self.backend.events).start()
        self.backend.start()

    def close_service(self):
        self.service.close()
        self.backend.close()

    def select_workspace(self, action, **arguments):
        # P04 supplies the HTTP action entry point. Set up its durable terminal
        # state here so this test can run before that integration lands.
        invocation = 'fixture-' + action
        self.store.create_action_invocation(invocation, 'local', {'kind': 'plugin', 'plugin_id': 'workspace'},
            action, {'path': str(self.workspace), **arguments}, effect='local',
            outcome='allow', status='queued', shadow=False)
        self.store.start_local_action(invocation)
        self.store.record_gate_check(invocation, 'allow', shadow=False, status='succeeded')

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

    def test_health_failure_is_traceable_and_replay_survives_restart(self):
        self.assertTrue(self.tick(FIRST))
        healthy, = self.store.m5.list_workspace_checks(path=str(self.workspace))
        self.assertTrue(healthy['passed'])
        self.assertIsNone(healthy['decision_id'])
        self.assertEqual(self.decisions(), [])

        marker = self.workspace / 'extra.tmp'
        marker.write_text('synthetic', encoding='utf-8')
        due = FIRST + timedelta(days=1)
        finish = self.runtime.plans.finish_attempt
        with patch.object(self.runtime.plans, 'finish_attempt', side_effect=lambda seq, ack: finish(seq)):
            self.assertFalse(self.tick(due))  # The check committed but the schedule ACK was lost.
        failed, = self.store.m5.list_workspace_checks(event_key=PLAN['id'] + ':' + utc_stamp(due))
        self.assertFalse(failed['passed'])
        self.assertEqual(failed['issues'], [{'code': 'root_extra', 'path': 'extra.tmp'}])
        decision, = self.decisions()
        self.assertEqual((decision['id'], decision['state']), (failed['decision_id'], 'open'))
        self.assertIn(failed['id'], decision['context'])
        self.assertEqual(decision['context'].splitlines(), [
            '工作空间检查发现 1 个问题',
            f'根目录多了「extra.tmp」（检查 {failed["id"]}）'])
        stream = self.store.stream_events(limit=100)['items']
        self.assertEqual([e['data']['id'] for e in stream if e['type'] == 'check.failed'], [failed['id']])
        self.assertEqual([e['data']['id'] for e in stream if e['type'] == 'decision.created'], [decision['id']])
        self.assertEqual(marker.read_text(encoding='utf-8'), 'synthetic')

        self.close_service()
        self.store.close()
        self.store = ledger(self.data)
        self.open_service()
        self.assertTrue(self.tick(due + timedelta(seconds=61)))
        self.assertEqual(self.runtime.plans.get(PLAN['id'])['last_confirmed_nominal_utc'], utc_stamp(due))
        self.assertEqual(self.decisions(), [decision])
        self.assertEqual(self.store.m5.list_workspace_checks(path=str(self.workspace)), [healthy, failed])

    def test_check_decisions_name_the_real_problem_and_the_project(self):
        """评审：整个目录查不了时不能写「没认出来」；账本对不上要写项目名。"""
        from core.backend.workspace_health import _check_context, _issue_text
        self.assertEqual(_check_context([{'code': 'path_not_found', 'path': '.'}], 'check-1').splitlines(),
                         ['工作空间检查没做成',
                          '工作空间的目录找不到了，可能被挪走或删掉了（检查 check-1）'])
        self.assertEqual(_check_context([{'code': 'permission_denied', 'path': '.'}], 'check-2').splitlines(),
                         ['工作空间检查没做成', '工作空间的目录读不了（检查 check-2）'])
        self.assertEqual(_check_context([{'code': 'path_conflict', 'path': '.'}], 'check-3').splitlines(),
                         ['工作空间检查没做成', '工作空间的目录不能用了，可能被换成了文件或链接（检查 check-3）'])
        self.assertEqual(_issue_text({'code': 'chain_hash',
                                      'path': '00.projects/my-project/4.eval/control/events.jsonl'}),
                         '「my-project」的账本对不上')
        self.assertEqual(_issue_text({'code': 'chain_hash', 'path': 'other/ledger.jsonl'}),
                         '「other/ledger.jsonl」的账本对不上')
        self.assertEqual(_issue_text({'code': 'frontmatter_invalid', 'path': '00.projects/p/work-graph.yaml'}),
                         '「00.projects/p/work-graph.yaml」的内容看不懂')
        self.assertEqual(_issue_text({'code': 'frontmatter_invalid', 'path': '00.projects/p/README.md'}),
                         '「00.projects/p/README.md」开头的信息格式不对')

    def test_settings_reports_current_issues_without_creating_decisions(self):
        (self.workspace / 'extra.tmp').touch()
        status, report, *_ = request(self.service, 'GET', '/v1/workspace/check')
        self.assertEqual(status, 200)
        self.assertEqual(report['issues'], [{'code': 'root_extra', 'path': 'extra.tmp'}])
        self.assertEqual(self.decisions(), [])

    def test_disabled_workspace_is_not_checked(self):
        self.select_workspace('initialize', enabled=False)
        (self.workspace / 'extra.tmp').touch()
        self.assertTrue(self.tick(FIRST))
        self.assertEqual(self.store.m5.list_workspace_checks(), [])
        self.assertEqual(self.decisions(), [])
