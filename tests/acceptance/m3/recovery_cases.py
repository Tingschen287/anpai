"""Crash, offline upstream and independent-client acceptance matrices."""
import hashlib
import json
import shutil
import socket
import struct
import time
from pathlib import Path
from support import ROOT, Stream, uid

LIMITS = {'bot': {'tokens': 10000, 'runs': 1000}, 'source': {'wakeups': 1000},
          'thread': {'turns': 1000, 'hops': 8}, 'global': {'tokens': 10000, 'runs': 1000, 'wakeups': 1000}}


class RecoveryCases:
    def recovery_config(self, limits=None):
        path = self.root / 'test-config.json'
        cfg = json.loads(path.read_text())
        cfg['m3'] = {'limits': limits or LIMITS, 'triage': {'mode': 'fixed', 'result': {
            'category': 'note', 'urgency': 'normal', 'summary': 'synthetic'}}}
        path.write_text(json.dumps(cfg))
        self.control('restart_service')

    def check_references(self):
        self.assertEqual(self.sql('PRAGMA integrity_check;'), [{'integrity_check': 'ok'}])
        self.assertEqual(self.sql('PRAGMA foreign_key_check;'), [])
        refs = [e['raw_ref'] for e in self.events()]
        refs += [a['output_ref'] for a in self.http('GET', '/v1/action-invocations')['items'] if a['output_ref']]
        for ref in refs:
            path = self.root / 'data' / ref['path']
            self.assertTrue(path.is_file(), '产品缺陷: 已确认事件或草稿引用悬空')
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), ref['sha256'],
                             '产品缺陷: 已确认素材哈希错误')

    def test_04_commit_boundary_recovery(self):
        self.recovery_config()
        boundaries = self.m3('hooks')['boundaries']
        for boundary in ('intake_raw_before', 'intake_raw_saved', 'intake_event_before', 'intake_event_saved',
                         'intake_triage_saved', 'intake_route_saved', 'intake_delivery_before',
                         'intake_delivery_saved', 'quota_before_commit', 'quota_committed', 'draft_committed'):
            with self.subTest(boundary=boundary):
                if boundary != 'intake_raw_before':
                    self.doCleanups()
                    self.setUp()
                    self.recovery_config()
                bot = self.bot('wake')
                definition = {k: v for k,v in bot.items() if k not in ('id', 'version')}
                definition['listen']['rules'][0]['match']['source'] = boundary
                self.http('PUT', '/v1/bots/' + bot['id'], definition, 200, {'If-Match': '"1"'})
                self.assertIn(boundary, boundaries, '未实现入口: 产品提交边界 ' + boundary)
                body = dict(source=boundary, sender_id='U', dedupe_key=boundary, raw_ref=self.content('crash-' + boundary))
                self.control('fault', scenario='exit_at_' + boundary)
                try:
                    self.raw('POST', '/v1/events', body, key=boundary)
                except OSError:
                    pass
                def hit():
                    path = self.root / 'data/run/test/m3/boundary.json'
                    return path.exists() and json.loads(path.read_text())['boundary'] == boundary
                self.wait(hit, '产品缺陷: 崩溃挂点未命中 ' + boundary)
                self.control('launch_service')
                self.http('POST', '/v1/events', body, 201, key=boundary)
                self.control('wait_recovery_cycle')
                self.control('wait_recovery_cycle')
                self.assertEqual(sum(e['dedupe_key'] == boundary for e in self.events()), 1,
                                 '产品缺陷: 崩溃重投增加事件')
                actions = self.sql('SELECT event_id,count(*) AS n FROM event_links WHERE action_id IS NOT NULL GROUP BY event_id;')
                self.assertTrue(all(a['n'] == 1 for a in actions), '产品缺陷: 重启增加草稿')
                before = self.sql("SELECT id FROM session_turns WHERE state='unknown';")
                self.control('wait_recovery_cycle')
                self.control('wait_recovery_cycle')
                self.assertEqual(before, self.sql("SELECT id FROM session_turns WHERE state='unknown';"),
                                 '产品缺陷: unknown 被自动重放')
                self.check_references()

        with self.subTest(unknown='no replay'):
            self.doCleanups()
            self.setUp()
            self.bot('wake')
            self.recovery_config()
            self.m3('wake', action='hold')
            event, body = self.post_event('unknown', 'unknown-mark')
            self.wait(lambda: self.m3('wake')['external_inputs'], '外部真实轮次已开始')
            self.control('crash_service')
            self.control('launch_service')
            self.http('POST', '/v1/events', body, 201)
            self.control('wait_recovery_cycle')
            self.control('wait_recovery_cycle')
            turns = self.sql('SELECT state FROM session_turns;')
            self.assertEqual(turns, [{'state': 'unknown'}], '产品缺陷: 崩溃未知轮次被重放或消失')
            self.assertEqual(self.m3('wake')['external_starts'], [], '产品缺陷: 重启自动重放 unknown')
            self.check_references()

    def test_10_dingtalk_offline(self):
        bot = self.bot()
        definition = {k: v for k,v in bot.items() if k not in ('id', 'version')}
        definition['listen']['rules'][0]['match']['source'] = 'dingtalk'
        self.http('PUT', '/v1/bots/' + bot['id'], definition, 200, {'If-Match': '"1"'})
        self.recovery_config()
        self.m3('f5', id='dingtalk', action='install')
        one = {'message_id': 'ding1', 'sender_id': 'U', 'text': 'password=synthetic-secret 中文'}
        self.m3('f5', id='dingtalk', action='lose_ack')
        self.m3('f5', id='dingtalk', action='push', message=one)
        self.enable('dingtalk')
        self.wait(lambda: (self.root / 'data/run/test/m3/lost-ack.json').exists(), '持久化后丢确认')
        self.assertIsNone(self.m3('f5', id='dingtalk', action='cursor')['cursor'],
                          '产品缺陷: 未确认钉钉消息提前推进游标')
        self.wait(lambda: self.m3('f1', action='status', id='dingtalk')['status']['state'] != 'running', '断连')
        self.control('restart_service')
        self.m3('recovery', action='reconnect', id='dingtalk')
        self.wait(lambda: self.m3('f5', id='dingtalk', action='cursor')['cursor'], '重投确认后推进游标')
        self.m3('f5', id='dingtalk', action='disconnect')
        self.m3('f5', id='dingtalk', action='catchup', messages=[one, {'message_id': 'ding2', 'sender_id': 'U', 'text': 'second'}])
        # Explicit restart obeys the host backoff; service restart retains data/grants.
        self.control('restart_service')
        self.m3('recovery', action='reconnect', id='dingtalk')
        self.wait(lambda: len(self.events()) == 2, '补拉重叠业务去重')
        event = next(e for e in self.events() if e['dedupe_key'] == 'ding1')
        self.assertEqual(event['trust'], 'external')
        self.wait(lambda: next(e for e in self.events() if e['id'] == event['id'])['triage'], '钉钉分诊')
        self.assertEqual(event['route'], 'list')
        text = (self.root / 'data' / event['raw_ref']['path']).read_text()
        self.assertNotIn('synthetic-secret', text, '产品缺陷: 钉钉原文凭据未过滤')
        info = self.http('GET', '/v1/plugins/dingtalk')
        self.http('PATCH', '/v1/plugins/dingtalk', {'enabled': False, 'grants': []}, 200,
                  {'If-Match': '"%d"' % info['revision']})
        self.m3('f5', id='dingtalk', action='push', message={'message_id': 'disabled', 'sender_id': 'U', 'text': 'no'})
        self.control('wait_recovery_cycle')
        self.control('wait_recovery_cycle')
        self.assertEqual(len(self.events()), 2, '产品缺陷: 禁用钉钉仍投递')
        self.check_references()

    def test_16_secret_paths(self):
        self.bot()
        fixtures = json.loads((ROOT / 'contracts/security.fixtures.json').read_text())
        known, secret = uid(), uid()
        self.m3('recovery', action='secrets', values=[known])
        values = [fixtures['external_text']['input'], 'Bearer ' + secret, 'password=' + secret,
                  'api_key=' + secret, 'configured ' + known]
        self.plugin([{'id': 'secrets', 'behavior': {'split': True}}])
        self.enable('secrets')
        snap = self.http('GET', '/v1/snapshot')
        stream = Stream(self, snap)
        for i, text in enumerate(values):
            self.triage({'category': 'note', 'urgency': 'normal', 'summary': text})
            with self.subTest(channel='HTTP', pattern=i):
                ref = self.content(text)
                value = self.http('GET', '/v1/content/' + ref['sha256'])['text']
                self.assertFalse(any(s in value for s in (secret, known, 'sample-secret')),
                                 '产品缺陷: HTTP 上传凭据未过滤 core/backend/sessions.py:376')
                self.post_event('http-' + str(i), text)
            with self.subTest(channel='plugin/summary', pattern=i):
                self.assertTrue(self.emit('plugin-' + str(i), text, 3000+i, 'secrets')['accepted'])
                event = self.wait(lambda: next((e for e in self.events() if e['dedupe_key'] == 'plugin-' + str(i)
                                              and e['triage']), None), '摘要过滤')
                self.assertFalse(any(s in json.dumps(event) for s in (secret, known, 'sample-secret')),
                                 '产品缺陷: 插件或摘要凭据未过滤')
        for channel in ('stderr', 'stdout'):
            with self.subTest(channel=channel):
                self.m3('f1', action='kick', id='secrets', patch={channel + '_text': '\n'.join(values) + '\n', 'split': True})
                if channel == 'stdout':
                    self.wait(lambda: self.m3('f1', action='status', id='secrets')['status']['state'] != 'running', '坏 stdout 隔离')
        high = self.http('GET', '/v1/snapshot')['high_watermark']
        while True:
            packet = stream.event()
            self.assertFalse(any(s in json.dumps(packet) for s in (secret, known, 'sample-secret')), '产品缺陷: WS泄露凭据')
            if packet['seq'] >= high:
                break
        stream.sock.close()
        for ref, code in ((self.control('foreign_content_ref')['body_ref'], 403),
                          (self.control('symlink_content_ref')['body_ref'], 409)):
            with self.subTest(reference=code):
                self.http('GET', '/v1/content/' + ref['sha256'], expected=code)
                self.http('POST', '/v1/events', dict(source='S', sender_id='U', dedupe_key=uid(), raw_ref=ref), expected=code)
        ref = self.content('owned')
        for changed in ({**ref, 'path': '../outside'}, {**ref, 'sha256': '0' * 64}):
            with self.subTest(reference=changed['sha256'][:4]):
                code, response = self.raw('POST', '/v1/events', dict(source='S', sender_id='U', dedupe_key=uid(), raw_ref=changed))
                self.assertIn(code, (400, 403, 404, 409), '产品缺陷: 错误哈希或越界引用被接受')
                self.assertNotIn(secret, json.dumps(response), '产品缺陷: 错误回显凭据')
        paths = [self.root / 'service.log', * (self.root / 'data/content').rglob('*.txt'),
                 * (self.root / 'data').glob('ledger.sqlite3*')]
        for path in paths:
            with self.subTest(persisted=path.name):
                self.assertFalse(any(s.encode() in path.read_bytes() for s in (secret, known, 'sample-secret')),
                                 '产品缺陷: 凭据原值持久化到 ' + path.name)
        self.check_references()

    def test_17_snapshot_recovery(self):
        self.bot('wake')
        self.recovery_config({**LIMITS, 'global': {'tokens': 10000, 'runs': 1000, 'wakeups': 1}})
        self.m3('f2', action='pause', paused=True)
        snap = self.http('GET', '/v1/snapshot')
        stream = Stream(self, snap)
        event, _ = self.post_event('offline', 'offline-mark')
        stream.until('event.received', lambda e: e['data']['id'] == event['id'])
        stream.sock.close()
        self.m3('f2', action='pause', paused=False)
        self.wait(lambda: self.http('GET', '/v1/action-invocations')['items'], '断线期间草稿')
        self.post_event('trip', 'trip')
        self.wait(lambda: any(r['tripped'] for r in self.http('GET', '/v1/limits')['items']), '断线期间熔断')
        projection, after, packets = {}, snap['high_watermark'], []
        while True:
            page = self.http('GET', f'/v1/stream/events?after={after}&limit=2&epoch={snap["epoch"]}')
            packets.extend(page['items'])
            if page['next_after'] is None:
                break
            after = page['next_after']
        # Recover a deliberate missing packet by replaying the real page, then ignore duplicates.
        damaged = packets[:1] + packets[2:]  # Inject one cursor gap.
        self.assertTrue(any(b['seq'] != a['seq'] + 1 for a,b in zip(damaged, damaged[1:])))
        seen = set()
        for item in packets + packets:
            if item['seq'] in seen:
                continue
            seen.add(item['seq'])
            if item['type'] == 'event.received':
                projection[item['data']['id']] = item['data']
        self.assertEqual(projection, {e['id']: e for e in self.events()}, '产品缺陷: 补拉投影与 HTTP 不一致')
        self.assertTrue(any(e['type'] == 'limit.tripped' for e in packets), '产品缺陷: 熔断缺 WS 通知')
        self.control('restart_service')
        self.assertEqual(self.http('GET', '/v1/snapshot')['epoch'], snap['epoch'])
        with self.subTest(slow_consumer='4408'):
            bot = self.http('GET', '/v1/bots')['items'][0]
            definition = {k: v for k,v in bot.items() if k not in ('id', 'version')}
            definition['listen']['rules'][0]['route'] = 'list'
            self.http('PUT', '/v1/bots/' + bot['id'], definition, 200, {'If-Match': '"%d"' % bot['version']})
            slow = Stream(self, self.http('GET', '/v1/snapshot'))
            slow.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            self.triage({'category': 'note', 'urgency': 'normal', 'summary': 'x' * 800000})
            for n in range(3):
                self.post_event('slow-' + str(n), 'slow')
            self.wait(lambda: all(e['triage'] for e in self.events()), '大事件已持久化')
            time.sleep(3)  # Do not read for longer than both transport deadlines.
            slow.sock.settimeout(5)
            try:
                while True:
                    _, size = slow.exact(2)
                    size &= 127
                    if size >= 126:
                        size = struct.unpack('!H' if size == 126 else '!Q', slow.exact(2 if size == 126 else 8))[0]
                    body = slow.exact(size)
                    if len(body) == 2 and struct.unpack('!H', body)[0] == 4408:
                        break
            except (AssertionError, OSError):
                self.fail('产品缺陷: 慢消费者在4408关闭帧之前被截断/断开；core/api/websocket.py:125')
            finally:
                slow.sock.close()
        backup = Path(self.m3('recovery', action='backup')['path'])
        self.control('quit_service')
        shutil.copyfile(backup, self.cfg['db'])
        (self.root / 'data/ledger.epoch').unlink()
        self.control('launch_service')
        restored = self.http('GET', '/v1/snapshot')
        self.assertNotEqual(restored['epoch'], snap['epoch'], '产品缺陷: 恢复备份仍接受旧 epoch')
        self.http('GET', f'/v1/stream/events?after=0&epoch={snap["epoch"]}', expected=410)
        self.assertEqual(restored['objects']['events'], self.events())
        self.check_references()
        self.fail('未实现入口: Store 无流留存裁剪操作，无法经产品入口制造同 epoch 过期游标；core/store/sqlite.py:1121')

    def test_18_independent_client(self):
        self.bot()
        self.triage()
        for n in range(3):
            self.post_event(str(n), 'client-' + str(n))
        self.wait(lambda: all(e['triage'] for e in self.events()), '客户端可读分诊')
        first = self.http('GET', '/v1/events?limit=1')
        second = self.http('GET', '/v1/events?limit=1&after=' + str(first['next_after']))
        self.assertNotEqual(first['items'][0]['id'], second['items'][0]['id'])
        for event in self.events():
            value = self.http('GET', '/v1/content/' + event['raw_ref']['sha256'])['text']
            self.assertEqual(hashlib.sha256(value.encode()).hexdigest(), event['raw_ref']['sha256'])
            self.assertEqual(event['route'], 'list')
        snap = self.http('GET', '/v1/snapshot')
        paths = ['events', 'plugins', 'actions', 'action-invocations', 'limits',
                 'content/' + first['items'][0]['raw_ref']['sha256']]
        for path in paths:
            self.http('GET', '/v1/' + path)
            for header in ({'Authorization': ''}, {'Host': 'evil.invalid'}, {'Origin': 'http://evil.invalid'},
                           {'X-Anpai-Session': 'invalid'}):
                with self.subTest(path=path, header=next(iter(header))):
                    code, _ = self.raw('GET', '/v1/' + path, headers=header)
                    self.assertEqual(code, 401 if 'Authorization' in header else 403,
                                     '产品缺陷: 普通客户端权限拒绝错误')
        for header in ({'Authorization': ''}, {'Host': 'evil.invalid'}, {'Origin': 'http://evil.invalid'},
                       {'X-Anpai-Session': 'invalid'}):
            with self.subTest(websocket=next(iter(header))):
                Stream(self, snap, headers=header, expected=401 if 'Authorization' in header else 403).sock.close()
        foreign = self.control('foreign_content_ref')['body_ref']
        self.http('GET', '/v1/content/' + foreign['sha256'], expected=403)
