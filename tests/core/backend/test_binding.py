"""Binding authorization, session isolation and delivery receipts."""
import asyncio
import json
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, Connector, ledger, seed
from core.backend.sessions import set_state
from core.limits import Quota

LIMITS = {'bot': {'tokens': 100, 'runs': 20}, 'source': {'wakeups': 20},
          'thread': {'turns': 20, 'hops': 8}, 'global': {'tokens': 100, 'runs': 20, 'wakeups': 20}}


class EventConnector(Connector):
    external_isolation = 'verified'

    def __init__(self):
        self.sent = []
        self.acknowledge = True
        self.hold = False

    def start(self, session, executor):
        return uuid.uuid4().hex

    def send(self, turn, text):
        self.sent.append((turn, text))
        if self.acknowledge:
            turn.confirm_input()
        if not self.hold:
            self.complete(turn)

    def complete(self, turn, state='failed'):
        turn.event('usage', {'input_tokens': 1, 'output_tokens': 1})
        turn.finish(state)


class BindingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = ledger(root)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.driver = EventConnector()
        self.backend = Backend(self.store, root, {'fake': self.driver},
                               m3_config={'plugin_sources': {'plugin': ['source']}, 'limits': LIMITS})
        self.addCleanup(self.backend.close)

    def test_http_binding_row_cannot_be_written(self):
        with self.assertRaises(APIError) as caught:
            self.backend.handle('reject_thread_binding_write', {'id': 'synthetic'},
                                {}, {'worker_bot_id': 'example'}, {})
        self.assertEqual(caught.exception.status, 403)

    def test_assignment_requires_a_host_verified_source(self):
        raw = self.backend.intake.files.save('synthetic data')
        self.store.put_content(raw['sha256'], raw['path'], 'local')
        self.store.record_event('event', 'source', 'sender', raw, 'key', 'external',
                                group_id='group', thread_id='thread')
        with self.assertRaises(APIError) as caught:
            self.assign('event')
        self.assertEqual(caught.exception.status, 403)

    def assign(self, event_id, key='assign'):
        return self.backend.handle('post_event_assign', {'id': event_id}, {},
                                   {'task_id': 'task', 'task_revision': 1, 'worker_bot_id': 'worker'},
                                   {'Idempotency-Key': key})

    def assign_limited(self, event_id, key='assign'):
        status, result = self.assign(event_id, key)
        self.assertEqual((status, result['error']['code']), (429, 'RATE_LIMITED'))
        return status, result

    def emit(self, key, text):
        runtime = self.backend.m3
        asyncio.run(runtime.emit('plugin', {
            'source': 'source', 'sender_id': 'sender', 'dedupe_key': key,
            'group_id': 'group', 'thread_id': 'thread', 'raw_text': text},
            runtime.authorize('plugin')))
        return next(event['id'] for event in self.store.list_events()['items'] if event['dedupe_key'] == key)

    def listed_event(self):
        self.store.register_plugin('plugin', 'a' * 64, declared_permissions=['events.emit'])
        self.store.update_plugin_access('plugin', expected_revision=1, grants=['events.emit'])
        self.store.register_principal('plugin:plugin', 'plugin', 'stdio')
        self.backend.m3.host.connections['plugin'] = SimpleNamespace(manifest={'events': ['source']})
        self.store.create_bot('lead', 'Lead', seed.DEFAULT)
        worker = {**seed.DEFAULT, 'type': 'worker',
                  'executors': [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}]}
        self.store.create_bot('worker', 'Worker', worker)
        self.store.create_session('existing', 'worker', 'fake', 'human', '.', cli_session_id='existing-native')
        set_state(self.store, 'existing', 'idle')
        self.store.create_task('task', {'title': 'Fixture', 'owner_bot': 'lead', 'change': False}, 'local')
        event_id = self.emit('initial', 'Initial event')
        self.store.set_event_processing(event_id, {'stage': 'triaged', 'status': 'pending'},
            triage={'summary': 'Initial summary', 'category': 'note', 'urgency': 'normal'})
        self.store.route_event(event_id, 'list', links=[{'bot_id': 'lead'}],
            processing={'stage': 'routed', 'status': 'recovered'})
        return event_id

    def first_assignment(self):
        event_id = self.listed_event()
        status, binding = self.assign(event_id)
        self.assertEqual(status, 201)
        self.assertEqual(self.assign(event_id), (201, binding))
        self.assertEqual(len(self.driver.sent), 1)
        turn, _ = self.driver.sent[0]
        if not self.driver.hold:
            asyncio.run(self.backend.m3.work.finish(event_id, 'worker', turn.id, drain=False))
        return event_id, binding

    def test_fresh_assignment_is_not_cleared_by_an_earlier_reset_receipt(self):
        self.store.execute_idempotent('@anpai-limits', 'INTERNAL', '/limits/reset', 'earlier-reset',
            {'scope': 'global', 'key': '*'}, lambda: (200, {'scope': 'global', 'key': '*'}),
            expires_at='9999-12-31T23:59:59Z')
        event_id, _ = self.first_assignment()
        self.assertFalse(self.store.limits_reset_after_admission(event_id, {('global', '*')}))

    def test_assignment_preserves_invalid_window_evidence_without_binding(self):
        clock = [datetime(2026, 6, 1, 12, tzinfo=timezone.utc)]
        self.backend.m3.quota = Quota(self.store, LIMITS, clock=lambda: clock[0], elapsed=lambda: 0)
        with patch('core.store.sqlite._now', side_effect=lambda: clock[0].isoformat()):
            clock[0] += timedelta(days=1)
            event_id = self.listed_event()
            before = self.store.get_event(event_id)
            clock[0] -= timedelta(days=1)
            self.assign_limited(event_id)
            self.assertEqual(self.driver.sent, [])
            self.assertEqual(self.store.list_limits(), [])
            markers = self.store._conn.execute(
                "SELECT key FROM idempotency WHERE principal='@anpai-clock' AND path='/clock/invalid'"
            ).fetchall()
            self.assertIn(['thread', event_id], [json.loads(row['key']) for row in markers])
            self.assertEqual(self.store.get_event(event_id), before)
            self.assertIsNone(self.backend.m3.bindings.ledger.initial(event_id))
            self.assertEqual(self.store._conn.execute(
                "SELECT count(*) FROM sessions WHERE bot_id='worker' AND origin='event'"
            ).fetchone()[0], 0)

            clock[0] += timedelta(days=1)
            for key in ('assign', 'retry'):
                self.assign_limited(event_id, key)
        self.assertEqual(self.driver.sent, [])
        self.assertEqual(self.store.get_event(event_id), before)

    def test_assignment_records_a_fresh_admission_receipt(self):
        clock = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
        self.backend.m3.quota = Quota(self.store, LIMITS, clock=lambda: clock, elapsed=lambda: 0)
        with patch('core.store.sqlite._now', return_value=clock.isoformat()):
            event_id = self.listed_event()
            status, binding = self.assign(event_id)
            self.assertEqual(status, 201)
            self.assertEqual(self.assign(event_id), (201, binding))
        self.assertEqual(len(self.driver.sent), 1)
        self.assertEqual(self.store.get_event(event_id)['route'], 'list')
        self.assertFalse(self.store.limits_reset_after_admission(event_id, {('global', '*')}))
        self.assertEqual([r['used'] for r in self.store.list_limits() if r['metric'] == 'wakeups'], [1, 1])

    def test_assignment_preserves_new_breaker_without_binding(self):
        limits = {**LIMITS, 'source': {'wakeups': 0}}
        self.backend.m3.quota = Quota(self.store, limits)
        event_id = self.listed_event()
        before_links = self.store.get_event(event_id)['links']

        self.assign_limited(event_id)
        tripped = [row for row in self.store.list_limits() if row['tripped']]
        self.assertEqual([(row['scope'], row['key'], row['metric']) for row in tripped],
                         [('source', 'source', 'wakeups')])
        self.assertEqual(self.store.get_event(event_id)['links'], before_links)
        self.assertIsNone(self.backend.m3.bindings.ledger.initial(event_id))
        self.assertEqual(self.store._conn.execute(
            "SELECT count(*) FROM sessions WHERE bot_id='worker' AND origin='event'"
        ).fetchone()[0], 0)
        self.assertEqual(self.driver.sent, [])

    def test_assignment_refusal_replays_after_breaker_reset(self):
        limits = {**LIMITS, 'source': {'wakeups': 0}}
        quota = Quota(self.store, limits)
        self.backend.m3.quota = quota
        event_id = self.listed_event()
        refusal = self.assign(event_id, 'limited')
        self.assertEqual((refusal[0], refusal[1]['error']['code']), (429, 'RATE_LIMITED'))

        quota.limits['source', 'wakeups'] = 1
        self.store.configure_limits(quota.limits)
        quota.reset_limits('source', 'source', {'wakeups': 1}, 'local')
        self.assertEqual(self.assign(event_id, 'limited'), refusal)
        with self.assertRaises(APIError) as caught:
            self.backend.handle('post_event_assign', {'id': event_id}, {},
                {'task_id': 'task', 'task_revision': 1, 'worker_bot_id': 'lead'},
                {'Idempotency-Key': 'limited'})
        self.assertEqual((caught.exception.status, caught.exception.code), (409, 'IDEMPOTENCY_CONFLICT'))
        self.assertIsNone(self.backend.m3.bindings.ledger.initial(event_id))
        self.assertEqual(self.driver.sent, [])

    def test_assignment_snapshot_refusal_keeps_evidence_without_linking_worker(self):
        clock = [datetime(2026, 6, 2, 12, tzinfo=timezone.utc)]
        quota = Quota(self.store, LIMITS, clock=lambda: clock[0], elapsed=lambda: 0)
        self.backend.m3.quota = quota
        with patch('core.store.sqlite._now', side_effect=lambda: clock[0].isoformat()):
            event_id = self.listed_event()
            before_links = self.store.get_event(event_id)['links']
            snapshot = quota.queued_snapshot

            def rollback_before_snapshot(*args):
                clock[0] -= timedelta(days=1)
                return snapshot(*args)

            with patch.object(quota, 'queued_snapshot', side_effect=rollback_before_snapshot):
                self.assign_limited(event_id)
            markers = self.store._conn.execute(
                "SELECT key FROM idempotency WHERE principal='@anpai-clock' AND path='/clock/invalid'"
            ).fetchall()
            self.assertIn(['thread', event_id], [json.loads(row['key']) for row in markers])
            self.assertEqual(self.store.get_event(event_id)['links'], before_links)
            self.assertIsNone(self.backend.m3.bindings.ledger.initial(event_id))
            self.assertEqual(self.store.list_limits(), [])
            self.assertIsNone(self.store._conn.execute(
                "SELECT 1 FROM event_operations WHERE event_id=? AND kind='quota'", (event_id,)
            ).fetchone())
            self.assertIsNone(self.store._conn.execute(
                "SELECT 1 FROM idempotency WHERE principal='@anpai-quota' AND path=?",
                ('/quota/route/' + event_id,)
            ).fetchone())
            self.assertEqual(self.store._conn.execute(
                "SELECT count(*) FROM sessions WHERE bot_id='worker' AND origin='event'"
            ).fetchone()[0], 0)
            clock[0] += timedelta(days=1)
            self.assign_limited(event_id, 'retry')
        self.assertEqual(self.driver.sent, [])

    def test_direct_followup_rechecks_the_accepted_window_before_send(self):
        clock = [datetime(2026, 6, 1, 23, 58, tzinfo=timezone.utc)]
        elapsed = [0]
        runtime = self.backend.m3
        runtime.quota = Quota(self.store, LIMITS, clock=lambda: clock[0], elapsed=lambda: elapsed[0])

        with patch('core.store.sqlite._now', side_effect=lambda: clock[0].isoformat()):
            _, binding = self.first_assignment()
            same_window = self.emit('same-window', 'Still in the admission window')
            asyncio.run(runtime.process(same_window))
            self.assertEqual(runtime.bindings.ledger.delivery(same_window)['state'], 'delivered')
            turn, _ = self.driver.sent[-1]
            asyncio.run(runtime.work.finish(same_window, 'worker', turn.id, drain=False))

            next_window = self.emit('next-window', 'Window changes before send')
            launch = runtime.work.launch

            def launch_after_midnight(turn, prompt):
                clock[0] += timedelta(minutes=3)
                elapsed[0] += 180
                launch(turn, prompt)

            with patch.object(runtime.work, 'launch', launch_after_midnight):
                asyncio.run(runtime.process(next_window))
        denied = runtime.bindings.ledger.delivery(next_window)
        self.assertIsNotNone(denied['turn_id'])
        self.assertEqual((denied['binding_id'], denied['final_route'], denied['reason']),
                         (binding['id'], 'denied', 'RATE_LIMITED'))
        self.assertEqual([turn.event_id for turn, _ in self.driver.sent[1:]], [same_window])

    def test_followup_is_confirmed_once_in_a_new_session(self):
        first, binding = self.first_assignment()
        existing = self.store.get_session('existing')
        followup = self.emit('followup', 'Public follow-up data')
        asyncio.run(self.backend.m3.process(followup))
        asyncio.run(self.backend.m3.process(followup))
        self.assertEqual(len(self.driver.sent), 2)
        turn, payload = self.driver.sent[-1]
        row = self.backend.m3.bindings.ledger.delivery(followup)
        self.assertEqual((row['binding_id'], row['state'], row['target_session_id'], row['turn_id']),
                         (binding['id'], 'delivered', turn.session['id'], turn.id))
        self.assertNotEqual(turn.session['id'], binding['initial_session_id'])
        self.assertEqual(self.store.get_session('existing'), existing)
        self.assertEqual(self.store.list_messages('existing')['items'], [])
        message, = self.store.list_messages(turn.session['id'])['items']
        self.assertEqual((message['mid'], message['turn_id']), (row['message_id'], turn.id))
        self.assertIn('Public follow-up data', payload)
        self.assertIn('Initial summary', payload)
        self.assertEqual(self.store.get_event(first)['route'], 'list')
        self.assertIsNone(self.store.get_event(followup)['triage'])

    def test_busy_followups_are_drained_once_in_durable_order(self):
        self.driver.hold = True
        first, binding = self.first_assignment()
        runtime = self.backend.m3
        events = [self.emit(f'queued-{i}', f'Follow-up {i}') for i in range(3)]
        for event_id in (*events, events[1]):
            asyncio.run(runtime.process(event_id))

        before = runtime.bindings.ledger.deliveries(binding['id'], 0, 10)['items']
        self.assertEqual([row['event_id'] for row in before], events)
        self.assertEqual([row['state'] for row in before], ['queued'] * 3)
        self.assertTrue(all('target_session_id' not in row for row in before))
        self.assertEqual(len(self.driver.sent), 1)

        for count, event_id in enumerate([first, *events], 1):
            self.assertEqual(len(self.driver.sent), count)
            turn, _ = self.driver.sent[-1]
            self.assertEqual(turn.event_id, event_id)
            self.driver.complete(turn)
            asyncio.run(runtime.work.finish(event_id, 'worker', turn.id))
            asyncio.run(runtime.intake.turn_finished('worker'))

        self.assertEqual(len(self.driver.sent), 4)
        self.assertEqual(len({turn.session['id'] for turn, _ in self.driver.sent}), 4)
        after = runtime.bindings.ledger.deliveries(binding['id'], 0, 10)['items']
        self.assertEqual([row['enqueue_seq'] for row in after], [row['enqueue_seq'] for row in before])
        self.assertEqual([row['state'] for row in after], ['delivered'] * 3)

    def test_unknown_worker_turn_does_not_drain_followups(self):
        self.driver.hold = True
        first, _ = self.first_assignment()
        runtime = self.backend.m3
        followup = self.emit('queued', 'Follow-up')
        asyncio.run(runtime.process(followup))
        turn, _ = self.driver.sent[0]
        self.driver.complete(turn, 'unknown')
        asyncio.run(runtime.work.finish(first, 'worker', turn.id))
        asyncio.run(runtime.process(followup))
        self.assertEqual(runtime.bindings.ledger.delivery(followup)['state'], 'queued')
        self.assertEqual(len(self.driver.sent), 1)

    def test_followup_filters_text_using_current_policy(self):
        self.driver.hold = True
        first, _ = self.first_assignment()
        runtime = self.backend.m3
        marker = 'synthetic-filter-marker'
        followup = self.emit('filtered', 'Public follow-up ' + marker)
        asyncio.run(runtime.process(followup))
        self.assertEqual(runtime.bindings.ledger.delivery(followup)['state'], 'queued')
        self.assertEqual(len(self.driver.sent), 1)
        self.backend.intake.files.secrets = (marker,)
        first_turn, _ = self.driver.sent[0]
        self.driver.hold = False
        self.driver.complete(first_turn)
        asyncio.run(runtime.work.finish(first, 'worker', first_turn.id))

        turn, payload = self.driver.sent[-1]
        self.assertEqual(turn.event_id, followup)
        self.assertTrue(marker not in payload, 'connector input contains the synthetic secret')
        envelope = json.loads(payload)
        self.assertEqual(envelope['raw_text'], 'Public follow-up [REDACTED]')
        files = self.backend.intake.files
        self.assertEqual(files.read(envelope['raw_ref']), envelope['raw_text'])
        message, = self.store.list_messages(turn.session['id'])['items']
        self.assertTrue(marker not in files.read(message['body_ref']), 'message contains the synthetic secret')

    def test_tripped_global_quota_keeps_followups_limited(self):
        self.first_assignment()
        quota = self.backend.m3.quota
        quota.limits['global', 'wakeups'] = 1
        self.store.configure_limits(quota.limits)
        over = self.emit('trip-limit', 'Trip the global bucket')
        asyncio.run(self.backend.m3.process(over))
        self.assertEqual(self.store.get_event(over)['processing']['status'], 'limited')
        self.assertTrue(quota.status()['tripped'])

        followup = self.emit('latched-limit', 'Global bucket is already tripped')
        asyncio.run(self.backend.m3.process(followup))
        self.assertEqual(self.store.get_event(followup)['processing']['status'], 'limited')
        delivery = self.backend.m3.bindings.ledger.delivery(followup)
        self.assertEqual((delivery['final_route'], delivery['reason']), ('denied', 'RATE_LIMITED'))
        self.assertEqual(len(self.driver.sent), 1)

    def test_prepared_followup_rechecks_quota_at_send(self):
        self.first_assignment()
        runtime = self.backend.m3
        work = runtime.work
        launch = work.launch

        def limit_before_send(turn, prompt):
            quota = runtime.quota
            quota.limits['thread', 'turns'] = 1
            self.store.configure_limits(quota.limits)
            launch(turn, prompt)

        event_id = self.emit('late-limit', 'Prepared before its ceiling changed')
        with patch.object(work, 'launch', limit_before_send):
            asyncio.run(runtime.process(event_id))

        self.assertEqual(len(self.driver.sent), 1)
        row = runtime.bindings.ledger.delivery(event_id)
        self.assertEqual((row['state'], row['final_route'], row['reason']), ('blocked', 'denied', 'RATE_LIMITED'))
        self.assertEqual(self.store.get_event(event_id)['processing']['status'], 'limited')
        asyncio.run(work.finish(event_id, 'worker', row['turn_id'], drain=False))
        report, = self.store.list_event_usage(event_id)
        self.assertEqual({charge['amount'] for charge in report['charges']}, {0})

    def test_launch_without_input_confirmation_stays_blocked(self):
        self.first_assignment()
        self.driver.acknowledge = False
        followup = self.emit('followup', 'Public follow-up data')
        asyncio.run(self.backend.m3.process(followup))
        self.backend.m3.bindings.recover()
        asyncio.run(self.backend.m3.process(followup))
        row = self.backend.m3.bindings.ledger.delivery(followup)
        self.assertEqual((row['state'], row['reason']), ('blocked', 'START_UNCONFIRMED'))
        self.assertIsNone(row['final_route'])
        self.assertEqual(len(self.driver.sent), 2)

    def backlog(self, text='Pending follow-up'):
        event_id = self.emit('backlog', text)
        with patch.object(self.backend.m3.work, 'busy', return_value=True):
            asyncio.run(self.backend.m3.process(event_id))
        row = self.backend.m3.bindings.ledger.delivery(event_id)
        self.assertIsNone(row['turn_id'])
        self.assertIsNone(self.store.get_event(event_id)['route'])
        return event_id, row

    def test_task_cancel_reroutes_the_original_unstarted_delivery(self):
        _, binding = self.first_assignment()
        event_id, original = self.backlog()
        ledger = self.backend.m3.bindings.ledger
        with self.assertRaises(APIError) as caught:
            self.backend.handle('patch_tasks_id', {'id': 'task'}, {}, {'state': 'done'},
                                {'Idempotency-Key': 'done', 'If-Match': '"1"'})
        self.assertEqual(caught.exception.code, 'REVIEW_REQUIRED')
        self.assertEqual(ledger.binding(binding['id'])['state'], 'active')
        self.assertEqual(ledger.delivery(event_id), original)
        self.backend.handle('patch_tasks_id', {'id': 'task'}, {}, {'state': 'dropped'},
                            {'Idempotency-Key': 'drop', 'If-Match': '"1"'})
        unbound = ledger.binding(binding['id'])
        self.assertEqual((unbound['state'], unbound['unbind_reason']), ('unbound', 'TASK_DROPPED'))
        self.assertTrue(unbound['unbound_at'])
        asyncio.run(self.backend.m3.process(event_id))
        asyncio.run(self.backend.m3.process(event_id))
        row = ledger.delivery(event_id)
        self.assertEqual((row['id'], row['enqueue_seq']), (original['id'], original['enqueue_seq']))
        self.assertEqual((row['state'], row['final_route'], row['turn_id']), ('rerouted', 'triage', None))
        self.assertEqual(self.store.get_event(event_id)['route'], 'list')
        self.assertEqual(len(self.driver.sent), 1)

    def normal_wake_listener(self):
        definition = self.store.get_bot('worker')['definition']
        listen = {'version': 1, 'rules': [{'match': {'source': 'source'}, 'route': 'wake'}]}
        self.store.create_bot('other-worker', 'Other worker', {**definition, 'listen': listen})
        seen = []

        async def triage(data):
            seen.append(data['text'])
            return {'summary': 'Rerouted summary', 'category': 'note', 'urgency': 'normal'}

        self.backend.m3.intake.triage = triage
        return seen

    def drop_task(self):
        self.backend.handle('patch_tasks_id', {'id': 'task'}, {}, {'state': 'dropped'},
                            {'Idempotency-Key': 'drop', 'If-Match': '"1"'})

    def test_task_cancel_reroutes_through_current_filters_and_normal_quota(self):
        self.first_assignment()
        runtime = self.backend.m3
        marker = 'synthetic-backlog-filter-marker'
        event_id, original = self.backlog('Pending follow-up ' + marker)
        runtime.intake.files.secrets = (marker,)
        seen = self.normal_wake_listener()
        runtime.quota.limits['thread', 'turns'] = 1
        self.store.configure_limits(runtime.quota.limits)
        self.drop_task()
        asyncio.run(runtime.process(event_id))
        asyncio.run(runtime.process(event_id))

        self.assertEqual(seen, ['Pending follow-up [REDACTED]'])
        event = self.store.get_event(event_id)
        self.assertEqual((event['route'], event['processing']['status']), (None, 'limited'))
        row = runtime.bindings.ledger.delivery(event_id)
        self.assertEqual((row['id'], row['state'], row['turn_id']), (original['id'], 'rerouted', None))
        self.assertEqual(len(self.driver.sent), 1)
        self.assertEqual(self.store.list_action_invocations(event_id=event_id)['items'], [])

    def test_rerouted_backlog_rechecks_source_at_send(self):
        self.first_assignment()
        runtime = self.backend.m3
        event_id, _ = self.backlog()
        self.normal_wake_listener()
        self.drop_task()
        work = runtime.work
        launch = work.launch
        prepared = []

        def revoke_before_send(turn, prompt):
            prepared.append(turn.id)
            self.store.update_plugin_access('plugin', expected_revision=2, grants=[])
            launch(turn, prompt)

        with patch.object(work, 'launch', revoke_before_send):
            asyncio.run(runtime.process(event_id))

        turn_id, = prepared
        self.assertEqual(len(self.driver.sent), 1)
        event = self.store.get_event(event_id)
        self.assertEqual(event['processing'], {'stage': 'routed', 'status': 'limited', 'reason': 'FORBIDDEN'})
        asyncio.run(work.finish(event_id, 'other-worker', turn_id, drain=False))
        report, = self.store.list_event_usage(event_id)
        self.assertEqual({charge['amount'] for charge in report['charges']}, {0})
        self.assertEqual(self.store.list_action_invocations(event_id=event_id)['items'], [])

    def test_revoke_denies_backlog_and_preserves_confirmed_delivery(self):
        _, binding = self.first_assignment()
        runtime = self.backend.m3
        delivered = self.emit('delivered', 'Already delivered')
        asyncio.run(runtime.process(delivered))
        confirmed = runtime.bindings.ledger.delivery(delivered)
        event_id, original = self.backlog()
        params, headers = {'id': binding['id']}, {'Idempotency-Key': 'revoke'}
        with self.assertRaises(APIError) as caught:
            self.backend.handle('post_thread_binding_revoke', params, {}, {},
                                {**headers, 'X-Anpai-Session': 'synthetic-session'})
        self.assertEqual(caught.exception.status, 403)
        status, unbound = self.backend.handle('post_thread_binding_revoke', params, {}, {}, headers)
        self.assertEqual((status, unbound['state'], unbound['unbind_reason']), (200, 'unbound', 'GRANT_REVOKED'))
        self.assertEqual(self.backend.handle('post_thread_binding_revoke', params, {}, {}, headers), (200, unbound))
        row = runtime.bindings.ledger.delivery(event_id)
        self.assertEqual((row['id'], row['enqueue_seq']), (original['id'], original['enqueue_seq']))
        self.assertEqual((row['state'], row['final_route'], row['reason'], row['turn_id']),
                         ('blocked', 'denied', 'GRANT_REVOKED', None))
        asyncio.run(runtime.process(event_id))
        self.assertIsNone(self.store.get_event(event_id)['route'])
        self.assertIsNone(self.store.get_event(event_id)['triage'])
        self.assertEqual(runtime.bindings.ledger.delivery(delivered), confirmed)
        self.assertEqual(len(self.driver.sent), 2)

    def test_unbind_distinguishes_queued_from_unconfirmed_start(self):
        _, binding = self.first_assignment()
        runtime = self.backend.m3
        queued = self.emit('queued', 'Still queued')
        uncertain = self.emit('uncertain', 'Claimed before a possible start')
        ledger = runtime.bindings.ledger
        ledger.reserve(binding['id'], uncertain)
        self.assertEqual(ledger.claim_next('worker')['event_id'], uncertain)
        ledger.reserve(binding['id'], queued)
        original = ledger.delivery(queued)
        self.backend.handle('patch_tasks_id', {'id': 'task'}, {}, {'state': 'dropped'},
                            {'Idempotency-Key': 'drop', 'If-Match': '"1"'})
        runtime.bindings.recover()
        asyncio.run(runtime.process(queued))
        asyncio.run(runtime.process(uncertain))
        after = ledger.delivery(queued)
        self.assertEqual((after['id'], after['final_route']), (original['id'], 'triage'))
        self.assertEqual(self.store.get_event(queued)['route'], 'list')
        row = ledger.delivery(uncertain)
        self.assertEqual((row['state'], row['reason'], row['final_route']),
                         ('blocked', 'START_UNCONFIRMED', None))
        self.assertIsNone(self.store.get_event(uncertain)['route'])
        self.assertEqual(len(self.driver.sent), 1)

    def test_source_revoked_between_receive_and_routing_does_not_fall_back(self):
        self.first_assignment()
        followup = self.emit('revoked', 'Public follow-up data')
        self.store.update_plugin_access('plugin', expected_revision=2, grants=[])
        asyncio.run(self.backend.m3.process(followup))
        row = self.backend.m3.bindings.ledger.delivery(followup)
        self.assertEqual((row['state'], row['final_route']), ('blocked', 'denied'))
        binding = self.backend.m3.bindings.ledger.binding(row['binding_id'])
        self.assertEqual((binding['state'], binding['unbind_reason']), ('unbound', 'SOURCE_REVOKED'))
        self.assertTrue(binding['unbound_at'])
        self.assertEqual(len(self.driver.sent), 1)
        self.assertIsNone(self.store.get_event(followup)['triage'])


if __name__ == '__main__':
    unittest.main()
