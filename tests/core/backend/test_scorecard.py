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

    def test_scan_skips_caches_and_checks_only_registered_files(self):
        import os
        from unittest.mock import patch
        from core.backend import scorecard

        root = self.directory.parent / 'workspace' / 'test'
        for name in scorecard._IGNORED_DIRS:
            (root / name).mkdir()
            (root / name / 'cache').write_bytes(b'old')
        initial = scorecard.snapshot(self.backend, {'workdir': 'test'})
        self.assertEqual(initial['files'], {})
        for name in scorecard._IGNORED_DIRS:
            (root / name / 'cache').write_bytes(b'new')
        (root / 'sub').mkdir()
        for name in ('result', 'sub/result', 'changed', 'linked'):
            (root / name).write_bytes(b'ok')
        evidence = scorecard.capture(self.backend, initial)
        digest = hashlib.sha256(b'ok').hexdigest()
        expected = [{'path': 'test/' + name, 'sha256': digest}
                    for name in ('changed', 'linked', 'result', 'sub/result')]
        self.assertEqual(evidence['artifacts'], expected)
        (root / 'changed').write_bytes(b'bad')
        os.link(root / 'linked', root / 'alias')
        (root / 'link').symlink_to(root / 'result')
        (root / 'dirlink').symlink_to(root / 'sub')
        (root.parent / 'outside').write_bytes(b'ok')
        for path in ('', 'test/', 'test/link', 'test/dirlink/result', 'test/../outside',
                     'test/sub/../result', 'test/missing', str(root / 'result'), 'test/' + str(root / 'result')):
            evidence['artifacts'].append({'path': path, 'sha256': digest})
        with patch.object(scorecard, '_files', side_effect=AssertionError):
            self.assertEqual(scorecard._artifacts(self.backend, evidence), ('test', expected[2:]))

    def test_scan_budgets_discard_partial_evidence_and_allow_dispatch(self):
        from unittest.mock import patch
        from core.backend import scorecard

        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        root = self.directory.parent / 'workspace' / 'test'
        initial = scorecard.snapshot(self.backend, {'workdir': 'test'})
        (root / 'a').write_bytes(b'ab')
        (root / 'sub').mkdir()
        (root / 'sub/b').write_bytes(b'cd')
        for key, limit in [('MAX_SCAN_FILES', 1), ('MAX_SCAN_BYTES', 3), ('MAX_SCAN_SECONDS', 0)]:
            with self.subTest(key=key), patch.object(scorecard, key, limit):
                self.assertIsNone(scorecard.snapshot(self.backend, {'workdir': 'test'}))
                self.assertIsNone(scorecard.capture(self.backend, initial))
                run = self.dispatch(session, owner, lambda turn, text: turn.finish('succeeded'))
                self.assertEqual(self.store.get_run(run['id'])['status'], 'done')
                self.assertIsNone(self.score(run)['artifact_dir'])

            def finish_over_budget(turn, text):
                (root / 'new').write_text(key)
                with patch.object(scorecard, key, limit):
                    turn.finish('succeeded')

            run = self.dispatch(session, owner, finish_over_budget)
            self.assertEqual(self.store.get_run(run['id'])['status'], 'done')
            self.assertIsNone(self.score(run)['artifact_dir'])

    def test_finish_and_scorecard_verify_without_writer(self):
        import sqlite3
        import threading
        from unittest.mock import patch
        from core.backend import scorecard

        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)
        observed = []

        def checked(function):
            def check(*args):
                available = []
                def probe():
                    if not self.store._lock.acquire(timeout=0.5):
                        return
                    try:
                        conn = sqlite3.connect(self.directory / 'ledger.sqlite3', timeout=0)
                        try:
                            conn.execute('BEGIN IMMEDIATE')
                            conn.rollback()
                            available.append(True)
                        finally:
                            conn.close()
                    finally:
                        self.store._lock.release()
                thread = threading.Thread(target=probe)
                thread.start()
                thread.join()
                observed.append((function.__name__, self.store.in_transaction(), bool(available)))
                return function(*args)
            return check

        for state in ('succeeded', 'failed'):
            observed.clear()
            def send(turn, text):
                (self.directory.parent / 'workspace/test/result').write_text(state)
                turn.finish(state)
            with patch.object(scorecard, 'capture', checked(scorecard.capture)), \
                    patch.object(scorecard, '_artifacts', checked(scorecard._artifacts)):
                run = self.dispatch(session, owner, send)
                self.assertEqual(self.score(run)['artifacts'][0]['path'], 'test/result')
            self.assertEqual(observed, [('capture', False, True), ('_artifacts', False, True)])

    def test_supervisor_timeout_and_connection_errors(self):
        from unittest.mock import patch
        from core.cli.command import CliError, exchange
        from core.connectors import _supervisor_tools as tools

        with patch.object(tools, 'session_value', return_value=''), patch.object(tools, 'exchange') as call:
            tools.call_tool('status', {})
            self.assertEqual(call.call_args.args[6], 30)
        for error, message in [(TimeoutError, '本机服务响应超时'), (ConnectionRefusedError, '连不上本机服务')]:
            with patch('http.client.HTTPConnection') as connection:
                connection.return_value.request.side_effect = error
                with self.assertRaises(CliError) as caught:
                    exchange('localhost', 1, 'GET', '/', '', '', 1)
                self.assertEqual((caught.exception.code, caught.exception.message), ('UNAVAILABLE', message))

    def test_cancel_pending_unknown_preserves_artifact_evidence(self):
        owner, bot = self.bot('owner'), self.bot('worker')
        session, _ = self.session(bot)

        def send(turn, text):
            (self.directory.parent / 'workspace/test/result.txt').write_bytes(b'result')
            self.store.transition_turn(turn.id, 'cancel_pending')
            turn.finish('unknown', {'code': 'CONNECTOR_ERROR'})

        run = self.dispatch(session, owner, send)
        self.assertEqual(self.store.get_run(run['id'])['status'], 'unknown')
        evidence = self.backend.run_resolution.evidence(run['id'])['artifacts']
        self.assertEqual(evidence['artifacts'], [
            {'path': 'test/result.txt', 'sha256': hashlib.sha256(b'result').hexdigest()}])

    def test_supervisor_http_timeout_default_override_and_validation(self):
        import os
        from unittest.mock import patch
        from core.cli.command import CliError, http_timeout
        from core.connectors import _supervisor_tools as tools

        with patch.dict(os.environ), patch.object(tools, 'session_value', return_value=''), \
                patch.object(tools, 'exchange') as call:
            os.environ.pop('ANPAI_HTTP_TIMEOUT', None)
            self.assertEqual(http_timeout(None), 10)
            tools.call_tool('status', {})
            self.assertEqual(call.call_args.args[6], 30)
            os.environ['ANPAI_HTTP_TIMEOUT'] = '12.5'
            tools.call_tool('status', {})
            self.assertEqual(call.call_args.args[6], 12.5)
            for invalid in ('nan', 'inf', '-inf', '0', '121'):
                with self.assertRaises(CliError):
                    http_timeout(invalid)
                os.environ['ANPAI_HTTP_TIMEOUT'] = invalid
                with self.assertRaises(CliError):
                    tools.call_tool('status', {})
            self.assertEqual(call.call_count, 2)
