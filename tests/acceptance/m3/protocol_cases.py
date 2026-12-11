"""06–09: real discovery, process, protocol and service authorization matrices."""
import json
import os
import time


class ProtocolCases:
    def status(self, pid):
        return self.m3('f1', action='status', id=pid)['status']

    def kick(self, pid, **patch):
        return self.m3('f1', action='kick', id=pid, patch=patch)

    def stopped(self, pid):
        return self.wait(lambda: self.status(pid) if self.status(pid)['state'] not in
                         ('running', 'initializing', 'stopping') else None, '插件隔离 ' + pid)

    def packet(self, pid, rid, **params):
        self.kick(pid, emits=[dict(id=rid, params=params)])

    def denied_packet(self, pid, rid, **params):
        self.packet(pid, rid, **params)
        def result():
            rows = self.m3('f1', action='audit', id=pid)['items']
            return next((x for x in rows if x['id'] == rid and x['event'] == 'err'), None) or (
                self.status(pid)['state'] not in ('running', 'initializing'))
        self.wait(result, '拒绝插件越权包')

    def test_06_manifest_and_argv(self):
        base = dict(id='valid', name='Synthetic', version='1', run=['/not/executed'],
                    activation=['manual'], events=[], panels=[], actions=[], subscriptions=[], permissions=[])
        bad = [{k: v for k, v in base.items() if k != 'name'}, {**base, 'id': 'Bad ID'},
               {**base, 'run': 'echo shell'}, {**base, 'actions': [dict(id='a', title='a', effect='local',
               parameters={'type': 'object', 'properties': {}, 'required': ['absent'], 'additionalProperties': False})]},
               {**base, 'id': 'duplicate'}, {**base, 'id': 'duplicate'}]
        found = self.plugin([dict(dir='bad' + str(i), raw=value) for i, value in enumerate(bad)] +
                            [dict(id='good', extra_args=['$(id)', '`uname`', ';echo forbidden'],
                                  manifest={'activation': ['manual']})])
        self.assertEqual(len(found['rejected']), len(bad), '产品缺陷: 非法/重复清单未全部拒绝; core/plugin_host/schema.py:61')
        self.assertEqual(found['ids'], ['dingtalk', 'good', 'graph', 'schedule', 'workspace'])
        self.m3('f1', action='activate', activation='unmatched')
        self.assertIsNone(self.status('good')['pid'])
        self.enable('good')
        state = self.status('good')
        self.assertNotEqual(state['pid'], json.loads((self.root / 'service.json').read_text())['pid'])
        home = self.root / 'data/run/test/m3/p/good'
        self.assertTrue({'$(id)', '`uname`', ';echo forbidden'} <= set(json.loads((home / 'argv.json').read_text())))
        audit = self.m3('f1', action='audit', id='good')['items']
        self.assertEqual(audit[0]['method'], 'initialize')
        self.m3('f1', action='stop', id='good')
        self.wait(lambda: self.m3('f1', action='observe', id='good')['reaped'], '插件收尸')
        self.assertTrue(any(x['method'] == 'shutdown' for x in self.m3('f1', action='audit', id='good')['items']))
        with self.assertRaises(ProcessLookupError):
            os.kill(state['pid'], 0)

    def test_07_plugin_failures(self):
        specs = [dict(id='healthy')]
        for name, behavior in [('crash', {'on_initialize': 'crash'}), ('init', {'on_initialize': 'hang'}),
                ('request', {'on_request': 'hang'}), ('noread', {}), ('stdout', {}), ('stderr', {})]:
            specs.append(dict(id=name, behavior=behavior, permissions=['events.emit', 'lifecycle.read'],
                              manifest={'subscriptions': ['task.created']}))
        self.plugin(specs)
        self.enable('healthy')
        rss_before = self.m3('f1', action='observe', id='healthy')['service_peak_kib']
        stream = self.stream()
        confirmed = self.emit('confirmed', 'durable', pid='healthy')
        self.assertTrue(confirmed['accepted'])
        for index, name in enumerate(('crash', 'init', 'request', 'noread', 'stdout', 'stderr')):
            with self.subTest(fault=name):
                started = time.monotonic()
                self.enable(name)
                if name in ('stdout', 'stderr'):
                    self.kick(name, mode='flood_out' if name == 'stdout' else 'flood_err')
                if name == 'noread':
                    self.kick(name, mode='noread')
                    self.wait(lambda: any(x['event'] == 'noread' for x in self.m3('f1', action='audit', id=name)['items']), '停止读取stdin')
                if name in ('request', 'noread'):
                    payload = dict(event_id='synthetic', seq=1, kind='task.created', cause_id=None,
                        data=dict(id='task', title='x' * 900000, owner_bot='synthetic', change=False,
                                  line_id=None, graph_ref=None, state='new', evidence=[], external_ref=None,
                                  created_by='synthetic', revision=1))
                    self.m3('f1', action='request', id=name, method='lifecycle.deliver', params=payload)
                state = self.stopped(name)
                if name in ('init', 'request', 'noread'):
                    self.assertGreaterEqual(time.monotonic() - started, 29,
                        '产品缺陷: 未按契约30秒等待超时; core/plugin_host/host.py:179')
                    self.assertEqual(state['state'], 'timed_out')
                self.wait(lambda: self.m3('f1', action='observe', id=name)['reaped'], '故障进程回收')
                stats = self.m3('f1', action='observe', id=name)
                self.assertLessEqual(stats['queue'], 16)
                self.assertLessEqual(stats['pending'], 16)
                self.assertLessEqual(stats['ids'], 4096)
                self.assertLessEqual(len(stats['logs']), 64)
                self.assertEqual(stats['rss_kib'], 0)
                self.assertLess(stats['service_peak_kib'] - rss_before, 64 * 1024,
                    '产品缺陷: 故障插件让服务峰值内存增长超过64MiB; core/plugin_host/host.py:226')
                self.assertLess(stats['child_peak_kib'], 64 * 1024)
                self.assertEqual(state['attempts'], 1)
                self.assertTrue(self.emit('alive' + name, 'healthy', 3000 + index, 'healthy')['accepted'])
                stream.until('event.received', lambda e: e['data']['dedupe_key'] == 'alive' + name)
                self.http('GET', '/v1/status')
                self.http('GET', '/v1/snapshot')
        self.control('restart_service')
        self.assertTrue(any(e['dedupe_key'] == 'confirmed' for e in self.events()))

    def test_08_protocol_matrix(self):
        modes = ['nonjson', 'version', 'notification', 'batch', 'wrong_id', 'reverse', 'duplicate', 'oversize', 'preinit', 'late']
        self.plugin([dict(id='p' + str(i), behavior=({'on_initialize': 'preinit'} if mode == 'preinit' else
                    {'on_shutdown': 'emit'} if mode == 'late' else {})) for i, mode in enumerate(modes)] +
                    [dict(id='valid', behavior={'split': True})])
        for index, mode in enumerate(modes):
            with self.subTest(protocol=mode):
                pid = 'p' + str(index)
                self.enable(pid)
                before = len(self.events())
                if mode == 'late':
                    self.m3('f1', action='stop', id=pid)
                elif mode != 'preinit':
                    self.kick(pid, **({'mode': mode} if mode in ('duplicate', 'oversize') else {'mode': 'bad', 'bad': mode}))
                self.stopped(pid)
                self.assertEqual(len(self.events()) - before, 1 if mode == 'duplicate' else 0,
                    '产品缺陷: 非法协议导致额外入账; core/plugin_host/host.py:226')
        self.enable('valid')
        self.assertTrue(self.emit('utf8', '分片中文', pid='valid')['accepted'])
        self.kick('valid', split=False, mode='sticky', emits=[])
        self.wait(lambda: sum(e['dedupe_key'].startswith('sticky') for e in self.events()) == 2, 'NDJSON粘包')

    def test_09_grants_and_revocation(self):
        names = ['undeclared', 'ungranted', 'granted', 'source', 'identity', 'trust', 'panel', 'foreign', 'decision']
        self.plugin([dict(id=n, permissions=[] if n == 'undeclared' else ['events.emit', 'panels.update']) for n in names])
        for n in names:
            info = self.http('GET', '/v1/plugins/' + n)
            self.http('PATCH', '/v1/plugins/' + n, dict(enabled=True, grants=[] if n == 'ungranted' else info['permissions']),
                      200, {'If-Match': '"%d"' % info['revision']})
        normal = dict(source='S', sender_id='U', dedupe_key='denied', raw_text='synthetic')
        for i, name in enumerate(('undeclared', 'ungranted', 'source', 'identity', 'trust')):
            with self.subTest(auth=name):
                params = {**normal, **({'source': 'other'} if name == 'source' else
                          {'plugin_id': 'granted'} if name == 'identity' else {'trust': 'owner'} if name == 'trust' else {})}
                before = len(self.events())
                self.denied_packet(name, 4000 + i, **params)
                self.assertEqual(len(self.events()), before, '产品缺陷: 插件越权入账; core/plugin_host/host.py:274')
        self.kick('panel', emits=[dict(id=4100, method='panel.update', params={'id': 'foreign', 'kind': 'list', 'slot': 'right', 'title': 'foreign', 'data': {'items': []}})])
        self.wait(lambda: any(x['event'] == 'err' and x['id'] == 4100 for x in self.m3('f1', action='audit', id='panel')['items']), '拒绝未声明面板')
        foreign = self.control('foreign_content_ref')['body_ref']
        for pid, method, params in [('foreign', 'content.get', {'raw_ref': foreign}),
                                     ('decision', 'decision.answer', {'id': 'foreign', 'answer': 'approve'})]:
            with self.subTest(reverse=method):
                self.kick(pid, emits=[dict(id=4150, method=method, params=params)])
                self.stopped(pid)
        self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM decisions WHERE answer IS NOT NULL;'), [{'n': 0}])
        self.assertTrue(self.emit('allowed', 'allowed', pid='granted')['accepted'])
        info = self.http('GET', '/v1/plugins/granted')
        self.http('PATCH', '/v1/plugins/granted', {'enabled': True, 'grants': ['tasks.project']}, 409,
                  {'If-Match': '"%d"' % info['revision']})
        old_pid = self.status('granted')['pid']
        self.http('PATCH', '/v1/plugins/granted', {'enabled': True, 'grants': []}, 200,
                  {'If-Match': '"%d"' % info['revision']})
        self.assertEqual(self.status('granted')['pid'], old_pid)
        self.denied_packet('granted', 4200, **normal)
        self.control('restart_service')
        self.assertEqual(self.sql("SELECT permission FROM grants WHERE plugin_id='granted';"), [])
        self.m3('f1', action='discover')
        restarted = self.m3('f1', action='start', id='granted')['status']
        self.assertEqual(restarted['state'], 'running')
        self.assertNotEqual(restarted['pid'], old_pid)
        before = self.events()
        self.packet('granted', 4250, **{**normal, 'dedupe_key': 'revoked-after-restart'})
        denied = self.wait(lambda: next((x for x in self.m3('f1', action='audit', id='granted')['items']
                          if x['pid'] == restarted['pid'] and x['id'] == 4250 and x['event'] in ('ok', 'err')),
                          None), '重启后撤权请求回执')
        self.assertEqual(denied['event'], 'err', '产品缺陷: 重启后撤权未阻止新请求')
        self.assertFalse(denied['accepted'])
        self.assertEqual(self.events(), before, '产品缺陷: 重启后撤权请求仍入账')
        audit = self.m3('f1', action='audit', id='granted')['items']
        self.assertFalse(any(x['pid'] == restarted['pid'] and x['id'] == 4200 and x['event'] == 'tx'
                             for x in audit), '合成插件重启后重放旧请求 4200')
        info = self.http('GET', '/v1/plugins/granted')
        self.http('PATCH', '/v1/plugins/granted', {'enabled': False, 'grants': []}, 200, {'If-Match': '"%d"' % info['revision']})
        self.assertNotEqual(self.status('granted')['state'], 'running')
        self.control('restart_service')
        stored = self.sql("SELECT enabled FROM plugins WHERE id='granted';")[0]
        self.assertFalse(stored['enabled'])
        self.assertEqual(self.sql("SELECT permission FROM grants WHERE plugin_id='granted';"), [])
