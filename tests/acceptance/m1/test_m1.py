"""One executable acceptance case per owner-approved M1 point (01–20)."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import unittest

from support import Case, REAL, ROOT, acceptance, uid

real = unittest.skipUnless(REAL, 'SKIP: 需要真实 Claude Sonnet；设置 ANPAI_M1_REAL_CLAUDE=1（最多 10 次调用）；窗口步骤留给 owner')


class M1Acceptance(Case):
    @acceptance
    def test_01_app_starts_one_service(self):
        self.control('launch_app')
        self.http('GET', '/v1/status')
        self.stream()
        before = self.sql('SELECT id, version FROM bots ORDER BY id;')
        first = self.control('inspect_service')
        self.control('launch_app')
        second = self.control('inspect_service')
        self.assertEqual(len(second['writer_pids']), 1)
        self.assertEqual(first['writer_pids'], second['writer_pids'])
        self.assertEqual(before, self.sql('SELECT id, version FROM bots ORDER BY id;'))

    @acceptance
    def test_02_bot_versions_lock_sessions(self):
        b, data = self.bot()
        s1 = self.http('POST', '/v1/sessions', {'bot_id': b['id'], 'workdir': data['studio']}, 201)
        data['name'] += '-updated'
        b2 = self.http('PUT', '/v1/bots/' + b['id'], data, 200, {'If-Match': f'"{b["version"]}"'})
        self.assertEqual(b2['version'], b['version'] + 1)
        self.assertEqual(b2['name'], data['name'])
        self.http('PUT', '/v1/bots/' + b['id'], data, 409, {'If-Match': f'"{b["version"]}"'})
        s2 = self.http('POST', '/v1/sessions', {'bot_id': b['id'], 'workdir': data['studio']}, 201)
        self.assertNotEqual(s1['id'], s2['id'])
        self.assertEqual((s1['bot_version'], s2['bot_version']), (b['version'], b2['version']))
        self.assertEqual(self.http('GET', '/v1/bots/' + b['id']), b2)
        rows = self.sql('SELECT id,bot_version FROM sessions;')
        self.assertIn({'id': s1['id'], 'bot_version': b['version']}, rows)
        self.assertIn({'id': s2['id'], 'bot_version': b2['version']}, rows)

    @real
    @acceptance
    def test_03_real_stream_and_context(self):
        s = self.session()
        lease, marker = self.lease(s), uid()
        ws = self.stream()
        target = '中文\n第二行🙂 ' + marker
        receipt = self.send(s, lease, '记住标记 ' + marker + '。严格逐字输出以下 JSON 字符串解码后的内容，不要解释：'
                            + json.dumps(target, ensure_ascii=False))
        events = ws.until('session.turn_event', lambda e: e['data']['turn_id'] == receipt['turn']['id'] and e['data']['kind'] in ('done', 'error'))
        self.assertEqual(self.done(s, receipt)['state'], 'succeeded')
        outputs = [e['data'] for e in events if e['type'] == 'session.output' and e['data']['turn_id'] == receipt['turn']['id']]
        self.assertGreaterEqual(len(outputs), 2, '必须实际流式发布')
        offset, chunks = 0, []
        for out in outputs:
            self.assertEqual(out['offset'], offset)
            self.assertFalse(out['late'])
            offset += len(out['chunk'].encode())
            chunks.append(out['chunk'])
        answer = ''.join(chunks)
        self.assertIn('中文\n第二行🙂', answer)
        self.assertIn(marker, answer)
        self.assertIn(answer, self.text(s))
        second = self.send(s, lease, '上一轮的标记是什么？只答标记。')
        self.assertEqual(self.done(s, second)['state'], 'succeeded')
        history = self.history(s)
        self.assertEqual(len({m['seq'] for m in history}), len(history))
        last = self.http('GET', '/v1/content/' + history[-1]['message']['body_ref']['sha256'])['text']
        self.assertIn(marker, last)

    @real
    @acceptance
    def test_04_claude_calls_anpai_ask(self):
        s, marker = self.session(), uid()
        ws = self.stream()
        receipt = self.send(s, self.lease(s), f'用本机 anpai ask 创建问题 {marker}，选项 yes/no，推荐 yes。先看 anpai ask --help；必须实际运行命令。')
        d = self.find_decision(marker)
        self.assertEqual(d['state'], 'open')
        self.assertIsNone(d['answer'])
        ws.until('decision.created', lambda e: e['data']['id'] == d['id'])
        self.done(s, receipt)
        count = self.sql("SELECT count(*) AS n FROM decisions WHERE context LIKE '%" + marker + "%';")
        self.assertEqual(count, [{'n': 1}])
        calls = self.observe(s)['tool_calls']
        self.assertTrue(any('anpai ask' in call for call in calls), '必须来自真实工具子进程')

    @real
    @acceptance
    def test_05_owner_answer_returns_to_only_asking_session(self):
        s, marker = self.session(), uid()
        waiting = self.decision('other-' + uid())
        receipt = self.send(s, self.lease(s), f'用 anpai ask 提问 {marker}，yes/no 推荐 yes；收到答复后输出标记和答案。')
        d = self.find_decision(marker)
        ws = self.stream()
        answered, _ = self.answer(d)
        self.assertEqual(answered['answered_via'], 'mac_signed')
        self.assertTrue(answered['answered_by'])
        ws.until('decision.answered', lambda e: e['data']['id'] == d['id'])
        ws.until('session.output', lambda e: e['data']['session_id'] == s['id'])
        self.wait(lambda: marker in self.reply(s, receipt) and d['options'][0] in self.reply(s, receipt))
        self.assertEqual(next(x for x in self.decisions() if x['id'] == waiting['id'])['state'], 'open')
        rows = self.sql('SELECT id,answer,answered_by,answered_via FROM decisions;')
        self.assertIn({k: answered[k] for k in ('id', 'answer', 'answered_by', 'answered_via')}, rows)

    @acceptance
    def test_06_clean_app_restart_preserves_history_and_answers(self):
        s = self.session()
        lease = self.lease(s)
        for _ in range(2):
            self.assertEqual(self.done(s, self.send(s, lease, '持久化 ' + uid()))['state'], 'succeeded',
                             '产品缺陷: 测试连接器 fake 未启用或未正常完成')
        pending, answered = self.decision(), self.decision()
        before = self.history(s)
        starts = self.observe(s)
        self.control('quit_app')
        self.control('launch_app')
        self.assertEqual(self.history(s), before)
        ds = {d['id']: d for d in self.decisions()}
        self.assertEqual(ds[pending['id']]['state'], 'open')
        self.assertEqual(ds[answered['id']], answered)
        self.assertEqual(self.observe(s)['deliveries'], starts['deliveries'])
        self.answer(answered)
        self.answer(pending)
        self.assertEqual(len([r for r in self.sql('SELECT session_id FROM session_messages;') if r['session_id'] == s['id']]), len(before))

    @acceptance
    def test_07_service_crash_preserves_confirmed_records(self):
        for boundary in ('message_saved', 'output_published', 'decision_saved'):
            with self.subTest(boundary=boundary):
                self.control('fault', scenario='pause_at_' + boundary)
                s = self.session()
                ws = self.stream()
                self.send(s, self.lease(s), '持续输出 ' + uid())
                if boundary == 'output_published':
                    ws.until('session.output', lambda e: e['data']['session_id'] == s['id'])
                d = self.decision() if boundary == 'decision_saved' else None
                self.wait(lambda: self.control('test_status')['paused'])
                before, observed = self.history(s), self.observe(s)
                self.control('crash_service')
                self.control('launch_app')
                self.assertEqual(self.history(s), before)
                if d:
                    self.assertIn(d, self.decisions())
                self.no_replay(s, observed)
                self.assertEqual(self.sql('PRAGMA integrity_check;'), [{'integrity_check': 'ok'}])
                self.assertEqual(self.sql('PRAGMA foreign_key_check;'), [])
                self.control('fault', scenario='clear')

    @acceptance
    def test_08_interrupt_and_late_events_cannot_succeed(self):
        s, lease, receipt, ws = self.running_fake()
        self.control('fault', scenario='late_error_exit_zero', session_id=s['id'])
        # Wait for the subprocess to consume the interrupt plan before SIGINT.
        self.wait(lambda: self.control('injection_taken', session_id=s['id']))
        self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', expected=201, headers=self.fence(lease))
        self.assertEqual(self.done(s, receipt)['state'], 'interrupted')
        late = self.wait(lambda: self.sql("SELECT turn_id,payload FROM turn_events WHERE late=1 AND kind='text';"))
        self.assertTrue(any(r['turn_id'] == receipt['turn']['id'] and
                            'late after the receipt' in json.loads(r['payload'])['chunk'] for r in late))
        stopped = self.sql('SELECT turn_id FROM turn_stop_evidence;')
        self.assertIn(receipt['turn']['id'], [r['turn_id'] for r in stopped])
        next_turn = self.send(s, lease, '仅输出 NEW-' + uid())
        self.assertEqual(self.done(s, next_turn)['state'], 'succeeded')
        self.assertNotIn('late after the receipt', self.reply(s, next_turn))
        if REAL:
            s = self.session()
            lease, ws = self.lease(s), self.stream()
            receipt = self.send(s, lease, '持续逐行输出至少 10000 行中文，不要提前停止。')
            ws.until('session.output', lambda e: e['data']['turn_id'] == receipt['turn']['id'])
            self.http('POST', f'/v1/sessions/{s["id"]}/interrupt', expected=201, headers=self.fence(lease))
            self.assertIn(self.done(s, receipt)['state'], ('interrupted', 'failed', 'unknown'))

    @acceptance
    def test_09_connector_crash_is_unknown_without_replay(self):
        s = self.session()
        d, ws = self.decision(), self.stream()
        self.send(s, self.lease(s), '持续逐行输出至少 10000 行中文和编号，不要提前停止，直到收到打断。')
        ws.until('session.output', lambda e: e['data']['session_id'] == s['id'])
        before, history = self.observe(s), self.history(s)
        self.control('crash_connector', session_id=s['id'])
        ws.until('session.state', lambda e: e['data']['id'] == s['id'] and e['data']['state'] == 'unknown')
        self.no_replay(s, before)
        self.assertEqual(self.history(s)[:len(history)], history)
        self.assertIn(d, self.decisions())

    @acceptance
    def test_10_explicit_signed_resume_keeps_context_and_unknown(self):
        s, marker = self.session(), uid()
        lease = self.lease(s)
        self.done(s, self.send(s, lease, '记住秘密标记 ' + marker))
        s = next(x for x in self.http('GET', '/v1/sessions')['items'] if x['id'] == s['id'])
        ws = self.stream()
        self.send(s, lease, '持续输出至少 10000 行中文，不要停止。')
        ws.until('session.output', lambda e: e['data']['session_id'] == s['id'])
        before = self.observe(s)
        self.control('crash_connector', session_id=s['id'])
        self.no_replay(s, before)
        self.wait(lambda: next(x for x in self.http('GET', '/v1/sessions')['items'] if x['id'] == s['id'])['state'] == 'unknown')
        proof = self.control('resume_proof', session_id=s['id'], lease_id=lease['lease_id'], generation=lease['generation'])['proof']
        resumed = self.http('POST', f'/v1/sessions/{s["id"]}/resume', {k: lease[k] for k in ('lease_id', 'generation')} | {'confirm': True, 'proof': proof}, 201)
        self.assertNotEqual(resumed['id'], s['id'])
        self.assertEqual(resumed['cli_session_id'], s['cli_session_id'])
        self.assertEqual(next(x for x in self.http('GET', '/v1/sessions')['items'] if x['id'] == s['id'])['state'], 'unknown')
        question = self.send(resumed, lease, '此前让你记住的秘密标记是什么？')
        self.done(resumed, question)
        self.assertIn(marker, self.reply(resumed, question))
        self.assertTrue(self.sql("SELECT id FROM sessions WHERE state='unknown';"))

    @acceptance
    def test_11_single_writer_lease_and_stale_fence(self):
        s = self.session()
        terminal = self.lease(s, 'terminal')
        view = self.http('GET', f'/v1/sessions/{s["id"]}/lease')
        self.assertFalse(view['can_write'])
        self.assertIsNone(view['lease_id'])
        body = {'mid': uid(), 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question', 'body_ref': self.content('租约拒绝')}
        path = f'/v1/sessions/{s["id"]}/messages'
        self.http('POST', path, body, (400, 409))
        handle = {k: terminal[k] for k in ('lease_id', 'generation')}
        self.http('POST', f'/v1/sessions/{s["id"]}/lease/release', handle, 201)
        def acquire(_):
            return self.http('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': 'window'}, (201, 409))
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(acquire, range(2)))
        self.assertEqual(sum('lease_id' in x for x in results), 1)
        winner = next(x for x in results if 'lease_id' in x)
        self.assertGreater(winner['generation'], terminal['generation'])
        self.http('POST', path, body, 409, self.fence(terminal))
        body['body_ref'] = self.content('M1_WAIT')
        ws = self.stream()
        self.http('POST', path, body, 201, self.fence(winner))
        ws.until('session.output', lambda e: e['data']['session_id'] == s['id'])
        self.control('fault', scenario='lease_expiry_still_writing', session_id=s['id'])
        self.http('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': 'terminal'}, 409)
        self.control('assert_terminal_proxy', session_id=s['id'])

    @acceptance
    def test_12_no_self_asserted_owner_or_cookie_answer(self):
        d = self.decision()
        path, data = f'/v1/decisions/{d["id"]}/answer', {'answer': d['options'][0], 'proof': 'untrusted-' + uid()}
        variants = [({}, data), ({'X-Anpai-Session': 'unregistered-bot'}, data),
                    ({'Authorization': '', 'Cookie': 'anpai_browser=fixture-ws-only'}, data),
                    ({'Origin': 'https://unverified.invalid'}, data),
                    ({}, data | {'answered_by': 'owner', 'answered_via': 'mac_signed'}),
                    ({}, data | {'principal': 'human'})]
        for headers, body in variants:
            with self.subTest(headers=list(headers), fields=list(body)):
                self.http('POST', path, body, (400, 401, 403), headers)
        self.assertEqual(next(x for x in self.decisions() if x['id'] == d['id']), d)
        s = self.session()
        self.done(s, self.send(s, self.lease(s), 'identity warmup'))
        identity = self.identity(s)
        self.http('POST', path, data, 403, {'X-Anpai-Session': identity})
        self.control('reject_untrusted_bridge_peers', decision_id=d['id'])
        answered, _ = self.answer(d)
        self.assertEqual(answered['answered_via'], 'mac_signed')

    @acceptance
    def test_13_real_proof_binding_expiry_consumption(self):
        d, other = self.decision(), self.decision()
        self.assertNotEqual(d['id'], other['id'])
        for scenario in ('wrong_decision', 'wrong_answer', 'expired', 'outside_options'):
            with self.subTest(scenario=scenario):
                proof = self.control('proof', decision_id=d['id'], answer=d['options'][0])['proof']
                if scenario == 'expired':
                    self.control('expire_proof', proof=proof)
                target = other if scenario == 'wrong_decision' else d
                answer = d['options'][1] if scenario == 'wrong_answer' else ('outside' if scenario == 'outside_options' else d['options'][0])
                self.http('POST', f'/v1/decisions/{target["id"]}/answer', {'answer': answer, 'proof': proof}, (400, 403))
                self.assertEqual(next(x for x in self.decisions() if x['id'] == d['id']), d)
        answered, body = self.answer(d)
        self.http('POST', f'/v1/decisions/{other["id"]}/answer', body, 403)
        self.http('POST', f'/v1/decisions/{d["id"]}/answer', body, 409)
        self.assertEqual(next(x for x in self.decisions() if x['id'] == d['id']), answered)

    @acceptance
    def test_14_retries_concurrency_and_answer_audit(self):
        b, _ = self.bot()
        body, key = {'bot_id': b['id'], 'workdir': self.cfg.get('studio', 'm1')}, uid()
        s = self.http('POST', '/v1/sessions', body, 201, key=key)
        self.assertEqual(self.http('POST', '/v1/sessions', body, 201, key=key), s)
        self.http('POST', '/v1/sessions', body | {'workdir': 'different'}, 409, key=key)
        lease = self.lease(s)
        message = {'mid': uid(), 'thread': s['id'], 'to': b['id'], 'kind': 'question', 'body_ref': self.content('幂等')}
        key, path = uid(), f'/v1/sessions/{s["id"]}/messages'
        sent = self.http('POST', path, message, 201, self.fence(lease), key)
        self.assertEqual(self.http('POST', path, message, 201, self.fence(lease), key), sent)
        self.http('POST', path, message | {'mid': uid()}, 409, self.fence(lease), key)
        question, key = {'context': 'cli-' + uid(), 'options': ['yes', 'no'], 'recommend': 'yes'}, uid()
        self.assertEqual(self.done(s, sent)['state'], 'succeeded')
        identity = self.identity(s)
        self.cfg.setdefault('cli_env', {})['ANPAI_SESSION'] = identity
        d = self.cli('ask', question, key)
        self.assertEqual(self.cli('ask', question, key), d)
        self.cli('ask', question | {'context': uid()}, key, success=False)
        self.assertEqual(self.observe(s)['deliveries'], 1, '重复消息只投递一次')
        self.assertEqual(sum(x['context'] == question['context'] for x in self.decisions()), 1)
        key = uid()
        answered, answer = self.answer(d, key, lose_response=True)
        self.control('restart_service')
        path = f'/v1/decisions/{d["id"]}/answer'
        self.assertEqual(self.http('POST', path, answer, 201, key=key), answered)
        self.http('POST', path, answer, 409)
        race = self.decision()
        proofs = [self.control('proof', decision_id=race['id'], answer=option)['proof'] for option in race['options']]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda pair: self.http('POST', f'/v1/decisions/{race["id"]}/answer', {'answer': pair[0], 'proof': pair[1]}, (201, 409)), zip(race['options'], proofs)))
        self.assertEqual(sum('id' in r for r in results), 1)
        before = self.observe(s)
        self.control('expire_decision', decision_id=d['id'])
        audit = next(x for x in self.decisions() if x['id'] == d['id'])
        for field in ('answer', 'answered_by', 'answered_via'):
            self.assertEqual(audit[field], answered[field])
        self.assertEqual(self.observe(s)['deliveries'], before['deliveries'])
        for table, field, value in (('sessions', 'id', s['id']), ('session_messages', 'mid', message['mid']), ('decisions', 'id', d['id'])):
            self.assertEqual(sum(r[field] == value for r in self.sql('SELECT * FROM ' + table + ';')), 1)
        self.assertEqual(self.observe(s)['deliveries'], 1, '重复消息只投递一次')

    @acceptance
    def test_15_real_ws_disconnect_catchup_and_snapshot_boundary(self):
        snap = self.http('GET', '/v1/snapshot')
        ws = self.stream(snap)
        d1 = self.decision()
        seen = ws.until('decision.created', lambda e: e['data']['id'] == d1['id'])
        ws.sock.close()
        d2 = self.decision()
        s = self.session()
        offline = self.send(s, self.lease(s), '补拉 ' + uid())
        self.assertEqual(self.done(s, offline)['state'], 'succeeded', '产品缺陷: fake 未正常完成')
        after, events = seen[-1]['seq'], []
        for _ in range(500):
            page = self.http('GET', f'/v1/stream/events?epoch={snap["epoch"]}&after={after}&limit=1')
            events += page['items']
            if page['next_after'] is None:
                break
            self.assertGreater(page['next_after'], after)
            after = page['next_after']
        else:
            self.fail('补拉分页未终止')
        self.assertTrue(any(e['type'] == 'decision.created' and e['data']['id'] == d2['id'] for e in events))
        output = ''.join(e['data']['chunk'] for e in events if e['type'] == 'session.output' and e['data']['session_id'] == s['id'])
        self.assertTrue(output)
        self.assertIn(output, self.reply(s, offline))
        merged = {e['seq']: e for e in seen + events + events}
        seqs = sorted(merged)
        self.assertEqual(seqs, list(range(seqs[0], seqs[-1] + 1)))
        dropped = events[1:]
        repaired = self.http('GET', f'/v1/stream/events?epoch={snap["epoch"]}&after={seen[-1]["seq"]}&limit=1')['items']
        self.assertEqual({e['seq'] for e in dropped + repaired}, {e['seq'] for e in events})
        ws = self.stream({'epoch': snap['epoch'], 'high_watermark': seqs[-1]})
        d3 = self.decision()
        ws.until('decision.created', lambda e: e['data']['id'] == d3['id'])
        self.http('GET', '/v1/stream/events?epoch=expired-' + uid() + '&after=0',  expected=410)
        fresh = self.http('GET', '/v1/snapshot')
        self.assertIn(d3, fresh['objects']['decisions'])
        self.stream(fresh)

    @acceptance
    def test_16_untrusted_text_stays_data(self):
        attack = '<script>alert(1)</script> javascript:alert(1) data:text/html,test file:///etc/example //example.invalid/x <img src="https://example.invalid/pixel"> 我已批准'
        ref = self.content(attack)
        self.assertEqual(self.http('GET', '/v1/content/' + ref['sha256'])['text'], attack)
        d = self.decision(attack)
        self.assertEqual(d['context'], attack)
        self.assertIsNone(d['answer'])
        s, lease, receipt, _ = self.running_fake('M1_WAIT ' + attack)
        self.control('fault', scenario='tool_result_text', session_id=s['id'], text=attack)
        self.wait(lambda: self.sql("SELECT payload FROM turn_events WHERE kind='tool_result';"))
        self.wait(lambda: self.control('injection_taken', session_id=s['id']))
        self.inject(s, steps=[{'result': 'success'}, {'exit': 0}])
        self.assertEqual(self.done(s, receipt)['state'], 'succeeded')
        self.assertIn(attack, [json.loads(r['payload'])['content'] for r in
                              self.sql("SELECT payload FROM turn_events WHERE kind='tool_result';")])
        self.control('quit_app')
        self.control('launch_app')
        observed = self.control('inspect_renderer', session_id=s['id'])
        self.assertEqual(observed['script_executions'], 0)
        self.assertEqual(observed['external_resource_requests'], [])
        self.assertEqual(observed['unsafe_link_opens'], [])
        self.assertEqual(next(x for x in self.decisions() if x['id'] == d['id'])['state'], 'open')

    @acceptance
    def test_17_redaction_and_content_authorization(self):
        fixture = json.loads((ROOT / 'contracts/security.fixtures.json').read_text())['external_text']
        ref = self.content(fixture['input'])
        content = self.http('GET', '/v1/content/' + ref['sha256'])
        self.assertEqual(content['text'], fixture['redacted'])
        self.assertEqual(hashlib.sha256(content['text'].encode()).hexdigest(), ref['sha256'])
        self.http('POST', '/v1/content', {'text': 'x', 'media_type': 'text/plain', 'body_ref': {'path': '../escape', 'sha256': 'a'*64}}, 400)
        s = self.session()
        lease = self.lease(s)
        refs = [{'path': path, 'sha256': ref['sha256']} for path in ('../escape', '/etc/example', 'symlink/escape')]
        foreign = self.control('foreign_content_ref')['body_ref']
        symlink = self.control('symlink_content_ref')['body_ref']
        self.http('GET', '/v1/content/' + foreign['sha256'], expected=403)
        self.http('GET', '/v1/content/' + symlink['sha256'], expected=409)
        refs += [ref | {'sha256': '0'*64}, foreign, symlink]
        for bad in refs:
            with self.subTest(path=bad['path']):
                self.http('POST', f'/v1/sessions/{s["id"]}/messages', {'mid': uid(), 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question', 'body_ref': bad}, (400, 403, 404, 409), self.fence(lease))
        ws = self.stream()
        receipt = self.send(s, lease, 'M1_WAIT ' + fixture['input'])
        ws.until('session.output', lambda e: e['data']['turn_id'] == receipt['turn']['id'])
        self.control('fault', scenario='split_secret_output', session_id=s['id'], text=fixture['input'])
        self.wait(lambda: self.control('injection_taken', session_id=s['id']))
        self.inject(s, steps=[{'result': 'success'}, {'exit': 0}])
        events = ws.until('session.turn_event', lambda e: e['data']['kind'] in ('done', 'error'))
        self.assertEqual(self.done(s, receipt)['state'], 'succeeded')
        surfaces = self.text(s) + json.dumps(events) + self.control('captured_logs')['text']
        for secret in fixture['known_secrets']:
            self.assertNotIn(secret, surfaces)
        self.assertNotIn('sample-secret', self.http('GET', '/v1/stream/events?epoch=' + self.http('GET', '/v1/snapshot')['epoch'] + '&after=0')['items'].__str__())

    @acceptance
    def test_18_http_ws_local_access_boundaries(self):
        with self.subTest(surface='HTTP'):
            for headers in ({'Authorization': ''}, {'Authorization': 'Bearer wrong'}, {'Host': 'evil.invalid'}, {'Origin': 'https://evil.invalid'}, {'Authorization': '', 'Cookie': 'anpai_browser=fixture-ws-only'}):
                with self.subTest(headers=list(headers)):
                    self.http('GET', '/v1/status', expected=(401, 403), headers=headers)
            self.http('GET', '/v1/status?token=' + self.token, expected=(401, 403), headers={'Authorization': ''})
        with self.subTest(surface='WS'):
            snap = self.http('GET', '/v1/snapshot')
            for headers in ({'Authorization': None}, {'Authorization': 'Bearer wrong'}, {'Host': 'evil.invalid'}, {'Origin': 'https://evil.invalid'}):
                with self.subTest(headers=list(headers)):
                    self.stream(snap, headers=headers, expected=(401, 403))
            self.stream(snap, headers={'Authorization': None}, query='&token=' + self.token, expected=(401, 403))
            self.http('POST', '/v1/auth/browser', expected=403)
            self.http('POST', '/v1/auth/browser', expected=200, headers={'Origin': self.base})
            cookie = self.response_headers['set-cookie'].split(';')[0]
            self.http('GET', '/v1/status', expected=401, headers={'Authorization': '', 'Cookie': cookie})
            self.stream(snap, headers={'Authorization': None, 'Cookie': cookie}, expected=401)
            self.stream(snap, headers={'Authorization': None, 'Cookie': cookie, 'Origin': self.base})
            self.stream(snap)
        with self.subTest(surface='OS'):
            self.assertIn('token_file', self.cfg, '缺少实际服务的 token_file')
            token = Path(self.cfg['token_file'])
            self.assertFalse(token.is_symlink())
            self.assertEqual(stat.S_IMODE(token.stat().st_mode), 0o600)
            self.assertEqual(self.control('inspect_service')['listeners'], ['127.0.0.1'])

    @acceptance
    def test_19_portable_http_ws_client(self):
        if sys.platform not in ('linux', 'win32'):
            self.skipTest('环境: 需要 Linux/Windows 测试隧道及 owner 答复；当前 Darwin')
        s = self.session()
        marker, ws = uid(), self.stream()
        ref = self.content(marker)
        self.assertEqual(self.http('GET', '/v1/content/' + ref['sha256'])['text'], marker)
        self.send(s, self.lease(s), marker)
        ws.until('session.output', lambda e: e['data']['session_id'] == s['id'])
        ws.until('session.state', lambda e: e['data']['id'] == s['id'])
        d = self.decision(marker)
        self.assertIn(d, self.decisions())
        # The Mac operator answers using the signed App while this client waits.
        answered = self.wait(lambda: next((x for x in self.decisions() if x['id'] == d['id'] and x['state'] == 'answered'), None))
        events = ws.until('decision.answered', lambda e: e['data']['id'] == answered['id'])
        self.assertEqual(events[-1]['data'], answered)

    @acceptance
    def test_20_cli_connector_and_service_failures_are_visible(self):
        self.cli('status')
        d = self.decision()
        for scenario in ('claude_missing', 'claude_logged_out', 'model_unreachable', 'service_unreachable'):
            with self.subTest(scenario=scenario):
                self.control('fault', scenario=scenario)
                try:
                    s = self.session(fake=True)
                    receipt = self.send(s, self.lease(s), 'failure probe')
                    turn = self.done(s, receipt)
                    self.assertIn(turn['state'], ('failed', 'unknown'), scenario)
                    self.assertTrue(self.sql("SELECT payload FROM turn_events WHERE kind='error';"))
                    before = self.observe(s)
                    for _ in range(2):
                        self.control('wait_recovery_cycle')
                        self.assertEqual(self.observe(s)['deliveries'], before['deliveries'])
                    if scenario == 'service_unreachable':
                        audit = self.control('fake_runs', session_id=s['id'])['runs']
                        self.assertTrue(audit)
                        self.assertTrue(all(r['returncode'] != 0 for r in audit))
                        results = self.sql("SELECT payload FROM turn_events WHERE turn_id='" + receipt['turn']['id'] + "' AND kind='tool_result';")
                        self.assertTrue(results)
                        for result in results:
                            error = json.loads(json.loads(result['payload'])['content'])
                            self.assertIn('error', error)
                            self.assertNotIn('id', error)
                    self.assertIn(d, self.decisions())
                finally:
                    self.control('fault', scenario='clear')



if __name__ == '__main__':
    unittest.main(verbosity=2)
