"""Binding authorization, session isolation and delivery receipts."""
import asyncio
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

from core.api import APIError
from core.backend import Backend, Connector, ledger, seed
from core.backend.sessions import set_state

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

    def emit(self, key, text):
        runtime = self.backend.m3
        asyncio.run(runtime.emit('plugin', {
            'source': 'source', 'sender_id': 'sender', 'dedupe_key': key,
            'group_id': 'group', 'thread_id': 'thread', 'raw_text': text},
            runtime.authorize('plugin')))
        return next(event['id'] for event in self.store.list_events()['items'] if event['dedupe_key'] == key)

    def first_assignment(self):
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
        status, binding = self.assign(event_id)
        self.assertEqual(status, 201)
        self.assertEqual(self.assign(event_id), (201, binding))
        self.assertEqual(len(self.driver.sent), 1)
        turn, _ = self.driver.sent[0]
        if not self.driver.hold:
            asyncio.run(self.backend.m3.work.finish(event_id, 'worker', turn.id, drain=False))
        return event_id, binding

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

    def test_source_revoked_between_receive_and_routing_does_not_fall_back(self):
        self.first_assignment()
        followup = self.emit('revoked', 'Public follow-up data')
        self.store.update_plugin_access('plugin', expected_revision=2, grants=[])
        asyncio.run(self.backend.m3.process(followup))
        row = self.backend.m3.bindings.ledger.delivery(followup)
        self.assertEqual((row['state'], row['final_route']), ('blocked', 'denied'))
        self.assertEqual(len(self.driver.sent), 1)
        self.assertIsNone(self.store.get_event(followup)['triage'])


if __name__ == '__main__':
    unittest.main()
