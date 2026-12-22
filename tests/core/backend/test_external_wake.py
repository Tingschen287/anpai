import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, ledger, seed
from core.backend.events import rows
from core.backend.sessions import InterruptContext, Turn, dispatch, live, now, set_state
from core.connectors.acp import ACPConnector
from core.connectors.claude import ClaudeConnector
from core.connectors.codex import CodexConnector
from core.connectors.grok import GrokConnector
from core.connectors.service import ClaudeCode
from core.connectors.wiring import production_connectors
from core.limits import Quota
from core.store import Store, StoreError
from core.testing import activate
from core.testing.safe_temp import synthetic_account

LIMITS = {'bot': {'tokens': 100, 'runs': 20}, 'source': {'wakeups': 20},
          'thread': {'turns': 20, 'hops': 8}, 'global': {'tokens': 100, 'runs': 20, 'wakeups': 20}}


class ExternalWakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        synthetic_claude_cases = {
            'test_managed_hooks_are_visible_in_list_without_start',
            'test_queued_event_rechecks_managed_policy_before_connector_start',
            'test_managed_policy_change_at_spawn_is_reported_on_event',
            'test_replaced_directory_after_service_check_is_refused_at_spawn',
            'test_delayed_spawn_refusal_updates_already_delivered_event',
        }
        if self._testMethodName in synthetic_claude_cases:
            self.enterContext(synthetic_account(self.root))
        config = self.root / 'test.json'
        config.write_text('{}')
        self.test = activate(config, {'ANPAI_TEST_MODE': '1'}, self.root)
        self.store = ledger(self.root)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.connectors = self.test.connectors(self.store, self.root, self.root)

        async def triage(data):
            return {'category': 'notice', 'urgency': 'normal', 'summary': 'filtered summary'}

        self.backend = Backend(self.store, self.root, self.connectors,
                               m3_config={'triage': triage, 'limits': LIMITS})
        self.addCleanup(self.backend.close)
        self.test.attach(self.backend)
        definition = {**seed.DEFAULT, 'type': 'worker'}
        definition['executors'] = [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}]
        definition['listen'] = {'version': 1, 'rules': [{'match': {'source': 'synthetic'}, 'route': 'wake'}]}
        self.store.create_bot('bot', 'Bot', definition)
        self.backend.start()

    def event(self, key):
        event = self.backend.intake.receive(source='synthetic', sender_id='sender', dedupe_key=key,
            raw_text='original private text ' + key, principal='local', trust='external')
        self.backend.m3.schedule(event['id'])
        return event['id']

    def wait_for(self, function):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            value = function()
            if value:
                return value
            time.sleep(.01)
        self.fail('timed out waiting for external work')

    def test_fake_wake_summary_policy_draft_and_actual_usage(self):
        event_id = self.event('one')
        action = self.wait_for(lambda: self.store.list_action_invocations(event_id=event_id)['items'])
        fake = self.connectors['fake']
        self.assertEqual(len(fake.external_starts), 1)
        policy = fake.external_starts[0]['external_policy']
        self.assertEqual((policy['tools'], policy['read_only'], policy['shared_memory'], policy['environment']),
                         ([], True, False, {}))
        self.assertEqual(fake.external_environments, [{}])
        envelope = fake.external_inputs[0]
        self.assertEqual((envelope['external'], envelope['trust'], envelope['summary']),
                         (True, 'external', 'filtered summary'))
        self.assertNotIn('original private text', json.dumps(envelope))
        self.assertEqual(envelope['raw_ref'], self.store.get_event(event_id)['raw_ref'])
        stored = self.store.get_action_invocation(action[0]['id'])
        self.assertEqual((stored['shadow'], stored['executed']), (True, False))
        usage = self.store.list_event_usage(event_id)[0]
        self.assertEqual({c['amount'] for c in usage['charges'] if c['metric'] == 'tokens'}, {5})
        self.assertEqual({c['amount'] for c in usage['charges'] if c['metric'] == 'wakeups'}, {0})
        stream = self.store.stream_events(limit=100)['items']
        self.assertTrue(any(e['type'] == 'event.received' and any(l.get('action_id') == stored['id']
            for l in e['data'].get('links', [])) for e in stream))
        self.assertTrue({'intake_raw_before', 'intake_raw_saved', 'intake_event_before', 'intake_event_saved',
                         'intake_triage_saved', 'intake_route_saved', 'intake_delivery_before',
                         'intake_delivery_saved', 'quota_before_commit', 'quota_committed', 'draft_committed'}
                        <= self.test.probe.hits.keys())

    def test_session_tier_is_recorded_and_not_recomputed_from_current_connector(self):
        event_id = self.event('tier-record')
        self.wait_for(lambda: self.store.list_action_invocations(event_id=event_id)['items'])
        sid = next(link['session_id'] for link in self.store.get_event(event_id)['links'] if link.get('session_id'))
        from core.backend.sessions import sessions_index
        get = lambda: next(x for x in sessions_index(self.backend, {}, {}, {}, {})[1]['items'] if x['id'] == sid)
        self.assertEqual(get()['external_isolation'], 'verified')
        self.backend.connectors['fake'] = ClaudeCode(self.store, self.root)
        self.assertEqual(get()['external_isolation'], 'verified')
        self.assertEqual(next(s for s in self.backend.events.snapshot()['objects']['sessions']
                              if s['id'] == sid)['external_isolation'], 'verified')
        states = [e['data'] for e in self.backend.events.page(limit=100)['items']
                  if e['type'] == 'session.state' and e['data']['id'] == sid]
        self.assertTrue(states)
        self.assertTrue(all(s['external_isolation'] == 'verified' for s in states))

    def test_production_policy_refuses_a_data_dir_under_home_ai(self):
        from core.connectors.policy import account_home
        self.backend.connectors['fake'] = ClaudeCode(self.store, self.root)
        self.backend.data_dir = account_home() / 'ai' / 'not-created'
        self.assertEqual(self.backend.m3.work.isolation(self.store.get_bot('bot')), 'none')

    def test_busy_queue_drains_once_after_human_turn(self):
        self.store.create_session('human', 'bot', 'fake', 'human', '.')
        self.store.register_input_resource('resource', 'fake')
        self.store.link_session_resource('human', 'resource')
        lease = self.store.acquire_lease('resource', 'local', 'window', now(3600))
        set_state(self.store, 'human', 'idle')
        self.store.create_turn('human-turn', 'human')
        session = set_state(self.store, 'human', 'busy')
        turn = Turn(self.backend, session, 'human-turn', (lease['lease_id'], lease['generation']), principal='local')
        first, second = self.event('first'), self.event('second')
        self.wait_for(lambda: all(self.store.get_event(e)['processing'].get('reason') == 'QUEUED'
                                  for e in (first, second)))
        self.assertEqual(self.connectors['fake'].external_starts, [])
        turn.finish('succeeded')
        self.wait_for(lambda: all(self.store.list_action_invocations(event_id=e)['items'] for e in (first, second)))
        self.assertEqual(len(self.connectors['fake'].external_starts), 2)
        self.assertEqual([len(self.store.list_event_usage(e)) for e in (first, second)], [1, 1])

    def _queue_two_bots_for_last_global_run(self):
        self.backend.m3.quota = Quota(self.store, LIMITS | {
            'global': {'tokens': 100, 'runs': 1, 'wakeups': 20}})
        other = self.store.get_bot('bot')['definition']
        other['listen'] = {'version': 1, 'rules': [{'match': {'source': 'other'}, 'route': 'wake'}]}
        self.store.create_bot('other', 'Other', other)
        fake = self.connectors['fake']
        fake.external_release.clear()
        first = self.event('last-run')
        self.wait_for(lambda: fake.external_pending)
        event = self.backend.intake.receive(source='other', sender_id='sender', dedupe_key='next-run',
            raw_text='another bot', principal='local', trust='external')
        asyncio.run_coroutine_threadsafe(self.backend.m3.process(event['id']), self.backend.m3.loop).result(5)
        self.assertEqual(len(fake.external_pending), 1)
        self.assertEqual(self.store.get_event(event['id'])['processing']['status'], 'pending')
        return fake, first, event['id']

    def test_last_global_run_is_reserved_until_consumed(self):
        fake, first, second = self._queue_two_bots_for_last_global_run()
        fake.complete_external(fake.external_pending[0])
        self.wait_for(lambda: self.store.get_event(second)['processing']['status'] == 'limited')
        self.assertEqual(len(fake.external_starts), 1)
        self.assertEqual([c['amount'] for c in self.store.list_event_usage(first)[0]['charges']
                          if c['scope'] == 'global' and c['metric'] == 'runs'], [1])

    def test_proven_not_started_releases_global_run_reservation(self):
        fake, first, second = self._queue_two_bots_for_last_global_run()
        fake.external_release.set()
        fake.external_pending[0].finish('failed', {'code': 'NOT_STARTED'})
        self.wait_for(lambda: self.store.list_action_invocations(event_id=second)['items'])
        self.assertEqual([c['amount'] for c in self.store.list_event_usage(first)[0]['charges']
                          if c['scope'] == 'global' and c['metric'] == 'runs'], [0])
        self.assertEqual(len(fake.external_starts), 2)

    def test_prepare_failure_does_not_block_later_queued_event(self):
        self.backend.intake.busy = lambda _: True
        first, second = self.event('start-preparation-fails'), self.event('start-preparation-recovers')
        self.wait_for(lambda: all(self.store.get_event(e)['processing'].get('reason') == 'QUEUED'
                                  for e in (first, second)))
        fake = self.connectors['fake']
        start = fake.start
        attempts = []

        def fail_once(*args):
            attempts.append(args[0]['id'])
            if len(attempts) == 1:
                raise OSError('synthetic preparation failure')
            return start(*args)

        self.backend.intake.busy = self.backend.m3.work.busy
        with patch.object(fake, 'start', side_effect=fail_once):
            future = asyncio.run_coroutine_threadsafe(self.backend.intake.turn_finished('bot'), self.backend.m3.loop)
            try:
                future.result(5)
            except StoreError as exc:
                self.assertEqual(exc.code, 'CONFLICT')
            self.assertEqual(len(attempts), 2)
            self.wait_for(lambda: self.store.list_action_invocations(event_id=second)['items'])
        failed = self.store.get_event(first)
        self.assertEqual(failed['processing']['status'], 'failed')
        self.assertTrue(all('message_id' not in link for link in failed['links']))

    def test_redacted_structured_output_can_recover_draft(self):
        fake = self.connectors['fake']
        fake.external_result = {'draft': 'draft password=synthetic-secret-value', 'action': {
            'target': {'kind': 'core'}, 'action': 'notify',
            'arguments': {'text': 'argument password=synthetic-secret-value'}}}
        with patch.object(self.backend.m3.work, 'completed'):
            event = self.event('redacted-draft')
            turn = self.wait_for(lambda: rows(self.store, "SELECT id FROM session_turns WHERE state='succeeded'"))[0]
        chunks = rows(self.store, "SELECT payload FROM turn_events WHERE turn_id=? AND kind='text'", turn['id'])
        result = json.loads(''.join(json.loads(row['payload'])['chunk'] for row in chunks))
        self.assertEqual(result['draft'], 'draft password=[REDACTED]')
        self.assertEqual(result['action']['arguments']['text'], 'argument password=[REDACTED]')
        self.backend.m3.work.recover()
        draft = self.store.list_action_invocations(event_id=event)['items'][0]
        self.assertEqual((self.root / draft['output_ref']['path']).read_text(), result['draft'])

    def test_draft_ledger_failure_rolls_back_decision_and_publication(self):
        self.backend.action_gate.set_outcome(('core', None, 'notify'), 'decision')
        visible = []
        with Store(self.root / 'ledger.sqlite3', epoch=self.store.epoch) as observer:
            def reject_draft(*args, **kwargs):
                visible.extend(observer.list_decisions())
                visible.extend(rows(observer, "SELECT seq FROM stream_events WHERE type='decision.created'"))
                raise StoreError('CONFLICT')

            with patch.object(self.store, 'save_event_draft', side_effect=reject_draft):
                event = self.event('failed-draft-transaction')
                self.wait_for(lambda: self.store.get_event(event)['processing']['status'] == 'failed')
        self.assertEqual(visible, [])
        self.assertEqual(self.store.list_decisions(), [])
        self.assertFalse(any(entry['type'] == 'decision.created' for entry in self.store.stream_events()['items']))
        self.backend.m3.work.recover()
        actions = self.store.list_action_invocations(event_id=event)['items']
        self.assertEqual(len(actions), 1)
        self.assertEqual([d['id'] for d in self.store.list_decisions()], [actions[0]['decision_id']])
        self.assertTrue(any(link.get('decision_id') == actions[0]['decision_id']
                            and link.get('action_id') == actions[0]['id']
                            for link in self.store.get_event(event)['links']))

    def test_core_notify_draft_decision_says_it_sends_a_notice(self):
        """评审：核心通知草稿需要批准时，标题要交代具体动作。"""
        self.backend.action_gate.set_outcome(('core', None, 'notify'), 'decision')
        event = self.event('notify-draft-body')
        actions = self.wait_for(lambda: self.store.list_action_invocations(event_id=event)['items'])
        decision = self.store.get_decision(actions[0]['decision_id'])
        self.assertEqual(decision['context'].splitlines()[0], '外部消息有一份处理草稿：发一条通知')
        self.assertNotIn('外部消息有一份处理草稿\n', decision['context'])

    def test_all_m3_decision_creators_register_expiry_and_reject_late_answers(self):
        from core.backend.decisions import expire_due

        class Proof:
            principal = 'local'

            def consume(self, _proof, _principal, _decision, _answer, apply):
                raise AssertionError('expiry must reject before consuming proof')

        self.backend.proofs = Proof()
        self.backend.action_gate.set_outcome(('core', None, 'notify'), 'decision')
        definition = self.store.get_bot('bot')['definition']
        definition['listen']['rules'].insert(0, {'match': {'text_contains': 'escalate-me'}, 'route': 'escalate'})
        self.store.update_bot('bot', definition, 1)
        clock = datetime.now(timezone.utc)
        self.backend.m3.quota = Quota(self.store, LIMITS, clock=lambda: clock)
        action_request = {'target': {'kind': 'core'}, 'action': 'notify', 'arguments': {'text': 'synthetic'}}
        with patch('core.store.sqlite._now', return_value=clock.isoformat()):
            _, action = self.backend.handle('post_actions', {}, {}, action_request, {'Idempotency-Key': 'expiry-action'})
            escalated = self.event('escalate-me')
            wake = self.event('expiry-draft')
            escalation = self.wait_for(lambda: (e if (e := self.store.get_event(escalated))['route'] else None))
            draft = self.wait_for(lambda: self.store.list_action_invocations(event_id=wake)['items'])[0]
        self.assertEqual(escalation['route'], 'escalate')
        decision_ids = {action['decision_id'], draft['decision_id'],
                        next(link['decision_id'] for link in escalation['links'] if 'decision_id' in link)}
        self.assertEqual(expire_due(self.backend, 60, now=clock + timedelta(seconds=59)), [])
        self.assertEqual({d['id'] for d in expire_due(self.backend, 60, now=clock + timedelta(seconds=60))}, decision_ids)
        for decision_id in decision_ids:
            decision = self.store.get_decision(decision_id)
            self.assertEqual(decision['state'], 'expired')
            with self.assertRaises(APIError) as error:
                self.backend.handle('post_decisions_id_answer', {'id': decision_id}, {},
                    {'answer': decision['recommend'], 'proof': 'signed-fixture'},
                    {'Idempotency-Key': 'expired-' + decision_id})
            self.assertEqual(error.exception.code, 'CONFLICT')

    def _reset_source_after_queued_wake(self, *, rollback_before_reset):
        at = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        clock = [at - timedelta(minutes=2)]
        limits = LIMITS | {'source': {'wakeups': 1}}
        self.backend.m3.quota = Quota(self.store, limits, clock=lambda: clock[0])
        self.backend.intake.busy = lambda _: True

        def receive(key, *, schedule=True):
            with patch('core.store.sqlite._now', return_value=clock[0].isoformat()):
                event = self.backend.intake.receive(source='synthetic', sender_id='sender',
                    dedupe_key=key, raw_text=key, principal='local', thread_id='shared-thread')
            if schedule:
                self.backend.m3.schedule(event['id'])
            return event['id']

        receive('thread-seed', schedule=False)
        clock[0] = at
        pending = receive('pending')
        self.wait_for(lambda: self.store.get_event(pending)['processing'].get('reason') == 'QUEUED')
        trip = receive('trip')
        self.wait_for(lambda: self.store.get_event(trip)['processing']['status'] == 'limited')
        clock[0] += timedelta(minutes=-1 if rollback_before_reset else 1)
        with patch('core.store.sqlite._now', return_value=clock[0].isoformat()):
            self.store.reset_limits('source', 'synthetic', {'wakeups': 1}, 'local')
        self.backend.intake.busy = lambda _: False
        return pending, receive, clock

    def test_reset_after_rollback_allows_only_the_fresh_wake(self):
        pending, receive, _ = self._reset_source_after_queued_wake(rollback_before_reset=True)
        self.backend.m3.turn_finished('bot')
        self.wait_for(lambda: self.store.get_event(pending)['processing']['status'] in ('limited', 'recovered'))
        if self.store.get_event(pending)['processing']['status'] == 'recovered':
            self.wait_for(lambda: self.store.list_action_invocations(event_id=pending)['items'])
        fresh = receive('fresh')
        self.wait_for(lambda: self.store.list_action_invocations(event_id=fresh)['items'])
        self.assertEqual(len(self.connectors['fake'].external_starts), 1)
        self.assertEqual(self.store.get_event(pending)['processing']['status'], 'limited')

    def test_admission_after_reset_survives_rollback(self):
        pending, receive, clock = self._reset_source_after_queued_wake(rollback_before_reset=False)
        self.backend.m3.turn_finished('bot')
        self.wait_for(lambda: self.store.get_event(pending)['processing']['status'] == 'limited')
        clock[0] -= timedelta(minutes=2)
        fresh = receive('fresh')
        self.wait_for(lambda: self.store.get_event(fresh)['processing']['status'] in ('limited', 'recovered'))
        self.assertEqual(self.store.get_event(fresh)['processing']['status'], 'recovered')
        self.assertEqual(len(self.connectors['fake'].external_starts), 1)

    def test_clock_rollback_keeps_single_real_start_for_spent_thread(self):
        at = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        clock = [at]
        limits = LIMITS | {'thread': {'turns': 1, 'hops': 8}}
        self.backend.m3.quota = Quota(self.store, limits, clock=lambda: clock[0], elapsed=lambda: 0)

        def receive(key):
            with patch('core.store.sqlite._now', return_value=clock[0].isoformat()):
                event = self.backend.intake.receive(source='synthetic', sender_id='sender',
                    dedupe_key=key, raw_text=key, principal='local', thread_id='shared-thread')
            self.backend.m3.schedule(event['id'])
            return event['id']

        first = receive('first')
        self.wait_for(lambda: self.store.list_action_invocations(event_id=first)['items'])
        thread_before = [r for r in self.store.list_limits() if r['scope'] == 'thread']
        self.assertEqual([(r['metric'], r['used'], r['tripped']) for r in thread_before],
                         [('hops', 1, False), ('turns', 1, True)])
        clock[0] += timedelta(days=4000)
        far = receive('far')
        self.wait_for(lambda: self.store.get_event(far)['processing']['status'] == 'limited')
        self.assertEqual([r for r in self.store.list_limits() if r['scope'] == 'thread'], thread_before)
        clock[0] = at
        back = receive('back')
        self.wait_for(lambda: self.store.get_event(back)['processing']['status'] == 'limited')
        tripped = [r for r in self.store.list_limits() if r['scope'] == 'thread' and r['tripped']]
        self.assertEqual([(r['metric'], r['used']) for r in tripped], [('turns', 1)])
        self.assertEqual(len(self.connectors['fake'].external_starts), 1)

    def test_queued_clock_refusal_keeps_marks_and_never_starts(self):
        clock = [datetime(2026, 3, 8, 12, tzinfo=timezone.utc)]
        self.backend.m3.quota = Quota(self.store, LIMITS, clock=lambda: clock[0], elapsed=lambda: 0)
        self.backend.intake.busy = lambda _: True
        with patch('core.store.sqlite._now', return_value=clock[0].isoformat()):
            queued = self.event('queued')
            self.wait_for(lambda: self.store.get_event(queued)['processing'].get('reason') == 'QUEUED')
        clock[0] -= timedelta(days=2)
        self.backend.intake.busy = lambda _: False
        self.backend.m3.turn_finished('bot')
        self.wait_for(lambda: self.store.get_event(queued)['processing']['status'] == 'limited')
        self.assertEqual(self.connectors['fake'].external_starts, [])
        marked = rows(self.store, "SELECT key FROM idempotency WHERE principal='@anpai-clock' AND key LIKE ?", '%' + queued + '%')
        self.assertTrue(any('"source"' in r['key'] and '"window"' in r['key'] for r in marked))

    def test_started_turn_settles_on_admission_snapshot_after_midnight(self):
        clock = [datetime(2026, 3, 8, 23, 59, tzinfo=timezone.utc)]
        elapsed = [0]
        self.backend.m3.quota = Quota(self.store, LIMITS, clock=lambda: clock[0], elapsed=lambda: elapsed[0])
        fake = self.connectors['fake']
        send, held = fake.send, []
        fake.send = lambda turn, message: held.append((turn, message))
        with patch('core.store.sqlite._now', return_value=clock[0].isoformat()):
            event = self.event('before-midnight')
            self.wait_for(lambda: held)
        elapsed[0] += 120
        clock[0] += timedelta(minutes=2)
        fake.send = send
        send(*held[0])
        self.wait_for(lambda: self.store.list_action_invocations(event_id=event)['items'])
        report = self.store.list_event_usage(event)[0]
        self.assertEqual({r['window_start'] for r in report['charges'] if r['period'] == 'day'},
                         {'2026-03-08T00:00:00Z'})
        self.assertEqual({r['amount'] for r in report['charges'] if r['metric'] == 'tokens'}, {5})
        with patch('core.store.sqlite._now', return_value=clock[0].isoformat()):
            after = self.event('after-midnight')
            self.wait_for(lambda: self.store.list_action_invocations(event_id=after)['items'])
        self.assertEqual(len(fake.external_starts), 2)
        self.assertEqual([(r['window_start'], r['used']) for r in self.store.list_limits() if r['scope'] == 'source'],
                         [('2026-03-08T00:00:00Z', 1), ('2026-03-09T00:00:00Z', 1)])

    def test_missing_triage_is_visible_list_not_failure(self):
        self.backend.intake.triage = None
        event_id = self.event('no-triage')
        event = self.wait_for(lambda: (e if (e := self.store.get_event(event_id))['route'] else None))
        self.assertEqual((event['route'], event['processing']['status'], event['processing']['reason']),
                         ('list', 'limited', '未配置分诊，已放入列表'))
        self.assertEqual(self.connectors['fake'].external_starts, [])

    def test_unverified_connector_has_visible_restriction(self):
        self.backend.connectors['fake'] = self.backend.connectors.get('missing')
        event_id = self.event('unverified')
        event = self.wait_for(lambda: (e if (e := self.store.get_event(event_id))['route'] else None))
        self.assertEqual((event['route'], event['processing']['status'], event['processing']['reason']),
                         ('list', 'limited', '外部会话隔离未就绪，已放入列表'))
        self.assertEqual(rows(self.store, "SELECT id FROM sessions WHERE origin='event'"), [])

    def test_managed_hooks_are_visible_in_list_without_start(self):
        from core.connectors import policy
        self.backend.connectors['fake'] = ClaudeCode(self.store, self.root)
        settings = policy.ManagedSettings(({'hooks': {'SessionStart': [{'hooks': [
            {'type': 'command', 'command': 'no-op'}]}]}},))
        with patch.object(policy, 'read_managed_settings', return_value=settings), \
                patch('core.connectors.claude.subprocess.Popen') as spawn:
            event_id = self.event('managed-hooks')
            event = self.wait_for(lambda: (e if (e := self.store.get_event(event_id))['route'] else None))
            self.assertEqual((event['route'], event['processing']['status']), ('list', 'limited'))
            self.assertIn('托管策略含钩子', event['processing']['reason'])
            spawn.assert_not_called()
            self.assertEqual(rows(self.store, "SELECT id FROM sessions WHERE origin='event'"), [])

    def test_queued_event_rechecks_managed_policy_before_connector_start(self):
        from core.connectors import policy
        self.backend.connectors['fake'] = ClaudeCode(self.store, self.root)
        self.backend.intake.busy = lambda _: True
        state = [policy.ManagedSettings()]
        with patch.object(policy, 'read_managed_settings', side_effect=lambda: state[0]), \
                patch('core.connectors.claude.subprocess.Popen') as spawn:
            event_id = self.event('changed-after-route')
            self.wait_for(lambda: self.store.get_event(event_id)['processing'].get('reason') == 'QUEUED')
            state[0] = policy.ManagedSettings(({'permissions': {'additionalDirectories': ['/other']}},))
            self.backend.intake.busy = lambda _: False
            self.backend.m3.turn_finished('bot')
            event = self.wait_for(lambda: (e if (e := self.store.get_event(event_id))['processing']
                                          ['status'] == 'limited' else None))
            self.assertIn('额外目录', event['processing']['reason'])
            spawn.assert_not_called()
            self.assertEqual(rows(self.store, "SELECT id FROM sessions WHERE origin='event'"), [])

    def test_managed_policy_change_at_spawn_is_reported_on_event(self):
        from core.connectors import policy
        self.backend.connectors['fake'] = ClaudeCode(self.store, self.root)
        unsafe = policy.ManagedSettings(({'hooks': {'SessionStart': [{'hooks': [
            {'type': 'command', 'command': 'no-op'}]}]}},))
        with patch.object(policy, 'read_managed_settings',
                          side_effect=[policy.ManagedSettings(), policy.ManagedSettings(), unsafe]), \
                patch('core.connectors.claude.subprocess.Popen') as spawn:
            event_id = self.event('changed-before-spawn')
            event = self.wait_for(lambda: (e if (e := self.store.get_event(event_id))['processing']
                                          ['status'] == 'limited' else None))
            self.assertIn('托管策略含钩子', event['processing']['reason'])
            spawn.assert_not_called()

    def test_replaced_directory_after_service_check_is_refused_at_spawn(self):
        from core.connectors import policy
        self.backend.connectors['fake'] = ClaudeCode(self.store, self.root)
        outside = self.root.resolve() / 'outside'
        outside.mkdir()
        original_send = ClaudeConnector.send
        swapped = []

        def replace_after_check(connector, session, *args, **kwargs):
            directory = Path(session.workdir)
            self.assertEqual(policy.external_directory_identity(directory), session.external_dir_identity)
            directory.rename(directory.with_name(directory.name + '-original'))
            directory.symlink_to(outside, target_is_directory=True)
            swapped.append(directory)
            return original_send(connector, session, *args, **kwargs)

        with patch.object(policy, 'read_managed_settings', return_value=policy.ManagedSettings()), \
                patch.object(ClaudeConnector, 'send', autospec=True, side_effect=replace_after_check), \
                patch('core.connectors.claude.subprocess.Popen') as spawn:
            event_id = self.event('directory-replaced-after-check')
            event = self.wait_for(lambda: (e if (e := self.store.get_event(event_id))['processing']
                                          ['status'] == 'limited' else None))
            self.assertEqual(len(swapped), 1)
            self.assertTrue(swapped[0].is_symlink())
            self.assertIn('隔离目录已改变', event['processing']['reason'])
            spawn.assert_not_called()

    def test_delayed_spawn_refusal_updates_already_delivered_event(self):
        from core.connectors import policy
        self.backend.connectors['fake'] = ClaudeCode(self.store, self.root)
        state, delayed = [policy.ManagedSettings()], []
        with patch.object(policy, 'read_managed_settings', side_effect=lambda: state[0]), \
                patch('core.backend._external.dispatch', side_effect=lambda *args: delayed.append(args)), \
                patch('core.connectors.claude.subprocess.Popen') as spawn:
            event_id = self.event('delayed-spawn')
            self.wait_for(lambda: self.store.get_event(event_id)['processing'].get('reason') == 'DELIVERED')
            self.assertEqual(len(delayed), 1)
            state[0] = policy.ManagedSettings(({'hooks': {'SessionStart': []}},))
            dispatch(*delayed[0])
            event = self.wait_for(lambda: (e if (e := self.store.get_event(event_id))['processing']
                                          ['status'] == 'limited' else None))
            self.assertIn('托管策略含钩子', event['processing']['reason'])
            spawn.assert_not_called()

    def test_event_session_cannot_be_reused_as_a_human_turn_or_resume(self):
        event_id = self.event('no-downgrade')
        self.wait_for(lambda: self.store.list_action_invocations(event_id=event_id)['items'])
        session_id = next(link['session_id'] for link in self.store.get_event(event_id)['links']
                          if link.get('session_id'))
        held = rows(self.store, 'SELECT l.* FROM input_leases l JOIN session_input_resources r '
                    'ON r.resource_id=l.resource_id WHERE r.session_id=?', session_id)[0]
        headers = {'Idempotency-Key': 'inject', 'X-Anpai-Lease': held['lease_id'],
                   'X-Anpai-Fence': str(held['generation'])}
        message = {'mid': 'injected', 'thread': 'injected', 'to': 'bot', 'kind': 'question',
                   'body_ref': self.store.get_event(event_id)['raw_ref']}
        with self.assertRaises(APIError) as error:
            self.backend.handle('post_sessions_id_messages', {'id': session_id}, {}, message, headers)
        self.assertEqual(error.exception.code, 'FORBIDDEN')
        self.backend.proofs = object()
        with self.assertRaises(APIError) as error:
            self.backend.handle('post_session_resume', {'id': session_id}, {},
                {'lease_id': held['lease_id'], 'generation': held['generation'],
                 'confirm': True, 'proof': 'p' * 32}, {'Idempotency-Key': 'resume'})
        self.assertEqual(error.exception.code, 'CONFLICT')
        self.assertIsNone(self.backend.identities.token(session_id))
        token = self.backend.identities.issue(session_id, 'bot', 'external')
        self.store.create_decision('proof-decision', 'owner only', ['yes', 'no'], 'no')
        with self.assertRaises(APIError) as error:
            self.backend.handle('post_decisions_id_answer', {'id': 'proof-decision'}, {},
                {'answer': 'yes', 'proof': 'p' * 32},
                {'Idempotency-Key': 'forged-answer', 'X-Anpai-Session': token})
        self.assertEqual(error.exception.code, 'HUMAN_PROOF_REQUIRED')
        self.assertEqual(self.store.get_decision('proof-decision')['state'], 'open')
        self.store.create_turn('bad-turn', session_id)
        session = set_state(self.store, session_id, 'busy')
        turn = Turn(self.backend, session, 'bad-turn', (held['lease_id'], held['generation']), principal='local')
        self.assertEqual(turn.environment(), {})
        dispatch(self.backend, turn, 'send', 'must not be sent')
        self.assertEqual(self.store.get_turn('bad-turn')['state'], 'failed')
        self.assertEqual(len(self.connectors['fake'].external_inputs), 1)

    def test_zero_default_and_actual_overage_trip(self):
        self.backend.m3.quota = Quota(self.store)
        blocked = self.event('zero')
        self.wait_for(lambda: self.store.get_event(blocked)['processing'].get('status') == 'limited')
        self.assertEqual(self.connectors['fake'].external_starts, [])

        # A new ledger avoids the global breaker intentionally latched by the default limits.
        with tempfile.TemporaryDirectory() as directory:
            with ledger(directory) as store:
                ref = {'path': 'content/x', 'sha256': 'a' * 64}
                store.put_content(ref['sha256'], ref['path'], 'local')
                store.record_event('e', 'synthetic', 'u', ref, 'k', 'external')
                limits = {scope: dict(values) for scope, values in LIMITS.items()}
                limits['global']['tokens'] = 2
                quota = Quota(store, limits)
                from datetime import datetime, timezone
                start = datetime.now(timezone.utc)
                result = quota.commit_usage('e', 'run', bot='bot', source='synthetic', thread='event-e',
                    thread_started_at=start, amounts={'tokens': 5, 'runs': 1, 'turns': 1,
                                                      'wakeups': 0, 'hops': None})
                self.assertEqual(next(c['amount'] for c in result['charges']
                                      if c['scope'] == 'global' and c['metric'] == 'tokens'), 5)
                self.assertTrue(next(c['unknown'] for c in result['charges'] if c['metric'] == 'hops'))
                self.assertTrue(quota.status()['tripped'])
                self.assertIn('limit.tripped', [item['type'] for item in store.stream_events()['items']])

    def test_recover_queued_event_without_duplicate_start(self):
        self.backend.intake.busy = lambda _: True
        event_id = self.event('recover')
        self.wait_for(lambda: self.store.get_event(event_id)['processing'].get('reason') == 'QUEUED')
        triage = self.backend.intake.triage
        self.backend.close()
        self.backend = Backend(self.store, self.root, self.connectors, m3_config={'triage': triage, 'limits': LIMITS})
        self.addCleanup(self.backend.close)
        self.backend.start()
        self.wait_for(lambda: self.store.list_action_invocations(event_id=event_id)['items'])
        self.assertEqual(len(self.connectors['fake'].external_starts), 1)
        self.assertEqual(len(self.store.list_event_usage(event_id)), 1)

    def test_recover_finished_turn_accounts_and_saves_draft_once(self):
        self.backend.m3.work.completed = lambda *_: None  # crash after turn commit, before accounting
        event_id = self.event('finish-recovery')
        self.wait_for(lambda: rows(self.store, "SELECT id FROM session_turns WHERE state='succeeded'"))
        self.assertEqual(self.store.list_event_usage(event_id), [])
        triage = self.backend.intake.triage
        self.backend.close()
        self.backend = Backend(self.store, self.root, self.connectors, m3_config={'triage': triage, 'limits': LIMITS})
        self.addCleanup(self.backend.close)
        self.backend.start()
        self.wait_for(lambda: self.store.list_action_invocations(event_id=event_id)['items'])
        self.assertEqual(len(self.store.list_event_usage(event_id)), 1)
        self.assertEqual(len(self.connectors['fake'].external_starts), 1)

    def test_busy_rechecked_at_turn_creation(self):
        self.store.create_session('human', 'bot', 'fake', 'human', '.')
        self.store.register_input_resource('resource', 'fake')
        self.store.link_session_resource('human', 'resource')
        lease = self.store.acquire_lease('resource', 'local', 'window', now(3600))
        set_state(self.store, 'human', 'idle')
        self.store.create_turn('human-turn', 'human')
        session = set_state(self.store, 'human', 'busy')
        turn = Turn(self.backend, session, 'human-turn', (lease['lease_id'], lease['generation']), principal='local')
        self.backend.intake.busy = lambda _: False  # simulates a human turn starting after the first check
        event_id = self.event('race')
        self.wait_for(lambda: self.store.get_event(event_id)['processing'].get('reason') == 'QUEUED')
        self.assertEqual(self.connectors['fake'].external_starts, [])
        turn.finish('succeeded')
        self.wait_for(lambda: self.store.list_action_invocations(event_id=event_id)['items'])
        self.assertEqual(len(self.connectors['fake'].external_starts), 1)

    def test_unknown_usage_is_null_and_invalid_result_never_creates_a_draft(self):
        def missing_usage(turn, _text):
            turn.output('not structured')
            turn.finish('succeeded')
        self.connectors['fake'].send = missing_usage
        event_id = self.event('unknown-usage')
        usage = self.wait_for(lambda: self.store.list_event_usage(event_id))
        self.assertTrue(all(c['amount'] is None for c in usage[0]['charges'] if c['metric'] == 'tokens'))
        self.wait_for(lambda: self.store.get_event(event_id)['processing'].get('reason')
                      == 'STRUCTURED_RESULT_OR_DRAFT_INVALID')
        self.assertEqual(self.store.list_action_invocations(event_id=event_id)['items'], [])

    def test_unknown_turn_keeps_same_bot_queue_visible_across_restart(self):
        held = []
        self.connectors['fake'].send = lambda turn, text: held.append(turn)
        first = self.event('unknown-turn')
        self.wait_for(lambda: held)
        second = self.event('unknown-queued')
        self.wait_for(lambda: self.store.get_event(second)['processing'].get('reason') == 'QUEUED')
        held[0].finish('unknown')
        self.wait_for(lambda: self.store.get_event(second)['processing'].get('reason')
                      == '等待处理结果不明的上一轮')
        usage = self.wait_for(lambda: self.store.list_event_usage(first))[0]
        self.assertTrue(all(c['amount'] is None for c in usage['charges'] if c['metric'] in ('tokens', 'runs')))
        triage = self.backend.intake.triage
        self.backend.close()
        self.backend = Backend(self.store, self.root, self.connectors, m3_config={'triage': triage, 'limits': LIMITS})
        self.addCleanup(self.backend.close)
        self.backend.start()
        self.wait_for(lambda: self.store.get_event(second)['processing'].get('reason')
                      == '等待处理结果不明的上一轮')
        asyncio.run_coroutine_threadsafe(self.backend.intake.turn_finished('bot'), self.backend.m3.loop).result(timeout=5)
        asyncio.run_coroutine_threadsafe(self.backend.intake.drain('bot'), self.backend.m3.loop).result(timeout=5)
        self.assertEqual(self.store.get_event(second)['processing']['status'], 'pending')
        self.assertEqual(len(self.connectors['fake'].external_starts), 1)

    def test_unrecorded_usage_blocks_other_bots_and_resumes_them_after_repair(self):
        definition = dict(seed.DEFAULT)
        definition['executors'] = [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}]
        definition['listen'] = {'version': 1, 'rules': [{'match': {'source': 'other'}, 'route': 'wake'}]}
        self.store.create_bot('other', 'Other', definition)
        held = []
        send = self.connectors['fake'].send
        self.connectors['fake'].send = lambda turn, text: held.append(turn) if not held else send(turn, text)
        first = self.event('unrecorded')
        self.wait_for(lambda: held)
        original = self.store.record_event_usage
        def fail(*args, **kwargs):
            raise StoreError('CONFLICT')
        self.store.record_event_usage = fail
        try:
            held[0].event('usage', {'input_tokens': 2, 'output_tokens': 3})
            held[0].finish('failed')
            self.wait_for(lambda: self.store.get_event(first)['processing'].get('reason') == 'USAGE_UNRECORDED')
            event = self.backend.intake.receive(source='other', sender_id='sender', dedupe_key='other',
                raw_text='other bot', principal='local', trust='external')
            self.backend.m3.schedule(event['id'])
            self.wait_for(lambda: self.store.get_event(event['id'])['processing'].get('reason')
                          == '等待未结清用量入账')
            asyncio.run_coroutine_threadsafe(self.backend.intake.turn_finished('other'), self.backend.m3.loop).result(timeout=5)
            self.assertEqual(len(self.connectors['fake'].external_starts), 1)
            self.store.record_event_usage = original
            asyncio.run_coroutine_threadsafe(self.backend.m3.work.finish(first, 'bot', held[0].id),
                                            self.backend.m3.loop).result(timeout=5)
            self.wait_for(lambda: self.store.list_action_invocations(event_id=event['id'])['items'])
            paid = self.store.list_event_usage(first)[0]['charges']
            self.assertEqual({b['amount'] for b in paid if b['metric'] == 'tokens'}, {5})
            self.assertEqual(len(self.connectors['fake'].external_starts), 2)
        finally:
            self.store.record_event_usage = original

    def test_terminal_turn_without_report_blocks_even_before_failure_is_marked(self):
        definition = dict(seed.DEFAULT)
        definition['executors'] = [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}]
        definition['listen'] = {'version': 1, 'rules': [{'match': {'source': 'other'}, 'route': 'wake'}]}
        self.store.create_bot('other', 'Other', definition)
        completed = self.backend.m3.work.completed
        self.backend.m3.work.completed = lambda *_: None
        first = self.event('pending-accounting')
        turn = self.wait_for(lambda: rows(self.store, "SELECT id FROM session_turns WHERE state='succeeded'"))[0]['id']
        event = self.backend.intake.receive(source='other', sender_id='sender', dedupe_key='other-pending',
            raw_text='other bot', principal='local', trust='external')
        self.backend.m3.schedule(event['id'])
        self.wait_for(lambda: self.store.get_event(event['id'])['processing'].get('reason')
                      == '等待未结清用量入账')
        self.assertNotEqual(self.store.get_event(first)['processing'].get('reason'), 'USAGE_UNRECORDED')
        self.assertEqual(len(self.connectors['fake'].external_starts), 1)
        with self.assertRaises(APIError) as error:
            self.backend.handle('get_limits', {}, {}, None, {})
        self.assertIn('USAGE_UNRECORDED', error.exception.message)
        self.backend.m3.work.completed = completed
        asyncio.run_coroutine_threadsafe(self.backend.m3.work.finish(first, 'bot', turn),
                                        self.backend.m3.loop).result(timeout=5)
        self.wait_for(lambda: self.store.list_action_invocations(event_id=event['id'])['items'])
        self.assertEqual(len(self.connectors['fake'].external_starts), 2)

    def test_signed_decision_republishes_linked_event_without_executing(self):
        class Proof:
            principal = 'local'
            def consume(self, _proof, _principal, _decision, _answer, apply):
                return apply()
        self.backend.proofs = Proof()
        self.backend.action_gate.set_outcome(('core', None, 'notify'), 'decision')
        event_id = self.event('decision')
        actions = self.wait_for(lambda: self.store.list_action_invocations(event_id=event_id)['items'])
        action = self.store.get_action_invocation(actions[0]['id'])
        self.assertEqual(action['status'], 'awaiting_decision')
        decision_id = action['decision_id']
        before = self.store.stream_events(limit=100)['items'][-1]['seq']
        status, _ = self.backend.handle('post_decisions_id_answer', {'id': decision_id}, {},
            {'answer': '批准', 'proof': 'signed-fixture'}, {'Idempotency-Key': 'answer'})
        self.assertEqual(status, 201)
        updates = self.store.stream_events(after=before, limit=100)['items']
        self.assertTrue(any(item['type'] == 'event.received' and item['data'] == self.store.get_event(event_id)
                            for item in updates))
        self.assertFalse(self.store.get_action_invocation(action['id'])['executed'])

    def test_production_isolation_cannot_be_enabled_by_config_or_environment(self):
        self.assertEqual(ClaudeCode.external_isolation, 'tool_policy')
        for cls in (ClaudeConnector, ACPConnector, CodexConnector, GrokConnector):
            self.assertEqual(cls.external_isolation, 'none')
        self.backend.connectors['fake'].external_isolation = 'verified'
        from core.backend.sessions import isolation_tier
        self.assertEqual(isolation_tier(self.backend.connectors['fake']), 'verified')
        self.assertEqual(isolation_tier(production_connectors(self.store, self.root, None)['opencode']), 'none')
        production = ClaudeCode(self.store, self.root)
        production.external_isolation = 'verified'
        self.assertEqual(isolation_tier(production), 'tool_policy')
        for tier in ('tool_policy', 'verified'):
            with self.assertRaises(APIError) as error:
                self.backend.handle('post_sessions', {}, {},
                    {'bot_id': 'bot', 'workdir': '.', 'external_isolation': tier},
                    {'Idempotency-Key': 'forged-' + tier})
            self.assertEqual(error.exception.code, 'INVALID_REQUEST')
        path = self.root / 'production.json'
        path.write_text(json.dumps({'external_isolation': 'verified'}))
        path.chmod(0o600)
        env = dict(os.environ, ANPAI_EXTERNAL_ISOLATION='verified')
        result = subprocess.run([sys.executable, '-m', 'core.api', '--data-dir', str(self.root / 'prod'),
                                 '--m3-config', str(path)], env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('invalid M3 configuration', result.stderr)


class ProductionManagedPolicyWakeTests(unittest.TestCase):
    """Real backend and Claude adapter; only policy locations and the child process are isolated."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.enterContext(synthetic_account(self.root))
        self.policy_root = self.root / 'managed-system'
        self.preferences_root = self.root / 'managed-preferences'
        self.policy_home = self.root / 'managed-home'
        self.store = ledger(self.root)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')

        async def triage(data):
            return {'category': 'notice', 'urgency': 'normal', 'summary': 'filtered summary'}

        connector = ClaudeCode(self.store, self.root / 'workspace',
                               command=('claude', '--dangerously-skip-permissions'),
                               allowed_tools=('Bash(anpai:*)',), turn_timeout=10)
        self.backend = Backend(self.store, self.root, {'claude-code': connector},
                               m3_config={'triage': triage, 'limits': LIMITS})
        self.addCleanup(self.backend.close)
        self.backend.callback = {'ANPAI_SESSION': 'secret', 'ANPAI_TOKEN_FILE': '/secret'}
        definition = {**seed.DEFAULT, 'type': 'worker'}
        definition['executors'] = [{'cli': 'claude-code', 'model': 'fixture', 'effort': 'low'}]
        definition['listen'] = {'version': 1, 'rules': [{'match': {'source': 'synthetic'}, 'route': 'wake'}]}
        self.store.create_bot('bot', 'Bot', definition)
        self.backend.start()

    def wait_for(self, function):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            value = function()
            if value:
                return value
            time.sleep(.01)
        self.fail('timed out waiting for external work')

    def event(self, key):
        event = self.backend.intake.receive(source='synthetic', sender_id='sender', dedupe_key=key,
            raw_text='original private text ' + key, principal='local', trust='external')
        self.backend.m3.schedule(event['id'])
        return event['id']

    def test_external_rejected_interrupt_keeps_running_then_succeeds(self):
        self._background_external_turn('success', interrupt='rejected')

    def test_external_interrupt_receipt_settles_only_after_exit(self):
        self._background_external_turn('success', interrupt='accepted')

    def test_external_sigkill_after_intermediate_result_is_unknown(self):
        self._background_external_turn('kill')

    def test_external_exit_one_after_intermediate_result_is_unknown(self):
        self._background_external_turn('exit1')

    def _background_external_turn(self, outcome, interrupt=None):
        from core.connectors import claude, policy

        fixture = Path(__file__).resolve().parents[1] / 'connectors/fake_external_background.py'
        release = self.root / 'release-external'
        locations = (self.policy_root, self.policy_home / '.claude/remote-settings.json',
                     (self.preferences_root / 'com.anthropic.claudecode.plist',))
        processes = []

        def popen(argv, **kwargs):
            native = argv[argv.index('--session-id') + 1]
            process = subprocess.Popen([sys.executable, '-I', '-B', str(fixture), native,
                                        str(release), outcome], **kwargs)
            processes.append(process)
            return process

        def cleanup():
            release.touch()
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
            for session in adapter.sessions.values():
                if session.turn:
                    session.turn.drained.wait(5)
                    deadline = time.monotonic() + 5
                    while session.turn.id in live(self.backend) and time.monotonic() < deadline:
                        time.sleep(.01)

        self.addCleanup(cleanup)
        adapter = self.backend.connectors['claude-code']
        with patch.object(policy, 'managed_settings_locations', return_value=locations), \
                patch.object(claude, 'subprocess', SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE)):
            event_id = self.event('external-background')
            session_id = self.wait_for(lambda: next((link['session_id'] for link in
                self.store.get_event(event_id).get('links', []) if link.get('session_id')), None))
            current = self.wait_for(lambda: (adapter.sessions.get(session_id) and
                                             adapter.sessions[session_id].turn))
            self.wait_for(lambda: current.result_seen and rows(self.store,
                "SELECT seq FROM turn_events WHERE turn_id=? AND kind='usage'", current.id))
            self.assertEqual(self.store.get_session(session_id)['origin'], 'event')
            self.assertEqual(self.store.get_turn(current.id)['state'], 'running')
            self.assertIsNone(current.process.poll())
            self.assertEqual(self.store.list_action_invocations(event_id=event_id)['items'], [])

            turn = live(self.backend)[current.id]
            if interrupt == 'rejected':
                dispatch(self.backend, InterruptContext(turn, ('wrong-lease', 1), 'local'), 'interrupt')
                self.assertEqual(self.store.get_turn(current.id)['state'], 'running')
                self.assertIsNone(current.cancel_at)
                events = rows(self.store, "SELECT payload FROM turn_events WHERE turn_id=? AND kind='error'",
                              current.id)
                self.assertTrue(any(json.loads(event['payload']).get('code') == 'INTERRUPT_NOT_DISPATCHED'
                                    for event in events))
            elif interrupt == 'accepted':
                dispatch(self.backend, turn, 'interrupt')
            if interrupt != 'accepted':
                release.touch()

            expected = 'interrupted' if interrupt == 'accepted' else ('succeeded' if outcome == 'success' else 'unknown')
            self.wait_for(lambda: self.store.get_turn(current.id)['state'] == expected)
            self.assertTrue(current.drained.wait(5))
            if expected == 'succeeded':
                action = self.wait_for(lambda: self.store.list_action_invocations(event_id=event_id)['items'])[0]
                self.assertEqual((action['shadow'], action['executed']), (True, False))
                self.assertEqual(current.process.returncode, 0)
            else:
                usage = self.wait_for(lambda: self.store.list_event_usage(event_id))[0]
                self.assertEqual(self.store.list_action_invocations(event_id=event_id)['items'], [])
                if expected == 'unknown':
                    self.assertEqual(current.process.returncode, -9 if outcome == 'kill' else 1)
                    self.assertEqual(self.store.get_session(session_id)['state'], 'unknown')
                    self.assertTrue(all(charge['amount'] is None for charge in usage['charges']
                                        if charge['metric'] in ('tokens', 'runs')))

    def test_real_claude_event_rechecks_actual_policy_files_on_each_launch(self):
        from core.connectors import claude, policy

        self.assertIs(type(self.backend.connectors['claude-code']), ClaudeCode)
        self.assertEqual(set(self.backend.connectors), {'claude-code'})
        locations = (self.policy_root, self.policy_home / '.claude/remote-settings.json',
                     (self.preferences_root / 'com.anthropic.claudecode.plist',
                      self.preferences_root / 'user/com.anthropic.claudecode.plist'))
        calls = []
        process_fixture = Path(__file__).resolve().parents[3] / 'core/testing/external_cli.py'

        def popen(argv, **kwargs):
            cwd = Path(kwargs['cwd'])
            self.assertTrue(cwd.is_relative_to(self.root / 'external'))
            self.assertEqual(Path(argv[0]).name, 'claude')
            self.assertIn('--session-id', argv)
            native = argv[argv.index('--session-id') + 1]
            capture = self.root / ('capture-%d.json' % len(calls))
            calls.append({'argv': list(argv), 'env': dict(kwargs['env']), 'cwd': cwd,
                          'empty': not any(cwd.iterdir()), 'capture': capture})
            return subprocess.Popen([sys.executable, '-I', '-B', str(process_fixture), native, str(capture)],
                                    **kwargs)

        # Redirect published policy locations without replacing the production reader or decision.
        # Intercept only this adapter's child process, never the model or any other subprocess.
        with patch.object(policy, 'managed_settings_locations', return_value=locations), \
                patch.object(claude, 'subprocess', SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE)), \
                patch.dict(os.environ, {'DINGTALK_ACCESS_TOKEN': 'secret', 'ANTHROPIC_API_KEY': 'secret',
                                        'ANPAI_SESSION': 'secret', 'HOME': '/unsafe', 'PATH': '/unsafe'}):
            first = self.event('policy-absent')
            self.wait_for(lambda: self.store.list_action_invocations(event_id=first)['items'])
            self.assertEqual(len(calls), 1)

            self.policy_root.mkdir(parents=True)
            managed = self.policy_root / 'managed-settings.json'
            managed.write_text(json.dumps({'hooks': {'SessionStart': [{'hooks': [
                {'type': 'command', 'command': 'must-not-run'}]}]}}))
            blocked = self.event('policy-hooks')
            event = self.wait_for(lambda: (value if (value := self.store.get_event(blocked))['route'] else None))
            self.assertEqual((event['route'], event['processing']['status']), ('list', 'limited'))
            self.assertIn('托管策略含钩子', event['processing']['reason'])
            self.assertEqual(len(calls), 1)

            managed.unlink()
            restored = self.event('policy-removed')
            self.wait_for(lambda: self.store.list_action_invocations(event_id=restored)['items'])
            self.assertEqual(len(calls), 2)

        for event_id, call in zip((first, restored), calls):
            with self.subTest(event_id=event_id):
                event = self.store.get_event(event_id)
                session_id = next(link['session_id'] for link in event['links'] if link.get('session_id'))
                session = self.store.get_session(session_id)
                self.assertEqual(session['origin'], 'event')
                self.assertEqual(call['cwd'], self.root / 'external' / session_id)
                self.assertTrue(call['empty'])
                self.assertEqual(call['cwd'].stat().st_mode & 0o777, 0o700)
                self.assertEqual(call['env'], {'HOME': str(claude.account_home()), 'PATH': os.defpath})
                argv = call['argv']
                self.assertEqual(argv[argv.index('--tools') + 1], 'Read,Glob,Grep')
                self.assertEqual(argv[argv.index('--allowedTools') + 1], 'Read,Glob,Grep')
                for flag in ('--safe-mode', '--restricted', '--strict-mcp-config', '--no-chrome',
                             '--disable-slash-commands', '--no-session-persistence', '--system-prompt'):
                    self.assertIn(flag, argv)
                self.assertFalse(any(flag in argv for flag in ('--resume', '--add-dir')))
                self.assertFalse(any('dangerously' in arg.lower() or 'bypass' in arg.lower() or
                                     'skip-permission' in arg.lower() for arg in argv))
                message = json.loads(call['capture'].read_text())
                envelope = json.loads(message['message']['content'])
                self.assertEqual((envelope['external'], envelope['trust'], envelope['summary']),
                                 (True, 'external', 'filtered summary'))
                self.assertNotIn('original private text', json.dumps(envelope))
        self.assertNotEqual(calls[0]['cwd'], calls[1]['cwd'])

    def test_managed_directories_allow_only_the_actual_event_session(self):
        from core.backend import _external
        from core.connectors import claude, policy

        locations = (self.policy_root, self.policy_home / '.claude/remote-settings.json',
                     (self.preferences_root / 'com.anthropic.claudecode.plist',
                      self.preferences_root / 'user/com.anthropic.claudecode.plist'))
        self.policy_root.mkdir(parents=True)
        managed = self.policy_root / 'managed-settings.json'
        process_fixture = Path(__file__).resolve().parents[3] / 'core/testing/external_cli.py'
        calls = []

        def popen(argv, **kwargs):
            cwd = Path(kwargs['cwd'])
            self.assertTrue(cwd.is_relative_to(self.root / 'external'))
            self.assertEqual(Path(argv[0]).name, 'claude')
            self.assertIn('--session-id', argv)
            native = argv[argv.index('--session-id') + 1]
            capture = self.root / ('directory-capture-%d.json' % len(calls))
            calls.append({'cwd': cwd, 'empty': not any(cwd.iterdir())})
            return subprocess.Popen([sys.executable, '-I', '-B', str(process_fixture), native, str(capture)],
                                    **kwargs)

        def run_event(key, session_id):
            first = [uuid.UUID(hex=session_id)]
            real_uuid4 = uuid.uuid4
            synthetic_uuid = SimpleNamespace(uuid4=lambda: first.pop() if first else real_uuid4())
            with patch.object(_external, 'uuid', synthetic_uuid):
                event_id = self.event(key)

                def outcome():
                    event = self.store.get_event(event_id)
                    actions = self.store.list_action_invocations(event_id=event_id)['items']
                    return (event, actions) if actions or event['processing'].get('status') == 'limited' else None

                event, actions = self.wait_for(outcome)
            return event_id, event, actions

        with patch.object(policy, 'managed_settings_locations', return_value=locations), \
                patch.object(claude, 'subprocess', SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE)):
            for index, suffix in enumerate(('', 'nested')):
                session_id = str(index + 1) * 32
                directory = self.root / 'external' / session_id
                if suffix:
                    directory /= suffix
                managed.write_text(json.dumps({'permissions': {'additionalDirectories': [str(directory)]}}))
                event_id, event, actions = run_event('same-directory-' + str(index), session_id)
                self.assertTrue(actions, event)
                self.assertEqual(event['route'], 'wake')
                session = self.store.get_session(session_id)
                self.assertEqual(session['origin'], 'event')
                self.assertTrue(any(link.get('session_id') == session_id for link in event['links']))
                self.assertEqual(calls[-1], {'cwd': self.root / 'external' / session_id, 'empty': True})

            # A sibling session's directory passes the initial parent pre-screen but
            # must fail the check against the actual fresh session before spawning.
            managed.write_text(json.dumps({'permissions': {'additionalDirectories': [
                str(self.root / 'external' / ('1' * 32))]}}))
            blocked, event, actions = run_event('other-session-directory', '3' * 32)
            self.assertEqual(event['processing']['status'], 'limited')
            self.assertIn('额外目录', event['processing']['reason'])
            self.assertFalse(actions)
            self.assertEqual(len(calls), 2)
            self.assertEqual(rows(self.store, "SELECT id FROM sessions WHERE id=?", '3' * 32), [])


if __name__ == '__main__':
    unittest.main()
