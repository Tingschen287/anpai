"""Weekly review against the real ledger and the candidate POST handler."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core.backend import Backend, ledger
from core.backend.redact import decision_history
from core.backend.sessions import save_text
from core.lines_knowledge import review_proposals, weekly_review
from core.store.line_tasks import LineTasks
from core.testing.m5_candidates import task_source


class WeeklyReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir='/private/tmp')))
        self.data = self.root / 'data'
        self.open_ledger()
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')

    def open_ledger(self):
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.data)

    def submit(self, key, text, *, trust='owner', target='memory', task=None):
        source = task or task_source(self.backend, key, trust)
        _, candidate = self.backend.handle('post_memory', {}, {}, {
            **source, 'target': target, 'dedupe_key': key,
            'content_ref': save_text(self.backend, text, 'local'),
        }, {'Idempotency-Key': key})
        return candidate

    def tick(self, key, kind='weekly'):
        return weekly_review.consume_schedule(self.backend.m3, {'id': key}, {'kind': kind})

    def test_builtin_schedule_bundles_candidate_when_due(self):
        candidate = self.submit('scheduled', 'Synthetic weekly proposal')
        due = datetime(2026, 12, 4, tzinfo=UTC)
        runtime = self.backend.m3
        runtime.schedule_override = due - timedelta(minutes=1)
        self.addCleanup(self.backend.close)
        self.backend.start()
        self.store.update_plugin_access('schedule', expected_revision=1, enabled=True, grants=['events.emit'])
        runtime.sync_plugin('schedule')
        plan = {'id': 'weekly-review', 'kind': 'weekly', 'schedule': '0 0 * * 5', 'timezone': 'UTC'}
        status, _ = self.backend.handle('post_schedule_plans', {}, {}, plan, {'Idempotency-Key': plan['id']})
        self.assertEqual(status, 201)
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'proposed')

        scan = runtime.scan_schedules(due, manual=True)
        self.assertTrue(asyncio.run_coroutine_threadsafe(scan, runtime.loop).result(12))
        attempt, = runtime.plans.attempts_page(plan['id'], None, 0, 10)['items']
        self.assertEqual(attempt['result'], 'confirmed')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
        self.assertEqual(weekly_review.receipt(self.store, attempt['event_id'])['candidate_ids'], [candidate['id']])

    def test_exact_preview_and_source_survive_restart(self):
        text = '合成第一行\r\n合成第二行\n'
        candidate = self.submit('external', text, trust='external')
        self.assertIsNone(self.tick('daily', 'daily'))
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'proposed')
        report = self.tick('weekly')
        proposal = review_proposals.get(self.store, candidate['id'])
        path = proposal['path']
        diff = f'--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,2 @@\n+合成第一行\r\n+合成第二行\n'
        self.assertTrue(path.startswith('03.knowledge/memory/'))
        self.assertEqual(proposal['diff'], diff)
        self.assertEqual(proposal['diff_sha256'], sha256(diff.encode()).hexdigest())
        self.assertEqual((proposal['state'], proposal['origin_trust'], proposal['source']),
                         ('bundled', 'external', candidate['content_ref']))
        decision = self.store.get_decision(proposal['decision_id'])
        self.assertEqual(decision['state'], 'open')
        self.assertIn(diff, decision_history(decision, ())['context'])
        self.assertEqual(decision['action']['arguments'], {'candidate_id': candidate['id']})
        self.store.close()
        self.open_ledger()
        self.assertEqual(self.tick('weekly'), report)
        self.assertEqual(review_proposals.get(self.store, candidate['id']), proposal)
        self.assertEqual(len(self.store.list_decisions()), 1)
        self.assertFalse((self.root / 'workspace').exists())

    def test_same_tick_freezes_membership_under_concurrency(self):
        first = self.submit('first', 'first\n')
        with ThreadPoolExecutor(max_workers=4) as pool:
            reports = list(pool.map(self.tick, ['first-week'] * 4))
        self.assertEqual(reports, [reports[0]] * 4)
        later = self.submit('later', 'later')
        self.assertEqual(self.tick('first-week'), reports[0])
        self.assertEqual(self.store.m5.get_candidate(later['id'])['state'], 'proposed')
        self.assertEqual(self.tick('next-week')['candidate_ids'], [later['id']])
        self.assertEqual(reports[0]['candidate_ids'], [first['id']])
        self.assertEqual(len(self.store.list_decisions()), 2)
        self.assertTrue(review_proposals.get(self.store, later['id'])['diff'].endswith(
            '+later\n\\ No newline at end of file\n'))

    def test_rule_suggestion_needs_distinct_trusted_occurrences(self):
        text = '合成纠正'
        before = deepcopy(self.backend.action_gate.catalog)
        a = self.submit('rule-a', text, target='rule')
        self.submit('rule-a-duplicate', text, target='rule',
                    task={key: a[key] for key in ('task_id', 'line_id')})
        original_task = self.store.get_task(a['task_id'])
        event = self.store.get_event(original_task['created_by'].removeprefix('event:'))
        line = self.store.m5.create_line(self.store.m5.get_line(a['line_id']) | {'id': 'second-line'})
        another_task = LineTasks(self.store).create_for_event(line, event)
        self.submit('same-event-second-line', text, target='rule',
                    task={'task_id': another_task['id'], 'line_id': line['id']})
        self.submit('rule-external', text, target='rule', trust='external')
        self.tick('first-week')
        self.assertEqual(weekly_review.rule_suggestions(self.store), [])
        b = self.submit('rule-b', text, target='rule')
        self.tick('second-week')
        suggestions = weekly_review.rule_suggestions(self.store, text=text)
        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]['candidate_ids'], [a['id'], b['id']])
        self.assertEqual(suggestions[0]['source'], a['content_ref'])
        self.assertEqual(weekly_review.rule_suggestions(self.store, text='other'), [])
        self.submit('rule-c', text, target='rule')
        self.tick('third-week')
        self.assertEqual(weekly_review.rule_suggestions(self.store), suggestions)
        self.assertEqual(self.backend.action_gate.catalog, before)
        self.assertFalse((self.root / 'workspace').exists())

    def test_changed_content_is_deferred_without_blocking_other_candidates(self):
        old, valid = self.submit('changed', 'original'), self.submit('valid', 'other\n')
        source = self.data / old['content_ref']['path']
        source.write_text('tampered', encoding='utf-8')
        result = self.tick('weekly')
        self.assertEqual(result, {'candidate_ids': [valid['id']], 'deferred': [old['id']]})
        self.assertEqual(self.store.m5.get_candidate(old['id'])['state'], 'proposed')
        self.assertEqual(len(self.store.list_decisions()), 1)
        source.write_text('original', encoding='utf-8')
        self.assertEqual(self.tick('weekly'), result)
        self.assertEqual(self.tick('next-week')['candidate_ids'], [old['id']])
