"""Only synthetic employees, local stdio, and disposable ledgers."""
import asyncio
import io
import json
import os
import runpy
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from core.backend import Backend, ledger
from core.backend.events import rows
from core.plugin_host import PluginError
from core.store import Store
from core.store.metrics_ro import read_host_metrics
from tests.core.backend.test_tasks import TaskFixture, FakeConnector
from tests.plugins.test_dispatch_plugin import write_policy_dir, base_routing, git, commit_policy


def grant(backend):
    backend.store.update_plugin_access('dispatch', expected_revision=1, enabled=True, grants=['dispatch.advise'])
    backend.m3.sync_plugin('dispatch')


class Integration(TaskFixture):
    def open_backend(self):
        self.store = ledger(self.directory)
        self.addCleanup(self.store.close)
        self.policy = self.directory / 'policy'
        routing = base_routing()
        routing['roles']['lookup'] = {'primary': ['exec-b', 'exec-a', 'exec-c']}
        write_policy_dir(self.policy, routing=routing)
        self.db = self.directory / 'metrics.sqlite3'
        self.config = dict(policy_dir=str(self.policy), metrics_db=str(self.db))
        self.backend = Backend(self.store, self.directory, {'fake': FakeConnector()},
                               m3_config={'dispatch_policy': self.config})
        self.addCleanup(self.backend.close)
        self.backend.m3.start()

    def setUp(self):
        super().setUp()
        self.workspace = self.directory.parent / 'workspace'
        (self.workspace / 'test/brief.md').write_text('Synthetic brief')
        self.lead = self.bot('lead', kind='supervisor')
        self.session_row, self.headers = self.session(self.lead)
        self.first = self.worker('first', 'deepseek-a')
        self.second = self.worker('second', 'kimi-b')
        self.runtime = self.backend.m3
        self.host = self.runtime.host
        with Store(self.db) as fixture:
            db = fixture._conn
            db.execute('CREATE TABLE host_metrics(ts REAL,host TEXT,res_s INT,cpu_pct REAL,mem_pct REAL,'
                       'active_runs INT,net_ok INT)')
            for host in ('mac', 'laptop'):
                db.execute('INSERT INTO host_metrics VALUES(?,?,5,20,30,0,1)', (time.time(), host))
            db.commit()

    def worker(self, name, model):
        bot = self.bot(name)
        (self.workspace / name).mkdir()
        definition = self.store.get_bot(bot['id'])['definition']
        definition['executors'][0]['model'] = model
        return self.call('put_bots_id', {**definition, 'studio': name},
                         headers={'If-Match': '"1"'}, id=bot['id'])[1]

    def enable(self, mode='active'):
        self.config.update(enabled=True, mode=mode)
        grant(self.backend)

    def dispatch(self, role='lookup', task=None, key=None):
        task = task or self.task(self.lead, headers=self.headers)
        return self.call('post_task_dispatch', dict(role=role, task_revision=task['revision']),
                         id=task['id'], headers=self.headers, key=key)

    def audit(self):
        return json.loads(rows(self.store, "SELECT response FROM idempotency WHERE path='/dispatch/advisory' "
                               "ORDER BY rowid DESC")[0]['response'])

    def test_builtin_interpreter(self):
        self.assertEqual(self.host.connections['dispatch'].manifest['run'][0], sys.executable)

    def test_cli_dispatch_policy(self):
        path = self.directory / 'm3.json'
        argv = ['core.api', '--m3-config', str(path), '--data-dir', str(self.directory)]

        def parse(value):
            path.write_text(json.dumps(value))
            path.chmod(0o600)
            # Stop immediately after parsing, before service startup.
            with patch.object(sys, 'argv', argv), patch('sys.stderr', new_callable=io.StringIO) as stderr, \
                    patch('core.limits.load_config', side_effect=SystemExit(0)), self.assertRaises(SystemExit) as cm:
                runpy.run_module('core.api.__main__', run_name='__main__')
            return cm.exception.code, stderr.getvalue()

        repo = dict(enabled=True, mode='active', advisory_roles=['lookup'], timeout_s=.4,
                    policy_repo=str(self.policy), policy_subdir='skills/dispatch', metrics_db=str(self.db))
        for policy in ({}, self.config, repo):
            self.assertEqual(parse({'dispatch_policy': policy}), (0, ''))
        for policy in (None, [], {'unknown': 1}, {'enabled': 1}, {'mode': 'auto'},
                       {'advisory_roles': 'lookup'}, {'advisory_roles': [1]}, {'advisory_roles': ['a/b']},
                       {'timeout_s': True}, {'timeout_s': 0}, {'timeout_s': .6}, {'timeout_s': '0.1'},
                       {'policy_dir': 'relative'}, {'metrics_db': 1}, dict(repo, policy_dir=str(self.policy)),
                       dict(repo, policy_subdir='../policy'), dict(repo, policy_subdir='/policy')):
            with self.subTest(policy=policy):
                code, error = parse({'dispatch_policy': policy})
                self.assertEqual(code, 2)
                self.assertIn('invalid M3 configuration', error)
        self.assertEqual(parse({'dispatch_policy': repo, 'unexpected': True})[0], 2)

    def provider_policy(self):
        routing = base_routing()
        routing['roles']['lookup'] = {'primary': ['exec-a', 'exec-b', 'exec-c']}
        models = ['jwipc/k3.2-flash', 'jwipc/deepseek-v4.1-flash', 'jwipc/MiniMax-M4']
        for name, model in zip(('exec-a', 'exec-b', 'exec-c'), models):
            routing['executors'][name]['model'] = model
        write_policy_dir(self.policy, routing=routing)
        definition = self.store.get_bot(self.second['id'])['definition']
        definition['executors'][0].update(model=models[1], effort='高')
        self.call('put_bots_id', definition, headers={'If-Match': '"2"'}, id=self.second['id'])
        self.enable()

    def test_provider_choice_chinese_effort_and_gap_audit(self):
        self.provider_policy()
        status, result = self.dispatch()
        audit = self.audit()
        self.assertEqual(status, 201, audit)
        self.assertIsNone(audit['fallback_reason'], audit)
        self.assertEqual(audit['plugin_choice'], self.second['id'])
        self.assertEqual(result['run']['executor'], self.second['id'])
        self.assertEqual(result['run']['model'], 'jwipc/deepseek-v4.1-flash')
        self.assertEqual(audit['actual_model'], 'jwipc/deepseek-v4.1-flash')
        self.assertEqual(result['run']['effort'], '高')
        self.assertEqual(audit['unregistered_models'], ['jwipc/k3.2-flash', 'jwipc/MiniMax-M4'])
        self.assertEqual(audit['actual_choice'], self.second['id'])

    def test_provider_gap_in_block_report(self):
        self.provider_policy()
        self.call('put_dispatch_rules', {'roles': {'lookup': {'primary': []}}, 'rules': []},
                  headers={'If-Match': '"0"'})
        task = self.task(self.lead, headers=self.headers)
        status, result = self.dispatch(task=task)
        self.assertEqual(status, 409)
        notice = '派工推荐了未登记模型 jwipc/k3.2-flash，请先登记对应员工'
        self.assertEqual(self.audit()['model_notice'], notice)
        report, = self.backend.dispatch_ledger.blocks(task['id'], result['error']['request_id'], 0, 1)['items']
        self.assertEqual(report['summary'], notice)

    def test_model_validation_is_field_specific(self):
        from core.backend._dispatch_advisory import Trial
        trial = Trial(self.backend, self.config, 'lookup', None)
        for model in ('C:/m', '/p', 'p/', '..', 'p/a..b', 'p/../q', 'p/m/v', 'p\\m', 'a' * 65,
                      'a' * 64 + '/' + 'b' * 64):
            self.assertFalse(trial.safe_model(model), model)
        candidate = dict(bot_id='bot', model='p/m', cli='fake', role_type='worker')
        for effort in ('低', '中', '高', '更高', '最高', 'high'):
            self.assertTrue(trial.safe_candidate(dict(candidate, effort=effort)))
        for field in ('bot_id', 'cli', 'role_type', 'effort'):
            self.assertFalse(trial.safe_candidate({**candidate, 'effort': 'high', field: 'p/m'}))

    def test_default_off_and_grant_required(self):
        self.assertFalse(self.store.get_plugin_access('dispatch')['enabled'])
        self.config['enabled'] = True
        self.store.update_plugin_access('dispatch', expected_revision=1, enabled=True)
        self.runtime.sync_plugin('dispatch')
        self.assertFalse(self.runtime.authorize('dispatch').enabled)
        self.config['enabled'] = False
        with patch.object(self.host, 'advise_dispatch') as ask:
            self.assertEqual(self.dispatch()[1]['run']['executor'], self.first['id'])
            ask.assert_not_called()
        self.assertFalse(rows(self.store, "SELECT response FROM idempotency WHERE path='/dispatch/advisory'"))

    def test_shadow_real_stdio(self):
        self.enable('shadow')
        self.assertEqual(self.dispatch()[1]['run']['executor'], self.first['id'])
        audit = self.audit()
        self.assertIsNone(audit['fallback_reason'], audit)
        self.assertEqual(audit['legacy_choice'], self.first['id'])
        self.assertEqual(audit['plugin_choice'], self.second['id'])
        self.assertEqual(audit['recommended_host'], 'laptop')
        self.assertIn('grok-c', audit['unregistered_models'])
        self.assertIn('请先登记对应员工', audit['model_notice'])
        self.assertEqual(audit['actual_choice'], self.first['id'])
        self.assertNotIn(str(self.directory), json.dumps(audit))

    def test_active_real_stdio(self):
        self.enable()
        status, value = self.dispatch()
        audit = self.audit()
        self.assertEqual(status, 201, (value, audit))
        self.assertEqual(value['run']['executor'], self.second['id'], audit)
        self.assertEqual(audit['actual_host'], 'mac')
        self.assertEqual(audit['host_notice'], '原建议用笔记本，实际在 Mac 执行')

    def test_other_roles_stay_shadow(self):
        self.enable()
        self.assertEqual(self.dispatch('code')[1]['run']['executor'], self.first['id'])
        self.assertEqual(self.audit()['mode'], 'shadow')

    def test_mac_unavailable(self):
        self.enable()
        with Store(self.db) as fixture:
            db = fixture._conn
            db.execute("UPDATE host_metrics SET cpu_pct=99 WHERE host='mac'")
            db.commit()
        status, result = self.dispatch()
        self.assertEqual(status, 409, self.audit())
        self.assertIn('Mac', result['error']['message'])
        self.assertFalse(rows(self.store, 'SELECT id FROM runs'))

    def test_candidate_cap_preserves_roster_order_and_real_stdio(self):
        from core.backend._dispatch_advisory import Trial
        from core.backend.dispatching import _role_policy

        self.enable()
        task = self.task(self.lead, headers=self.headers)
        revision, settings, bots = _role_policy(self.backend, task, 'lookup')
        original = list(bots)
        for i in range(130):
            name = f'extra-{i:03}'
            bots[name] = bots[self.first['id']]
            settings.executors[name] = {**settings.executors[self.first['id']], 'model': f'fixture-{i}'}
        ask = self.host.advise_dispatch
        sent = []

        async def observe(plugin, params, **kwargs):
            sent.append([candidate['bot_id'] for candidate in params['candidates']])
            return await ask(plugin, params, **kwargs)

        for pinned in (None, 'extra-129'):
            with self.subTest(pinned=pinned), \
                    patch('core.backend.dispatching._role_policy', return_value=(revision, settings, bots)), \
                    patch.object(self.host, 'advise_dispatch', observe):
                item = Trial(self.backend, self.config, 'lookup', pinned)
                item.ask(task['id'], [])
                expected = list(bots) if pinned is None else [pinned, *original, *list(bots)[len(original):-1]]
                self.assertEqual(sent[-1], expected[:128])
                self.assertTrue(item.audit['candidates_truncated'])
                self.assertIsNone(item.audit['fallback_reason'], item.audit)
                self.assertEqual(item.audit['plugin_choice'], pinned or self.second['id'])

    def test_configured_mac_thresholds_and_missing_defaults(self):
        self.enable()
        from core.backend._dispatch_advisory import Trial
        from core.backend.dispatching import DispatchBlocked

        healthy = dict(cpu_pct=20, mem_pct=20, age_s=0.1, slots_used=0, slots_max=3, net_ok=True, samples=1)
        task = self.task(self.lead, headers=self.headers)
        config_path = self.policy / 'dispatch-config.json'
        cases = [
            ({'mac_cpu_pct': 20}, {}, 409),
            ({'mac_cpu_pct': 90}, {'cpu_pct': 85}, 201),
            ({'mac_mem_pct': 20}, {}, 409),
            ({'stale_after_s': 0.5}, {'age_s': 1}, 409),
            (None, {'cpu_pct': 80}, 409),
            (None, {'mem_pct': 80}, 409),
            (None, {'age_s': 31}, 409),
            (None, {'age_s': 30, 'cpu_pct': 79, 'mem_pct': 79}, 201),
        ]
        for routing, mac_fields, expected in cases:
            with self.subTest(routing=routing, mac=mac_fields):
                if routing is None:
                    config_path.unlink(missing_ok=True)
                else:
                    config_path.write_text(json.dumps({'routing': routing}))
                metrics = dict(metrics_available=True, laptop=healthy, mac={**healthy, **mac_fields})
                with patch('core.backend._dispatch_advisory.read_host_metrics', return_value=metrics):
                    item = Trial(self.backend, self.config, 'lookup', None)
                    item.ask(task['id'], [])
                self.assertTrue(item.ranked, item.audit)
                if expected == 409:
                    with self.assertRaises(DispatchBlocked) as blocked:
                        item.check(self.second['id'], 'kimi-b', final=True)
                    self.assertEqual(blocked.exception.reason, 'MAC_UNAVAILABLE')
                else:
                    item.check(self.second['id'], 'kimi-b', final=True)

    def test_mac_thresholds_from_committed_policy(self):
        from core.backend._dispatch_advisory import _source

        repo = self.directory / 'threshold-repo'
        target = repo / 'skills/dispatch'
        routing = base_routing()
        routing['roles']['lookup'] = {'primary': ['exec-b', 'exec-a']}
        write_policy_dir(target, routing=routing, config={'routing': {'mac_cpu_pct': 20}})
        git(repo, 'init', '-b', 'main')
        commit_policy(repo)
        (target / 'dispatch-config.json').write_text('{"routing":{"mac_cpu_pct":99}}')
        _, _, thresholds = _source({'policy_repo': str(repo)}, time.monotonic() + 5, thresholds=True)
        self.assertEqual(thresholds, dict(mac_cpu_pct=20, mac_mem_pct=80, stale_after_s=30))

    def test_unreadable_or_invalid_mac_config_falls_back(self):
        from core.backend._dispatch_advisory import mac_thresholds

        for raw in (None, b'bad JSON', b'null', b'{"routing":[]}',
                    b'{"routing":{"mac_cpu_pct":true,"mac_mem_pct":101,"stale_after_s":0}}'):
            with self.subTest(raw=raw):
                self.assertEqual(mac_thresholds(raw), dict(mac_cpu_pct=80, mac_mem_pct=80, stale_after_s=30))

    def test_unregistered_without_eligible_alternative(self):
        self.enable()
        self.call('put_dispatch_rules', {'roles': {'lookup': {'primary': []}}, 'rules': []},
                  headers={'If-Match': '"0"'})
        status, result = self.dispatch()
        self.assertEqual(status, 409)
        self.assertIn('派工推荐了未登记模型 grok-c，请先登记对应员工', result['error']['message'])

    def test_timeout_and_idempotency(self):
        self.enable()
        task = self.task(self.lead, headers=self.headers)
        observed = []

        async def slow(pid, params, timeout):
            observed.append((timeout, self.store.in_transaction(), params))
            await asyncio.sleep(.55)

        with patch.object(self.host, 'advise_dispatch', slow):
            result = self.dispatch(task=task, key='same')
        self.assertEqual(self.audit()['fallback_reason'], 'timeout')
        self.assertEqual(result[1]['run']['executor'], self.first['id'])
        self.assertEqual(self.dispatch(task=task, key='same'), result)
        self.assertEqual(len(rows(self.store, 'SELECT id FROM runs')), 1)
        budget, inside, params = observed[0]
        self.assertLessEqual(budget, .5)
        self.assertFalse(inside)
        for value in (self.session_row['id'], task['id'], str(self.directory)):
            self.assertNotIn(value, json.dumps(params))

    def test_git_main_ignores_uncommitted_bans(self):
        repo = self.directory / 'repo'
        target = repo / 'skills/dispatch'
        write_policy_dir(target, owner={'rules': [dict(id='stop', roles=['lookup'], since='2020-01-01',
                                                       disable=['exec-a'])]})
        git(repo, 'init', '-b', 'main')
        commit_policy(repo)
        (target / 'owner-rules.json').write_text('{"rules":[]}')
        self.config.pop('policy_dir')
        self.config.update(policy_repo=str(repo), enabled=True)
        self.assertEqual(self.dispatch()[1]['run']['executor'], self.second['id'])

    def test_changed_policy_discards_entire_result(self):
        self.enable()
        ask = self.host.advise_dispatch

        async def changed(*args, **kwargs):
            result = await ask(*args, **kwargs)
            (self.policy / 'project-rules.json').write_text('{"projects":{}}')
            return result

        with patch.object(self.host, 'advise_dispatch', changed):
            self.assertEqual(self.dispatch()[1]['run']['executor'], self.first['id'])
        self.assertEqual(self.audit()['fallback_reason'], 'policy_version')

    def test_bans_reloaded_inside_transaction(self):
        self.enable()
        from core.backend import _dispatch_advisory
        check = _dispatch_advisory.evaluate_hard_bans
        observed = []

        def observe(*args, **kwargs):
            observed.append(self.store.in_transaction())
            return check(*args, **kwargs)

        with patch.object(_dispatch_advisory, 'evaluate_hard_bans', observe):
            self.assertEqual(self.dispatch()[0], 201)
        self.assertTrue(observed and all(observed))

    def test_corrupt_model(self):
        self.enable()
        ask = self.host.advise_dispatch

        async def corrupt(*args, **kwargs):
            result = await ask(*args, **kwargs)
            result['ranked'][0]['model'] = 'different'
            return result

        with patch.object(self.host, 'advise_dispatch', corrupt):
            self.assertEqual(self.dispatch()[1]['run']['executor'], self.first['id'])
        self.assertEqual(self.audit()['fallback_reason'], 'invalid_candidate')

    def test_revoked_after_response(self):
        self.enable()
        ask = self.host.advise_dispatch

        async def revoke(*args, **kwargs):
            result = await ask(*args, **kwargs)
            self.store.update_plugin_access('dispatch', expected_revision=2, grants=[])
            return result

        with patch.object(self.host, 'advise_dispatch', revoke):
            self.assertEqual(self.dispatch()[1]['run']['executor'], self.first['id'])
        self.assertEqual(self.audit()['fallback_reason'], 'revoked')

    def test_named_crash_keeps_pin_and_never_resends(self):
        self.enable()
        worker, _ = self.session(self.first)
        task = self.task(self.lead)
        with patch.object(self.host, 'advise_dispatch', side_effect=PluginError('offline')):
            run = self.make_run(task, worker, key='named')
            self.assertEqual(self.make_run(task, worker, key='named'), run)
        self.assertEqual(run['executor'], self.first['id'])
        self.assertEqual(len(rows(self.store, 'SELECT id FROM runs')), 1)

    def test_roster_changes_before_admission(self):
        self.enable()
        ask = self.host.advise_dispatch

        async def changed(*args, **kwargs):
            result = await ask(*args, **kwargs)
            self.call('put_dispatch_rules', {'roles': {'lookup': {'primary': [self.first['id']]}},
                                             'rules': []}, headers={'If-Match': '"0"'})
            return result

        with patch.object(self.host, 'advise_dispatch', changed):
            self.assertEqual(self.dispatch()[1]['run']['executor'], self.first['id'])
        self.assertEqual(self.audit()['fallback_reason'], 'stale_candidates')

    def test_offline_bans_and_named_run(self):
        self.enable()
        worker_session, _ = self.session(self.first)
        task = self.task(self.lead)
        owner = self.policy / 'owner-rules.json'
        owner.write_text(json.dumps({'rules': [dict(id='stop', roles=['*'], since='2020-01-01',
                                                    disable=['deepseek-a'])]}))
        with patch.object(self.host, 'advise_dispatch', side_effect=PluginError('offline')):
            self.error('CONFLICT', 'post_runs', self.run_input(task, worker_session))
            self.assertEqual(self.dispatch()[1]['run']['executor'], self.second['id'])
            routing = self.policy / 'routing.json'
            routing.write_text(json.dumps({'model_aliases': {'kimi-b': 'opus'}}))
            self.assertEqual(self.dispatch()[0], 409)
        self.assertEqual(len(rows(self.store, 'SELECT id FROM runs')), 1)

    def test_circuit_and_fallback(self):
        self.enable()
        launches = []
        finished = threading.Event()

        def send(turn, text):
            launches.append(turn.session['bot_id'])
            if len(launches) == 1:
                turn.finish('failed', {'code': 'QUOTA_EXHAUSTED'})
            else:
                turn.finish('succeeded')
                finished.set()

        self.backend.connectors['fake'].send = send
        with patch.object(self.host, '_request', side_effect=PluginError('offline')) as rpc:
            self.assertEqual(self.dispatch()[0], 201)
            self.assertTrue(finished.wait(4))
            self.assertEqual(launches, [self.first['id'], self.second['id']])
            for _ in range(2):
                self.dispatch('absent')
            self.assertEqual(rpc.call_count, 3)
            self.assertEqual(self.audit()['fallback_reason'], 'circuit_open')

    def test_metrics_ro_live_wal(self):
        with Store(self.db) as fixture:
            db = fixture._conn
            db.execute('PRAGMA journal_mode=WAL')
            db.execute("INSERT INTO host_metrics VALUES(?, 'mac', 5, 40, 50, 0, 1)", (time.time()-5,))
            db.commit()

            def state():
                return (self.db.stat().st_mtime_ns, self.db.with_name(self.db.name+'-wal').read_bytes(),
                        db.execute('SELECT count(*) FROM host_metrics').fetchone())

            before = state()
            mac = read_host_metrics(self.db)['mac']
            self.assertEqual((mac['cpu_pct'], mac['mem_pct'], mac['samples']), (30, 40, 2))
            self.assertEqual(before, state())
        missing = self.directory / 'absent'
        self.assertFalse(read_host_metrics(missing)['metrics_available'])
        self.assertFalse(missing.exists())
        self.assertFalse(read_host_metrics(self.directory / 'ledger.sqlite3')['metrics_available'])

    def test_two_upgrades_and_rollback_on_copy(self):
        self.call('put_dispatch_rules', {'roles': {'lookup': {'primary': [self.first['id']]}}, 'rules': []},
                  headers={'If-Match': '"0"'})
        ref = self.call('post_v1_content', {'text': 'Synthetic', 'media_type': 'text/plain'})[1]
        sid = self.session_row['id']
        message = {'from': 'local', 'to': self.lead['id'], 'thread': 'demo', 'kind': 'notice',
                   'trust': 'owner', 'hop': 0, 'body_ref': ref}
        self.store.append_message(sid, dict(message, mid='initial'))
        copy = self.directory.parent / 'copy'
        copy.mkdir()
        with ledger(copy) as dest:
            self.store._conn.backup(dest._conn)
        schema = 'SELECT name,sql FROM sqlite_master ORDER BY name'
        # A release checkout can also run the last pass through its previous
        # backend. Source-only CI still exercises disabled-policy rollback.
        previous = os.environ.get('ANPAI_TEST_PREVIOUS_CORE')
        for i, enabled in enumerate([True, True, False]):
            if i == 2 and previous:
                script = '''
import json, sys
from core.backend import Backend, ledger
from core.backend.events import rows
path, sid, bot, message, expected = json.loads(sys.stdin.read())
with ledger(path) as store:
    service = Backend(store, path)
    try:
        service.m3.start()
        assert store.get_bot(bot) == expected['bot']
        assert store.get_session(sid) == expected['session']
        assert service.dispatch_ledger.rules() == expected['rules']
        assert rows(store, 'SELECT name,sql FROM sqlite_master ORDER BY name') == expected['schema']
        store.append_message(sid, dict(message, mid='new-2'))
        assert [m['mid'] for m in store.list_messages(sid)['items']] == ['initial','new-0','new-1','new-2']
    finally:
        service.close()
'''
                expected = dict(bot=self.store.get_bot(self.first['id']), session=self.store.get_session(sid),
                                rules=self.backend.dispatch_ledger.rules(), schema=rows(self.store, schema))
                subprocess.run([sys.executable, '-B', '-c', script], cwd=previous, check=True, timeout=20,
                               input=json.dumps([str(copy), sid, self.first['id'], message, expected]), text=True)
                continue
            with ledger(copy) as store:
                service = Backend(store, copy, m3_config={'dispatch_policy': {'enabled': enabled}})
                try:
                    service.m3.start()
                    self.assertEqual(rows(store, schema), rows(self.store, schema))
                    self.assertEqual(store.get_bot(self.first['id']), self.store.get_bot(self.first['id']))
                    self.assertEqual(store.get_session(sid), self.store.get_session(sid))
                    self.assertEqual(service.dispatch_ledger.rules(), self.backend.dispatch_ledger.rules())
                    store.append_message(sid, dict(message, mid=f'new-{i}'))
                    self.assertEqual(len(store.list_messages(sid)['items']), i+2)
                finally:
                    service.close()


class GraphTrial(unittest.TestCase):
    def test_graph_rerun_crash_falls_back_once(self):
        from tests.core.backend.test_m4_graph_rerun import GraphRerunActionTests
        fixture = GraphRerunActionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.backend.m3.config['dispatch_policy'] = {'enabled': True}
        grant(fixture.backend)
        with patch.object(fixture.backend.m3.host, 'advise_dispatch', side_effect=PluginError('offline')) as ask:
            status, _ = fixture.action('legal', 'once')
            self.assertEqual(status, 201)
            ask.assert_awaited_once()
            count = len(rows(fixture.store, 'SELECT id FROM runs'))
            fixture.action('legal', 'once')
            self.assertEqual(len(rows(fixture.store, 'SELECT id FROM runs')), count)
