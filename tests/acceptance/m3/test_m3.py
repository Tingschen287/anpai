"""M3 numbered end-to-end review. Partial coverage never earns PASS."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import random
import threading

from support import Case, uid
from protocol_cases import ProtocolCases
from wake_cases import FULL, WakeCases
from recovery_cases import RecoveryCases


class M3Acceptance(ProtocolCases, WakeCases, RecoveryCases, Case):
    def test_01_saved_before_triage(self):
        self.bot()
        self.triage()
        self.m3('f2', action='pause', paused=True)
        self.plugin()
        self.enable()
        marker = uid()
        ack = self.emit('one', marker)
        self.assertTrue(ack['accepted'])
        event = self.events()[0]
        self.assertEqual(event['trust'], 'external')
        self.assertIsNone(event['triage'])
        rows = self.sql('SELECT id,raw_ref FROM events;')
        self.assertEqual([r['id'] for r in rows], [event['id']])
        ref = event['raw_ref']
        raw = (self.root / 'data' / ref['path']).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), ref['sha256'])
        if marker not in raw.decode():
            self.fail('事件原文标记不匹配')
        self.http('GET', '/v1/content/' + ref['sha256'])
        self.m3('f2', action='pause', paused=False)
        event = self.wait(lambda: next((e for e in self.events() if e['route'] == 'list'), None), '分诊及路由')
        self.assertEqual(set(event['triage']), {'category', 'urgency', 'summary'})
        self.assertEqual(event['processing']['stage'], 'routed')
        self.assertEqual(self.sql('SELECT route FROM events;'), [{'route': 'list'}])

    def test_02_business_and_http_dedupe(self):
        self.bot()
        self.triage()
        self.plugin()
        self.enable()
        self.assertTrue(self.emit('same', 'original')['accepted'])
        original = self.events()[0]
        self.assertTrue(self.emit('same', 'original', 2001)['accepted'])
        with self.subTest(scenario='RPC business conflict'):
            rejected = self.emit('same', 'changed', 2002)
            self.assertEqual(rejected['code'], -32602)
            self.assertTrue(rejected['conflict'])
        first, body = self.post_event('http', 'http-original', idem='replay')
        self.assertEqual(self.http('POST', '/v1/events', body, 201, key='replay'), first)
        self.assertEqual(self.http('POST', '/v1/events', body, 201)['id'], first['id'])
        changed = {**body, 'raw_ref': self.content('changed')}
        self.assertEqual(self.http('POST', '/v1/events', changed, 409, key='replay')['error']['code'], 'IDEMPOTENCY_CONFLICT')
        self.assertEqual(self.http('POST', '/v1/events', changed, 409)['error']['code'], 'CONFLICT')
        self.post_event('http', 'independent', source='T')
        self.assertEqual(len(self.events()), 3)
        self.assertEqual(next(e for e in self.events() if e['id'] == original['id'])['raw_ref'], original['raw_ref'])
        self.assertEqual(self.http('GET', '/v1/action-invocations')['items'], [])
        self.assertEqual(self.m3('f2', action='record', event_id=original['id'])['attempts'], 1)

    def test_03_concurrent_sources(self):
        bot = self.wake_setup()
        body = {k: v for k, v in bot.items() if k not in ('id', 'version')}
        body['listen']['rules'].append({'match': {'source': 'T'}, 'route': 'wake'})
        self.http('PUT', '/v1/bots/' + bot['id'], body, 200, {'If-Match': '"1"'})
        jobs = [(str(n), 'mark-' + uid()) for n in range(50)]
        bodies = {key: dict(source='ST'[int(key)%2], sender_id='U'+key,
                           dedupe_key=key, raw_ref=self.content(marker)) for key, marker in jobs}
        self.plugin([{'id': 'p1'}, {'id': 'p2'}])
        self.enable('p1')
        self.enable('p2')
        # Three producers cross the same barrier before any event is submitted.
        # Plugin batches stay below the protocol's 16 in-flight requests.
        start = threading.Barrier(3)
        def push(pair):
            return self.http('POST', '/v1/events', bodies[pair[0]], 201)
        def http_wave():
            requests = jobs * 3
            random.Random(3).shuffle(requests)
            start.wait(timeout=10)
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(push, requests))
        def plugin_wave(pid, parity):
            items = [dict(id=3000+n, source='ST'[n%2], sender_id='U'+key,
                          dedupe_key=key, raw_text=marker)
                     for n, (key, marker) in enumerate(jobs) if n % 2 == parity]
            start.wait(timeout=10)
            for offset in range(0, len(items), 8):
                self.m3('f1', action='kick', id=pid, patch={'emits': items[offset:offset+8]})
                expected = min(offset+8, len(items))
                self.wait(lambda: sum(x['event'] == 'ok' and x['accepted'] for x in
                          self.m3('f1', action='audit', id=pid)['items']) == expected, '插件批量回执')
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = [pool.submit(http_wave), pool.submit(plugin_wave, 'p1', 0),
                       pool.submit(plugin_wave, 'p2', 1)]
            for result in results:
                result.result()
        self.wait(lambda: len(self.http('GET', '/v1/action-invocations')['items']) == 50,
                  '每条并发事件恰好生成一份草稿')
        events = self.events()
        self.assertEqual(len(events), 50)
        for key, marker in jobs:
            event = next(e for e in events if e['dedupe_key'] == key)
            self.assertEqual(event['sender_id'], 'U'+key)
            self.assertEqual(event['source'], 'ST'[int(key)%2])
            self.assertEqual(event['route'], 'wake')
            self.assertEqual((self.root / 'data' / event['raw_ref']['path']).read_text(), marker,
                             '产品缺陷: 并发事件原文串线')
            self.assertEqual(self.m3('f2', action='record', event_id=event['id'])['attempts'], 1)
        original = next(e for e in events if e['dedupe_key'] == '0')
        self.assertEqual(self.http('POST', '/v1/events', bodies['0'], 201)['id'], original['id'])
        late = {**bodies['0'], 'raw_ref': self.content('created=1900 late arrival')}
        self.http('POST', '/v1/events', late, 409)
        self.control('wait_recovery_cycle')
        self.control('wait_recovery_cycle')
        self.assertEqual(next(e for e in self.events() if e['id'] == original['id']), original,
                         '产品缺陷: 迟到旧键覆盖已有事件')
        observed = self.observe()
        self.assertEqual(len(observed['external_starts']), 50, '产品缺陷: 并发重投重复叫醒')
        self.assertEqual({e['event_id'] for e in observed['external_inputs']}, {e['id'] for e in events})
        self.assertEqual(len(self.http('GET', '/v1/action-invocations')['items']), 50,
                         '产品缺陷: 并发或迟到重投重复草稿')

    def test_05_rules_and_failed_triage(self):
        # 待 owner 确认：只用 source/sender_id/text_contains AND、数组首条命中。
        self.observe()
        self.m3('f4', limits=FULL)
        bot = self.bot()
        self.triage({'category': 'note', 'urgency': 'normal', 'summary': 'synthetic'})
        event, _ = self.post_event('list', 'hello')
        self.wait(lambda: any(e['id'] == event['id'] and e['route'] == 'list' for e in self.events()), 'list')
        self.m3('f2', action='triage', triage={'mode': 'invalid', 'result': '{bad json'})
        event, _ = self.post_event('bad', 'retain')
        failed = self.wait(lambda: next((e for e in self.events() if e['id'] == event['id'] and
                              e.get('processing', {}).get('status') == 'failed'), None), '分诊失败可见')
        self.assertIsNone(failed['route'])
        self.control('wait_recovery_cycle')
        self.control('wait_recovery_cycle')
        self.assertEqual(self.m3('f2', action='record', event_id=event['id'])['attempts'], 1)
        for value in ({'category': 'x'}, {'category': 'x', 'urgency': 'high', 'summary': 'x', 'command': 'approve'}, None):
            with self.subTest(invalid=value):
                self.m3('f2', action='triage', triage={'mode': 'invalid', 'result': value})
                item, _ = self.post_event(uid(), 'retain')
                self.wait(lambda: next((e for e in self.events() if e['id'] == item['id'] and e['processing']['status'] == 'failed'), None), '非法分诊保留')
                self.triage()
                retry = self.http('POST', '/v1/events/' + item['id'] + '/retry', {}, 200)
                self.assertEqual(retry['id'], item['id'])
                self.assertEqual(retry['processing']['status'], 'pending')
                self.wait(lambda: next((e for e in self.events() if e['id'] == item['id']
                                       and e['route'] == 'list'), None), '窗口 API 请求分诊重试')
        self.m3('f2', action='triage', triage={'mode': 'timeout'}, timeout=.05)
        item, _ = self.post_event('timeout', 'retain')
        self.wait(lambda: next((e for e in self.events() if e['id'] == item['id'] and e['processing']['status'] == 'failed'), None), '分诊超时保留')
        self.triage()
        rules = [{'match': {'source': 'S', 'sender_id': 'U', 'text_contains': 'first'}, 'route': 'ignore'},
                 {'match': {'source': 'S', 'text_contains': 'first'}, 'route': 'escalate'},
                 {'match': {'source': 'S', 'text_contains': 'escalate'}, 'route': 'escalate'}]
        bot = self.http('PUT', '/v1/bots/' + bot['id'], {**{k: v for k, v in bot.items() if k not in ('id', 'version')}, 'listen': {'version': 1, 'rules': rules}}, 200, {'If-Match': '"%d"' % bot['version']})
        for source, text, expected in [('S', 'first', 'ignore'), ('T', 'first', 'list'), ('S', 'other', 'list'), ('S', 'escalate', 'escalate')]:
            item, _ = self.post_event(uid(), text, source=source)
            saved = self.wait(lambda: next((e for e in self.events() if e['id'] == item['id'] and e['route']), None), 'AND/首条/未命中')
            self.assertEqual(saved['route'], expected)
            if expected == 'ignore':
                self.control('wait_recovery_cycle')
                self.assertFalse(any(x['event_id'] == item['id'] for x in self.observe()['external_inputs']),
                                 '产品缺陷: ignore 事件仍然唤醒主管')
                self.assertEqual(self.http('GET', '/v1/action-invocations?event_id=' + item['id'])['items'], [])
            elif expected == 'escalate':
                self.assert_escalation(saved)
        item = dict(source='S', sender_id='V', dedupe_key='different-sender', raw_ref=self.content('first'))
        item = self.http('POST', '/v1/events', item, 201)
        saved = self.wait(lambda: next((e for e in self.events() if e['id'] == item['id'] and e['route']), None), 'sender AND')
        self.assertEqual(saved['route'], 'escalate')
        self.assert_escalation(saved)
        self.assertEqual(self.observe()['external_starts'], [], '产品缺陷: ignore/list/escalate 触发叫醒')
        self.busy_queue()

    def assert_escalation(self, event):
        links = [x['decision_id'] for x in event['links'] if x.get('decision_id')]
        self.assertEqual(len(links), 1, '产品缺陷: escalate 未生成唯一事件关联要你定')
        decisions = self.http('GET', '/v1/decisions')['items']
        decision = next((x for x in decisions if x['id'] == links[0]), None)
        self.assertIsNotNone(decision, '产品缺陷: escalate 决定单不存在')
        self.assertIn(event['id'], decision['context'], '产品缺陷: 要你定未包含来源事件')
        self.assertEqual(decision['state'], 'open')

    def test_19_one_app(self):
        self.fail('window guard failed')

    def test_20_external_rendering(self):
        self.fail('window guard failed')
