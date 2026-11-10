"""M3 numbered end-to-end review. Partial coverage never earns PASS."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import random

from support import Case, uid
from protocol_cases import ProtocolCases
from wake_cases import WakeCases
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
        bot = self.bot()
        body = {k: v for k, v in bot.items() if k not in ('id', 'version')}
        body['listen']['rules'].append({'match': {'source': 'T'}, 'route': 'list'})
        self.http('PUT', '/v1/bots/' + bot['id'], body, 200, {'If-Match': '"1"'})
        self.triage()
        jobs = [(str(n), 'mark-' + uid()) for n in range(50)]
        requests = jobs * 3
        random.Random(3).shuffle(requests)
        def push(pair):
            key, marker = pair
            return self.http('POST', '/v1/events', dict(source='ST'[int(key)%2], sender_id='U'+key,
                             dedupe_key=key, raw_ref=self.content(marker)), 201)
        # Independent HTTP connections; all exceptions propagate through map.
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(push, requests))
        events = self.events()
        self.assertEqual(len(events), 50)
        for key, marker in jobs:
            event = next(e for e in events if e['dedupe_key'] == key)
            self.assertEqual(event['sender_id'], 'U'+key)
            self.assertEqual(event['source'], 'ST'[int(key)%2])
            if (self.root / 'data' / event['raw_ref']['path']).read_text() != marker:
                self.fail('并发事件原文串线')
        self.plugin([{'id': 'p1'}, {'id': 'p2'}])
        self.enable('p1')
        self.enable('p2')
        def plugin_batch(pid, parity):
            items = [dict(id=3000+n, source='ST'[n%2], sender_id='U'+key, dedupe_key=key, raw_text=marker)
                     for n, (key, marker) in enumerate(jobs) if n % 2 == parity]
            for offset in range(0, len(items), 8):
                self.m3('f1', action='kick', id=pid, patch={'emits': items[offset:offset+8]})
                expected = min(offset+8, len(items))
                self.wait(lambda: sum(x['event'] == 'ok' for x in self.m3('f1', action='audit', id=pid)['items']) == expected, '插件批量回执')
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = [pool.submit(plugin_batch, 'p1', 0), pool.submit(plugin_batch, 'p2', 1)]
            results += [pool.submit(push, pair) for pair in jobs]
            for result in results:
                result.result()
        self.post_event('late-1900', 'created=1900 late arrival')
        self.wait(lambda: all(e['route'] == 'list' for e in self.events()), '所有事件路由完成')
        self.assertEqual(len(self.events()), 51)
        for event in self.events():
            self.assertEqual(self.m3('f2', action='record', event_id=event['id'])['attempts'], 1)
        self.assertEqual(self.http('GET', '/v1/action-invocations')['items'], [])

    def test_05_rules_and_failed_triage(self):
        # 待 owner 确认：只用 source/sender_id/text_contains AND、数组首条命中。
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
                self.m3('f2', action='process', event_id=item['id'], bot_id=bot['id'], retry=True)
                self.assertEqual(next(e for e in self.events() if e['id'] == item['id'])['route'], 'list')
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
            self.assertEqual(self.wait(lambda: next((e for e in self.events() if e['id'] == item['id'] and e['route']), None), 'AND/首条/未命中')['route'], expected)
        item = dict(source='S', sender_id='V', dedupe_key='different-sender', raw_ref=self.content('first'))
        item = self.http('POST', '/v1/events', item, 201)
        self.assertEqual(self.wait(lambda: next((e for e in self.events() if e['id'] == item['id'] and e['route']), None), 'sender AND')['route'], 'escalate')
        self.busy_queue()

    def test_19_one_app(self):
        self.fail('window guard failed')

    def test_20_external_rendering(self):
        self.fail('window guard failed')
