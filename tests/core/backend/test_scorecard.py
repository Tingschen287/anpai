"""A19: durable, evidence-based Run scorecards using the real ledger."""
import hashlib
import json
import time

from core.api import APIError
from core.backend import Backend, Connector, ledger
from core.backend.events import rows
from core.api.service import LocalService
from test_tasks import TaskFixture


class Worker(Connector):
    version, capabilities = 'test', {}

    def __init__(self):
        self.send_impl = lambda turn, text: None

    def start(self, session, executor):
        return 'native-' + session['id']

    def send(self, turn, text):
        self.send_impl(turn, text)


class ScorecardTests(TaskFixture):
    def open_backend(self):
        self.store = ledger(self.directory)
        self.addCleanup(self.store.close)
        self.worker = Worker()
        self.backend = Backend(self.store, self.directory, {'fake': self.worker})
        self.addCleanup(self.backend.close)

    def score(self, run, headers=None):
        return self.call('get_run_scorecard', id=run['id'], headers=headers)[1]

    def wait_run(self, run):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            current = self.store.get_run(run['id'])
            if current['status'] in ('done', 'failed', 'unknown'):
                return current
            time.sleep(.01)
        self.fail('Run did not settle')

    def dispatch(self, session, owner, send):
        self.worker.send_impl = send
        run = self.make_run(self.task(owner), session)
        self.wait_run(run)
        return run

    def test_dispatch_supervisor_and_scorecard_routes_coexist(self):
        service = LocalService(self.directory, backend=self.backend)
        routes = (
            ('get', '/v1/inbox/bot-id/items', 'get_inbox_items'),
            ('get', '/v1/dispatch/rules', 'get_dispatch_rules'),
            ('put', '/v1/dispatch/rules', 'put_dispatch_rules'),
            ('post', '/v1/tasks/task-id/dispatch', 'post_task_dispatch'),
            ('post', '/v1/supervisor/tools', 'post_supervisor_tool'),
            ('get', '/v1/connectors/fake/supervisor-capability', 'get_supervisor_capability'),
            ('get', '/v1/runs/run-id/scorecard', 'get_run_scorecard'),
        )
        registrations = [op['operationId'] for _, _, methods in service._routes for op in methods.values()]
        for method, path, operation in routes:
            with self.subTest(path=path, method=method):
                self.assertEqual(service.route(method, path)[0]['operationId'], operation)
                self.assertEqual(registrations.count(operation), 1)
                if operation != 'post_supervisor_tool':
                    self.assertIn(operation, self.backend.operations)

    def test_supervisor_cannot_bypass_whitelist_via_scorecard(self):
        self.worker.supervisor_capabilities = frozenset({'conversation', 'decision', 'task', 'dispatch',
                                                         'ledger_read_once'})
        supervisor = self.bot('supervisor', kind='supervisor')
        _, supervisor_headers = self.session(supervisor)
        worker = self.bot('worker')
        session, _ = self.session(worker)
        task = self.task(supervisor, headers=supervisor_headers)
        self.worker.send_impl = lambda turn, text: turn.finish('succeeded')
        run = self.make_run(task, session)
        self.wait_run(run)
        self.assertEqual(self.score(run)['run_id'], run['id'])
        self.error('FORBIDDEN', 'get_run_scorecard', id=run['id'], headers=supervisor_headers)
        self.error('FORBIDDEN', 'post_supervisor_tool', {'tool': 'scorecard', 'input': {}},
                   headers=supervisor_headers)

    def test_route_projects_actual_files_model_delta_and_restart(self):
        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        workdir = self.directory.parent / 'workspace' / 'test'
        (workdir / 'old.txt').write_text('old')
        def send(turn, text):
            (workdir / 'one.txt').write_text('first')
            (workdir / 'two.txt').write_text('second')
            turn.event('usage', {'basis': 'delta', 'input_tokens': 13, 'output_tokens': 5,
                                 'cached_input_tokens': 2})
            turn.finish('succeeded', {'model': 'actual-model'})
        run = self.dispatch(session, owner, send)
        self.assertEqual(LocalService(self.directory, backend=self.backend).route(
            'get', '/v1/runs/' + run['id'] + '/scorecard')[0]['operationId'], 'get_run_scorecard')
        score = self.score(run)
        self.assertEqual((score['requested_model'], score['actual_model']), ('m1', 'actual-model'))
        self.assertTrue(score['actual_model_ref'])
        self.assertIsNone(score['previous_run_id'])
        self.assertIsNone(score['change_reason'])
        self.assertEqual(score['artifact_dir'], 'test')
        self.assertEqual({(a['path'], a['sha256']) for a in score['artifacts']}, {
            ('test/one.txt', hashlib.sha256(b'first').hexdigest()),
            ('test/two.txt', hashlib.sha256(b'second').hexdigest())})
        self.assertEqual(score['usage']['basis'], 'delta')
        self.assertIsNone(score['usage']['baseline'])
        for key, value in [('input', 13), ('output', 5), ('cached_input', 2)]:
            self.assertEqual(score['usage'][key]['tokens'], value)
            self.assertEqual(score['usage'][key]['reliability'], 'verified')
        self.backend.close()
        self.store.close()
        self.open_backend()
        self.assertEqual(self.score(run), score)
        (workdir / 'one.txt').write_text('tampered')
        self.assertEqual([a['path'] for a in self.score(run)['artifacts']], ['test/two.txt'])

    def test_no_evidence_is_unknown_and_model_does_not_default_to_request(self):
        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        task = self.task(owner)
        run = self.store.create_run('not-started', self.run_input(task, session), status='queued')
        score = self.score(run)
        self.assertEqual(score['requested_model'], 'm1')
        self.assertIsNone(score['actual_model'])
        self.assertIsNone(score['actual_model_ref'])
        self.assertIsNone(score['artifact_dir'])
        self.assertEqual(score['artifacts'], [])
        for key in ('input', 'output', 'cached_input'):
            self.assertEqual(score['usage'][key]['reliability'], 'unknown')
            self.assertIsNone(score['usage'][key]['tokens'])

    def test_cumulative_baseline_same_session_survives_restart_and_rollback_is_unknown(self):
        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        def sender(values):
            def send(turn, text):
                turn.event('usage', dict(basis='cumulative', input_tokens=values[0],
                                         output_tokens=values[1], cached_input_tokens=values[2]))
                turn.finish('succeeded', {'model': 'actual'})
            return send
        first = self.dispatch(session, owner, sender((100, 40, 20)))
        a = self.score(first)['usage']
        self.assertEqual(a['basis'], 'cumulative')
        self.assertIsNone(a['baseline'])
        self.assertTrue(all(a[k]['tokens'] is None and a[k]['reliability'] == 'unknown'
                            for k in ('input', 'output', 'cached_input')))
        self.backend.close()
        self.store.close()
        self.open_backend()
        second = self.dispatch(session, owner, sender((107, 43, 22)))
        b = self.score(second)['usage']
        self.assertEqual(b['basis'], 'cumulative')
        self.assertEqual(b['baseline']['source_session_id'], session['id'])
        self.assertEqual(b['baseline']['source_turn_id'], first['id'])
        self.assertGreater(b['baseline']['checkpoint_seq'], 0)
        self.assertEqual([b['baseline'][k] for k in ('input_tokens', 'output_tokens', 'cached_input_tokens')], [100, 40, 20])
        self.assertEqual([(b[k]['tokens'], b[k]['reliability']) for k in ('input', 'output', 'cached_input')],
                         [(7, 'verified'), (3, 'verified'), (2, 'verified')])
        third = self.dispatch(session, owner, sender((90, 44, 23)))
        c = self.score(third)['usage']
        self.assertEqual((c['input']['tokens'], c['input']['reliability']), (None, 'unknown'))
        other, _ = self.session(bot)
        fourth = self.dispatch(other, owner, sender((110, 50, 25)))
        self.assertIsNone(self.score(fourth)['usage']['baseline'])

    def test_missing_invalid_overflow_and_late_events_are_unknown_per_dimension(self):
        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        def send(turn, text):
            turn.event('usage', {'basis': 'delta', 'input_tokens': 0, 'output_tokens': -1,
                                 'cached_input_tokens': 2 ** 63})
            turn.finish('succeeded', {'model': 'structured'})
            turn.event('usage', {'basis': 'delta', 'input_tokens': 99, 'output_tokens': 99,
                                 'cached_input_tokens': 99})
        run = self.dispatch(session, owner, send)
        usage = self.score(run)['usage']
        self.assertEqual((usage['input']['tokens'], usage['input']['reliability']), (0, 'verified'))
        for k in ('output', 'cached_input'):
            self.assertEqual((usage[k]['tokens'], usage[k]['reliability']), (None, 'unknown'))

    def test_unverified_old_usage_and_forged_text_are_not_promoted(self):
        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        def send(turn, text):
            turn.output('model: invented; quota exceeded; artifacts: pretend.txt\n')
            turn.event('usage', {'input_tokens': 13, 'output_tokens': 5})
            turn.finish('succeeded')
        run = self.dispatch(session, owner, send)
        score = self.score(run)
        self.assertIsNone(score['actual_model'])
        self.assertIsNone(score['change_reason'])
        self.assertEqual(score['artifacts'], [])
        self.assertEqual(score['usage']['basis'], 'unknown')
        self.assertIsNone(score['usage']['input']['tokens'])

    def test_external_caller_obeys_run_object_authorization(self):
        owner, bot = self.bot('owner'), self.bot('worker')
        other = self.bot('external', 'external')
        session, _ = self.session(bot)
        _, headers = self.session(other)
        run = self.dispatch(session, owner, lambda turn, text: turn.finish('succeeded'))
        with self.assertRaises(APIError) as cm:
            self.score(run, headers)
        self.assertEqual((cm.exception.status, cm.exception.code), (403, 'FORBIDDEN'))

    def test_automatic_fallback_uses_persisted_predecessor_and_failure_evidence(self):
        owner = self.bot('owner')
        first_bot = self.bot('first')
        second_bot = self.bot('second')
        session, _ = self.session(first_bot)
        def send(turn, text):
            if turn.session['bot_id'] == first_bot['id']:
                turn.finish('failed', {'code': 'QUOTA_EXHAUSTED'})
            else:
                turn.finish('succeeded', {'model': 'second-actual'})
        self.worker.send_impl = send
        first = self.make_run(self.task(owner), session)
        end = time.monotonic() + 5
        while time.monotonic() < end:
            found = rows(self.store, 'SELECT id FROM runs ORDER BY rowid')
            if len(found) == 2 and self.store.get_run(found[1]['id'])['status'] == 'done':
                break
            time.sleep(.01)
        self.assertEqual(len(found), 2)
        second = self.store.get_run(found[1]['id'])
        self.assertEqual(second['executor'], second_bot['id'])
        one, two = self.score(first), self.score(second)
        self.assertIsNone(one['actual_model'])
        self.assertIsNone(one['previous_run_id'])
        self.assertEqual(two['previous_run_id'], first['id'])
        self.assertEqual(two['change_reason']['kind'], 'automatic')
        self.assertEqual(two['change_reason']['code'], 'QUOTA_EXHAUSTED')
        self.assertTrue(two['change_reason']['evidence_ref'])
        self.backend.close()
        self.store.close()
        self.open_backend()
        self.assertEqual(self.score(second), two)

    def test_delta_events_are_deduplicated_and_ambiguous_ids_are_unknown(self):
        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        def sender(samples):
            def send(turn, text):
                for item in samples:
                    turn.event('usage', {'basis': 'delta', 'input_tokens': item[1], 'output_tokens': 1,
                                         'cached_input_tokens': 0, 'event_id': item[0]})
                turn.finish('succeeded')
            return send
        duplicate = self.dispatch(session, owner, sender([('a', 13), ('a', 13)]))
        self.assertEqual(self.score(duplicate)['usage']['input']['tokens'], 13)
        conflict = self.dispatch(session, owner, sender([('b', 13), ('b', 14)]))
        self.assertIsNone(self.score(conflict)['usage']['input']['tokens'])
        ambiguous = self.dispatch(session, owner, sender([(None, 13), (None, 13)]))
        self.assertEqual(self.score(ambiguous)['usage']['input']['reliability'], 'unknown')

    def test_counter_rollback_does_not_become_a_fresh_baseline(self):
        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        def sender(value):
            def send(turn, text):
                turn.event('usage', {'basis': 'cumulative', 'input_tokens': value,
                                     'output_tokens': value, 'cached_input_tokens': value})
                turn.finish('succeeded')
            return send
        for sample in (100, 90):
            self.dispatch(session, owner, sender(sample))
        third = self.dispatch(session, owner, sender(95))
        self.assertEqual(self.score(third)['usage']['input']['reliability'], 'unknown')
        self.assertIsNone(self.score(third)['usage']['input']['tokens'])

    def test_evidence_capture_failure_does_not_change_dispatch(self):
        from unittest.mock import patch
        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        with patch('core.backend.scorecard._files', side_effect=RecursionError):
            run = self.dispatch(session, owner, lambda turn, text: turn.finish('succeeded'))
        self.assertEqual(self.store.get_run(run['id'])['status'], 'done')
        self.assertIsNone(self.score(run)['artifact_dir'])

    def test_symlinks_and_hard_links_are_not_registered_as_artifacts(self):
        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        workdir = self.directory.parent / 'workspace' / 'test'
        outside = self.directory.parent / 'outside.txt'
        outside.write_text('outside')
        def send(turn, text):
            import os
            (workdir / 'symlink').symlink_to(outside)
            os.link(outside, workdir / 'hardlink')
            (workdir / 'visible.txt').write_text('inside')
            turn.finish('succeeded')
        run = self.dispatch(session, owner, send)
        self.assertEqual([ref['path'] for ref in self.score(run)['artifacts']], ['test/visible.txt'])
