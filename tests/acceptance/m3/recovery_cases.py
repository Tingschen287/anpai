"""Crash, offline upstream and independent-client acceptance matrices."""
import ast
import http.client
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

    def crash_receipt(self, body, key, boundary):
        self.control('fault', scenario='exit_at_' + boundary)
        try:
            status, value = self.raw('POST', '/v1/events', body, key=key)
        except (OSError, http.client.HTTPException) as error:
            receipt = {'acknowledged': False, 'transport': type(error).__name__}
        else:
            self.assertEqual(status, 201, '产品缺陷: 崩溃请求收到错误回执')
            self.assertEqual(value['dedupe_key'], body['dedupe_key'])
            receipt = {'acknowledged': True, 'event': value}
        path = self.root / 'data/run/test/m3/boundary.json'
        self.wait(lambda: path.exists() and json.loads(path.read_text())['boundary'] == boundary,
                  '产品缺陷: 崩溃挂点未命中 ' + boundary)
        saved = json.loads((path.parent / 'durable-snapshot.json').read_text())
        self.assertEqual(saved['boundary'], boundary)
        self.control('launch_service')
        return receipt, saved

    def assert_durable(self, saved):
        # Read ONLY before any replay. Recovery may advance pending work, but must
        # preserve every committed value and every already linked draft verbatim.
        current = {e['id']: e for e in self.events()}
        for row in saved['tables']['events']:
            self.assertIn(row['id'], current, '产品缺陷: 重投前已提交事件丢失')
            actual = current[row['id']]
            for key in ('id', 'source', 'sender_id', 'dedupe_key', 'received_at', 'trust', 'raw_ref', 'triage', 'route'):
                expected = json.loads(row[key]) if key in ('raw_ref', 'triage') and row[key] else row[key]
                if expected is not None:
                    self.assertEqual(actual[key], expected, '产品缺陷: 重投前已提交字段丢失/改变 ' + key)
        actions = self.sql('SELECT * FROM action_invocations ORDER BY rowid;')
        for row in saved['tables']['action_invocations']:
            self.assertIn(row, actions, '产品缺陷: 重投前草稿丢失或改变')
        links = self.sql('SELECT * FROM event_links ORDER BY rowid;')
        for row in saved['tables']['event_links']:
            self.assertIn(row, links, '产品缺陷: 重投前已提交关联丢失')
        for path, digest in saved['content'].items():
            file = self.root / 'data' / path
            self.assertTrue(file.is_file(), '产品缺陷: 重投前原文/草稿文件丢失')
            self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), digest,
                             '产品缺陷: 重投前原文/草稿内容改变')

    def test_04_commit_boundary_recovery(self):
        self.recovery_config()
        self.__class__.recovery_evidence = []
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
                # Every crash must preserve a previously acknowledged, fully
                # processed event AND exactly one nonempty draft, not an empty all().
                confirmed, _ = self.post_event('confirmed', 'acknowledged-' + boundary)
                self.wait(lambda: len(self.http('GET', '/v1/action-invocations?event_id=' + confirmed['id'])['items']) == 1,
                          '已回执事件草稿完成')
                confirmed = next(e for e in self.events() if e['id'] == confirmed['id'])
                confirmed_actions = self.http('GET', '/v1/action-invocations?event_id=' + confirmed['id'])['items']
                self.assertEqual(len(confirmed_actions), 1)
                self.assertIn(boundary, boundaries, '未实现入口: 产品提交边界 ' + boundary)
                body = dict(source='S', sender_id='U', dedupe_key=boundary, raw_ref=self.content('crash-' + boundary))
                receipt, saved = self.crash_receipt(body, boundary, boundary)
                self.assert_durable(saved)
                self.assertEqual(next(e for e in self.events() if e['id'] == confirmed['id']), confirmed,
                                 '产品缺陷: 重投前已回执事件/分诊/路由/关联不一致')
                self.assertEqual(self.http('GET', '/v1/action-invocations?event_id=' + confirmed['id'])['items'],
                                 confirmed_actions, '产品缺陷: 重投前已回执草稿不一致')
                target = [e for e in self.events() if e['dedupe_key'] == boundary]
                durable_target = [r for r in saved['tables']['events'] if r['dedupe_key'] == boundary]
                if receipt['acknowledged']:
                    self.assertEqual(len(durable_target), 1, '产品缺陷: 已回执但事件未提交')
                    self.assertEqual(len(target), 1, '产品缺陷: 重投前已回执事件消失')
                    self.assertEqual(target[0]['id'], receipt['event']['id'])
                elif not durable_target:
                    self.assertEqual(target, [], '产品缺陷: 未回执且未提交的请求被显示成成功')
                else:
                    self.assertEqual(len(target), 1)
                    self.assertEqual(target[0]['id'], durable_target[0]['id'])
                    if boundary == 'intake_delivery_before':
                        self.assertEqual(target[0]['processing']['status'], 'failed',
                                         '产品缺陷: 未确认投递被显示成成功')
                        self.assertEqual(self.http('GET', '/v1/action-invocations?event_id=' + target[0]['id'])['items'], [])
                if boundary == 'draft_committed':
                    self.assertEqual(len([r for r in saved['tables']['event_links']
                                          if r['event_id'] == target[0]['id'] and r['action_id']]), 1,
                                     '产品缺陷: 草稿提交边界没有恰好一份草稿')
                    self.assertEqual(len(self.http('GET', '/v1/action-invocations?event_id=' + target[0]['id'])['items']), 1)
                self.__class__.recovery_evidence.append({'boundary': boundary, 'receipt': receipt,
                    'durable_target_count': len(durable_target), 'pre_replay_target_count': len(target)})
                # Only unacknowledged requests may now be resubmitted.
                if not receipt['acknowledged']:
                    self.http('POST', '/v1/events', body, 201, key=boundary)
                self.control('wait_recovery_cycle')
                self.control('wait_recovery_cycle')
                self.assertEqual(sum(e['dedupe_key'] == boundary for e in self.events()), 1,
                                 '产品缺陷: 崩溃重投增加事件')
                actions = self.sql('SELECT event_id,count(*) AS n FROM event_links WHERE action_id IS NOT NULL GROUP BY event_id;')
                self.assertTrue(actions, '产品缺陷: 已回执草稿全部丢失')
                self.assertTrue(all(a['n'] == 1 for a in actions), '产品缺陷: 重启增加草稿')
                target_id = next(e['id'] for e in self.events() if e['dedupe_key'] == boundary)
                target_actions = self.http('GET', '/v1/action-invocations?event_id=' + target_id)['items']
                if boundary == 'intake_delivery_before':
                    self.assertEqual(target_actions, [], '产品缺陷: 未确认投递伪造成功草稿')
                elif boundary == 'intake_delivery_saved':
                    persisted_success = any(t['state'] == 'succeeded' for t in saved['tables']['session_turns']
                        if t['session_id'] in {l['session_id'] for l in saved['tables']['event_links']
                                              if l['event_id'] == target_id})
                    self.assertEqual(len(target_actions), int(persisted_success),
                                     '产品缺陷: 崩溃未知轮次伪成功或已完成草稿丢失')
                else:
                    self.assertEqual(len(target_actions), 1, '产品缺陷: 应有草稿未恰好保存一份')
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
            self.assertEqual(next(e for e in self.events() if e['id'] == event['id'])['raw_ref'], event['raw_ref'])
            self.assertEqual(self.http('GET', '/v1/action-invocations?event_id=' + event['id'])['items'], [])
            self.http('POST', '/v1/events', body, 201)
            self.control('wait_recovery_cycle')
            self.control('wait_recovery_cycle')
            turns = self.sql('SELECT state FROM session_turns;')
            self.assertEqual(turns, [{'state': 'unknown'}], '产品缺陷: 崩溃未知轮次被重放或消失')
            self.assertEqual(self.m3('wake')['external_starts'], [], '产品缺陷: 重启自动重放 unknown')
            self.check_references()

    def test_10_dingtalk_offline(self):
        # Source-level boundary plus a hook in every actual plugin process below.
        for path in (ROOT / 'core').rglob('*.py'):
            if 'testing' in path.relative_to(ROOT / 'core').parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                names = ([n.name for n in node.names] if isinstance(node, ast.Import) else
                         [node.module or ''] if isinstance(node, ast.ImportFrom) else [])
                if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
                    name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                    if name in ('__import__', 'import_module') and node.args and isinstance(node.args[0], ast.Constant):
                        names += [str(node.args[0].value)]
                self.assertFalse(any(n == 'plugins' or n.startswith('plugins.') or 'dingtalk' in n for n in names),
                                 '产品缺陷: 核心引用钉钉/插件实现 ' + str(path.relative_to(ROOT)))
        for path in (ROOT / 'plugins/dingtalk').glob('*.py'):
            for node in ast.walk(ast.parse(path.read_text())):
                names = ([n.name for n in node.names] if isinstance(node, ast.Import) else
                         [node.module or ''] if isinstance(node, ast.ImportFrom) else [])
                self.assertFalse(any(n.split('.')[0] in ('sqlite3', '_sqlite3') for n in names),
                                 '产品缺陷: 钉钉插件引用 SQLite')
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
        audit = [json.loads(line) for line in (self.root / 'data/run/test/m3/plugin-audit.jsonl').read_text().splitlines()]
        self.assertGreaterEqual(len({r['pid'] for r in audit if r['kind'] == 'active'}), 3,
                                '插件进程 SQLite 观测未在每次启动安装')
        self.assertEqual([r for r in audit if r['kind'] != 'active'], [],
                         '产品缺陷: 插件进程打开 SQLite 或写入账本')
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
        logs = self.m3('f1', action='observe', id='secrets')['logs']
        self.assertTrue(logs, '插件日志缓冲扫描必须非空')
        self.assertFalse(any(s in json.dumps(logs) for s in (secret, known, 'sample-secret')),
                         '产品缺陷: 插件 host.logs 泄露凭据')
        audits = list((self.root / 'data/run/test').rglob('*audit*.jsonl'))
        self.assertTrue(audits, '审计文件扫描必须非空')
        paths = [*audits, self.root / 'calls.jsonl', self.root / 'service.log', * (self.root / 'data/content').rglob('*.txt'),
                 * (self.root / 'data').glob('ledger.sqlite3*')]
        for path in paths:
            if not path.exists() and path.name == 'calls.jsonl':
                continue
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
        # Feed damaged data to the projection first. Detect the actual gap,
        # stop advancing the cursor, fetch from that cursor, then resume/dedupe.
        damaged = packets[:1] + packets[2:]
        seen, cursor, gap = set(), snap['high_watermark'], None
        def apply(item):
            nonlocal cursor
            if item['seq'] in seen:
                return True
            if item['seq'] != cursor + 1:
                return False
            seen.add(item['seq'])
            cursor = item['seq']
            if item['type'] == 'event.received':
                projection[item['data']['id']] = item['data']
            return True
        for item in damaged:
            if not apply(item):
                gap = cursor
                break
        self.assertIsNotNone(gap, '缺包没有进入投影的游标检测')
        self.assertNotEqual(seen, {p['seq'] for p in packets})
        after = gap
        while True:
            page = self.http('GET', f'/v1/stream/events?after={after}&limit=2&epoch={snap["epoch"]}')
            for item in page['items']:
                self.assertTrue(apply(item), '产品缺陷: 缺包补拉仍不连续')
            if page['next_after'] is None:
                break
            after = page['next_after']
        for item in damaged + packets:  # duplicates really re-enter the projection
            self.assertTrue(apply(item))
        self.assertEqual(seen, {p['seq'] for p in packets})
        self.assertEqual(projection, {e['id']: e for e in self.events()}, '产品缺陷: 缺包恢复投影与 HTTP 不一致')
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
