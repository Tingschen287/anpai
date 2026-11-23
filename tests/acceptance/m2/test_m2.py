"""One executable acceptance case per owner-approved M2 point (01–20).

Missing product or E1 entries fail by name. Real ACP/Codex/Grok stay skipped unless
ANPAI_M2_REAL_ACP / ANPAI_M2_REAL_CODEX / ANPAI_M2_REAL_GROK is 1. No App window.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import threading

from support import DAYS, REAL, Case, uid


def cli_error(text):
    for line in reversed(text.splitlines()):
        try:
            err = json.loads(line).get('error') or {}
        except json.JSONDecodeError:
            continue
        if err.get('code') or err.get('message'):
            return err.get('code', ''), str(err.get('message', ''))[:160]
    return '', text[-160:].replace('\n', ' ')


class M2Acceptance(Case):
    def test_01_supervisor_dispatches_and_worker_returns(self):
        supervisor, _ = self.bot('supervisor', studio='m2/a')
        worker, _ = self.bot('worker', studio='m2/b')
        reviewer, _ = self.bot('reviewer', studio='m2/c')
        self.assertEqual(len({supervisor['id'], worker['id'], reviewer['id']}), 3)
        lead = self.session(supervisor, 'm2/a')
        hand = self.session(worker, 'm2/b')
        lease = self.lease(lead)
        self.send(lead, lease, 'M2_WAIT 派一件活')
        self.wait(lambda: self.starts(lead['cli_session_id']) or None, 'fake 主管启动')
        spec = {'task': self.task_body(supervisor, True), 'run': {
            'executor': worker['id'], 'model': worker['executors'][0]['model'],
            'effort': worker['executors'][0]['effort'], 'session_id': hand['id'],
            'bot_version': worker['version']}}
        blob = base64.b64encode(json.dumps(spec).encode()).decode()
        code = (
            'import base64, json, subprocess, sys\n'
            f'spec = json.loads(base64.b64decode("{blob}"))\n'
            'def call(args, body):\n'
            '    p = subprocess.run(args, input=json.dumps(body), text=True, capture_output=True)\n'
            '    sys.stdout.write(p.stdout)\n'
            '    if p.returncode:\n'
            '        sys.stderr.write(p.stderr)\n'
            '        sys.exit(p.returncode)\n'
            '    return json.loads(p.stdout)\n'
            "task = call(['anpai', 'task'], spec['task'])\n"
            'body = spec["run"]\n'
            "body['task_id'] = task['id']\n"
            "body['task_revision'] = task['revision']\n"
            "call(['anpai', 'run'], body)\n")
        self.control('fault', scenario='inject', session_id=lead['id'], steps=[
            {'run': [sys.executable, '-c', code]}, {'result': 'success'}, {'exit': 0}])
        native = lead['cli_session_id']
        runs = self.wait(lambda: [r for r in self.audit() if r.get('event') == 'run' and r.get('native_id') == native] or None,
                         'fake 主管调用 anpai')
        if runs[-1]['returncode'] != 0:
            code_name, message = cli_error(self.tool_text(lead['id']))
            self.fail(f'未实现入口: anpai task/run（退出码 {runs[-1]["returncode"]} {code_name} {message}）')
        effect = self.root / 'workspace/m2/b/m2-effect.txt'
        self.wait(lambda: effect.is_file() or None, '执行 bot 没有留下产物（不能只有账目）')
        marker = effect.read_text(encoding='utf-8').strip()
        tasks = self.sql('SELECT id, owner_bot, state FROM tasks;')
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]['owner_bot'], supervisor['id'])
        recorded = self.sql('SELECT task_id, executor, status, session_id, bot_version FROM runs;')
        self.assertEqual(recorded, [{
            'task_id': tasks[0]['id'], 'executor': worker['id'], 'status': 'done',
            'session_id': hand['id'], 'bot_version': worker['version']}])
        self.assertEqual(len(self.starts(hand['cli_session_id'])), 1)
        # The worker's original handoff and the supervisor's inbox input have
        # separate message IDs. The receipt links the one delivery to its source.
        messages_sql = ('SELECT m.mid, m.kind, m."to", m.body_ref, sm.session_id '
                        'FROM messages m JOIN session_messages sm ON sm.mid = m.mid;')
        messages = self.sql(messages_sql)
        self.assertEqual(sum(m['kind'] == 'dispatch' for m in messages), 1)
        originals = [m for m in messages if m['kind'] == 'handoff'
                     and m['to'] == supervisor['id'] and m['session_id'] == hand['id']]
        self.assertEqual(len(originals), 1)
        original = originals[0]

        def delivered_handoff():
            items = self.http('GET', f'/v1/inbox/{supervisor["id"]}/items')['items']
            return next((item for item in items if item['source_kind'] == 'handoff'
                         and item['source_id'] == original['mid'] and item.get('receipt')), None)

        item = self.wait(delivered_handoff, '主管收到原始交回')
        self.assertEqual(item['state'], 'delivered')
        receipt = item['receipt']
        self.assertEqual(receipt['target_session_id'], lead['id'])
        self.assertNotEqual(receipt['message_id'], original['mid'])
        handoffs = [m for m in self.sql(messages_sql) if m['kind'] == 'handoff'
                    and m['to'] == supervisor['id']]
        self.assertCountEqual([(m['mid'], m['session_id']) for m in handoffs],
                              [(original['mid'], hand['id']), (receipt['message_id'], lead['id'])])
        for message in handoffs:
            body = json.loads(message['body_ref'])
            self.assertIn(marker, self.http('GET', '/v1/content/' + body['sha256'])['text'])
        self.assertEqual(len(self.starts(hand['cli_session_id'])), 1, '执行 bot 只能启动一次')

    def test_02_settings_do_not_rewrite_inflight_runs(self):
        worker, body = self.bot('worker', studio='m2/b')
        first = self.session(worker, 'm2/b')
        changed = {**body, 'name': body['name'] + '-v2',
                   'executors': [{'cli': 'fake', 'model': 'other', 'effort': 'high'}]}
        updated = self.http('PUT', '/v1/bots/' + worker['id'], changed, 200, {'If-Match': f'"{worker["version"]}"'})
        second = self.session(updated, 'm2/b')
        self.assertEqual((first['bot_version'], second['bot_version']), (worker['version'], updated['version']))
        self.http('PUT', '/v1/bots/' + worker['id'], changed, 409, {'If-Match': f'"{worker["version"]}"'})
        owner, _ = self.bot('supervisor', studio='m2/a')
        task = self.task(owner)
        old = self.dispatch_run(task, worker, first)
        self.assertEqual(self.wait_run(old)['status'], 'done')
        new = self.dispatch_run(task, updated, second)
        self.assertEqual((old['bot_version'], new['bot_version']), (worker['version'], updated['version']))
        other, _ = self.bot('other', studio='m2/c')
        other_session = self.session(other, 'm2/c')
        # Both legitimate runs must have settled before the baseline: their audit rows land
        # asynchronously, and a late row would be blamed on the rejected dispatches below.
        for run in (old, new):
            self.assertEqual(self.wait_run(run)['status'], 'done')
        before = len(self.audit())
        crossed = self.run_body(task, worker, other_session)
        self.http('POST', '/v1/runs', crossed, (400, 409))
        crossed['session_id'] = first['id']
        crossed['bot_version'] = updated['version']
        self.http('POST', '/v1/runs', crossed, (400, 409))
        crossed['bot_version'] = worker['version']
        crossed['task_revision'] = task['revision'] + 1
        self.http('POST', '/v1/runs', crossed, (400, 409))
        self.assertEqual(len(self.audit()), before, '拒绝的派工不能启动执行者')
        self.assertEqual(self.sql('SELECT id, bot_version FROM runs ORDER BY id;'), [
            {'id': old['id'], 'bot_version': worker['version']},
            {'id': new['id'], 'bot_version': updated['version']}])

    def test_03_owner_rules_keep_prefer_demote_disable(self):
        bots = [self.bot(role, studio='m2/' + role)[0] for role in ('a', 'b', 'c')]
        self.rules([
            {'id': 'disable-c', 'op': 'disable', 'target': bots[2]['id'], 'quote': '不要派 C'},
            {'id': 'prefer-b', 'op': 'prefer', 'target': bots[1]['id'], 'quote': '优先 B'},
            {'id': 'demote-a', 'op': 'demote', 'target': bots[0]['id'], 'quote': 'A 靠后'},
        ])
        self.control('fault', scenario='freeze_clock', at=DAYS[0] + 'T00:00:00Z')
        owner, _ = self.bot('supervisor', studio='m2/d')
        task = self.task(owner)
        for day in DAYS:
            with self.subTest(day=day):
                frozen = self.control('fault', scenario='freeze_clock', at=day + 'T00:00:00Z')
                self.assertEqual(frozen['policy_at'], day + 'T00:00:00+00:00')
                started = self._candidates(task)
                self.assertNotIn(bots[2]['id'], started)
                self.assertEqual(started[0], bots[1]['id'])
        self.rules([{'id': 'bad', 'op': 'nope', 'target': bots[0]['id'], 'quote': '坏规则'}])
        before = len(self.audit())
        self.http('POST', '/v1/runs', self.run_body(task, bots[0], self.session(bots[0], 'm2/a')), (400, 409))
        self.assertEqual(len(self.audit()), before, '坏规则启动数必须是 0')
        rules = self.root / 'workspace/m2/owner-rules.json'
        rules.unlink()
        kept = self._candidates(task)
        self.assertEqual(kept[0], bots[0]['id'], '缺文件时保持原候选顺序')

    def _candidates(self, task):
        """Dispatch once and return executor ids in start order. The product must read owner-rules.json."""
        previous = {row['id'] for row in self.http('GET', '/v1/tasks/' + task['id'] + '/runs')['items']}
        session = self.session(self.http('GET', '/v1/bots/' + task['owner_bot']), 'm2/d')
        self.dispatch_run(task, {'id': task['owner_bot'], 'version': 1, 'executors': [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}]}, session)
        current = [row for row in self.http('GET', '/v1/tasks/' + task['id'] + '/runs')['items']
                   if row['id'] not in previous]
        for run in current:
            self.assertEqual(self.wait_run(run)['status'], 'done')
        return [row['executor'] for row in current]

    def test_04_force_and_effort_cannot_bypass_owner_limits(self):
        worker, _ = self.bot('worker', studio='m2/b')
        self.rules([{'id': 'no-worker', 'op': 'disable', 'target': worker['id'], 'quote': '别派这个执行者'}])
        owner, _ = self.bot('supervisor')
        task = self.task(owner)
        session = self.session(worker, 'm2/b')
        body = self.run_body(task, worker, session)
        status, value = self.raw('POST', '/v1/runs', body)
        if status == 501 or value.get('error', {}).get('code') == 'NOT_IMPLEMENTED':
            self.fail('未实现入口: POST /v1/runs（强派必须先能派，再拒绝绕过规则）')
        if status in (200, 201):
            self.fail('产品缺陷: 强派被 disable 的执行者仍然执行')
        self.assertIn(status, (400, 403, 409, 422))
        message = value['error']['message']
        self.assertIn('no-worker', message)
        self.assertIn('别派这个执行者', message)
        self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM runs;'), [{'n': 0}])
        forced = {**body, 'override_reason': 'owner 明确覆盖'}
        worker_token, lease = self.idle(session)
        self.http('POST', f'/v1/sessions/{session["id"]}/lease/release',
                  {key: lease[key] for key in ('lease_id', 'generation')}, 201)
        starts = self.control('observe', session_id=session['id'])['connector_starts']
        for reason in ('override_reason', 'effort_reason'):
            refused = self.http('POST', '/v1/runs', {**body, reason: '执行 bot 无权覆盖'}, 403,
                                {'X-Anpai-Session': worker_token})
            self.assertEqual(refused['error']['code'], 'FORBIDDEN')
            self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM runs;'), [{'n': 0}])
            self.assertEqual(self.control('observe', session_id=session['id'])['connector_starts'], starts)
        audits = self.sql("SELECT response FROM idempotency WHERE method='INTERNAL' AND path='/dispatch/denied';")
        self.assertEqual(len(audits), 2)
        for row in audits:
            audit = json.loads(row['response'])
            self.assertEqual(audit['caller']['bot_id'], worker['id'])
            self.assertEqual(audit['code'], 'FORBIDDEN')
        status, value = self.raw('POST', '/v1/runs', forced)
        if status == 400 and value['error']['code'] == 'INVALID_REQUEST':
            self.fail('未实现入口: 强派覆盖原因（RunInput 没有该字段，也没有别的契约入口）')
        self.assertIn(status, (200, 201))
        forced_run = value
        self.assertEqual(self.wait_run(forced_run)['status'], 'done')
        context = self.http('GET', '/v1/runs/' + forced_run['id'])['dispatch_context']
        self.assertEqual(context['override_reason'], forced['override_reason'])
        self.assertEqual(context['principal'], 'local')
        self.assertIsNone(context['bot_id'])
        self.assertEqual([(hit['id'], hit['owner_quote']) for hit in context['owner_rules']],
                         [('no-worker', '别派这个执行者')])
        for bad in ({**body, 'model': 'not-a-real-model'}, {**body, 'effort': 'over-max'}):
            self.http('POST', '/v1/runs', bad, (400, 409, 422))
        for reason in ('', ' \t\n'):
            self.http('POST', '/v1/runs', {**body, 'override_reason': reason}, (400, 409, 422))
        # Exercise model/effort checks after the owner-rule gate has actually opened.
        for bad in ({'model': 'not-a-real-model'}, {'effort': 'over-max'}, {'effort': 'high'}):
            self.http('POST', '/v1/runs', {**forced, **bad}, (400, 409, 422))
        self.control('fault', scenario='frontier_quota_unknown')
        self.http('POST', '/v1/runs', {**body, 'effort': 'max'}, (409, 422))
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM runs WHERE effort='max';"), [{'n': 0}])
        # Optional reasoning uses the existing dispatch policy range; CLI effort stays English.
        spec = {'cli': 'fake', 'model': 'gpt-6.1-sol', 'effort': 'low',
                'reasoning': {'default': '低', 'min': '低', 'max': '最高'}}
        thinker, _ = self.bot('thinker', executors=[spec], studio='m2/c')
        thinking = self.run_body(task, thinker, self.session(thinker, 'm2/c'))
        self.control('fault', scenario='frontier_quota_ok')
        before = self.sql('SELECT COUNT(*) AS n FROM runs;')
        for reason in (None, '', ' \t\n'):
            bad = {**thinking, 'effort': 'high'}
            if reason is not None:
                bad['effort_reason'] = reason
            self.http('POST', '/v1/runs', bad, (400, 409, 422))
        for state in ('unknown', 'exhausted'):
            self.control('fault', scenario='frontier_quota_' + state)
            refused = self.http('POST', '/v1/runs', {**thinking, 'effort': 'max',
                                'override_reason': '不能解除额度', 'effort_reason': '复杂任务'}, (409, 422))
            self.assertIn('owner', refused['error']['message'])
            self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM runs;'), before)
        self.control('fault', scenario='frontier_quota_ok')
        adjusted = self.http('POST', '/v1/runs', {**thinking, 'effort': 'high',
                             'effort_reason': '复杂任务 password=m2-synthetic'}, 201)
        self.assertEqual(self.wait_run(adjusted)['status'], 'done')
        self.assertEqual(adjusted['effort'], 'high')
        self.assertEqual(adjusted['dispatch_context']['effort_reason'], '复杂任务 password=[REDACTED]')
        self.assertNotIn('m2-synthetic', json.dumps(self.sql('SELECT data FROM lifecycle_events;')))

    def test_05_ordinary_quota_switches_once(self):
        chain = [self.bot(role, studio='m2/' + role)[0] for role in ('a', 'b', 'c')]
        self.control('fault', scenario='quota_exhausted', bot_id=chain[0]['id'])
        owner, _ = self.bot('supervisor', studio='m2/d')
        task = self.task(owner)
        session = self.session(chain[0], 'm2/a')
        self.dispatch_run(task, chain[0], session)
        effect = self.root / 'workspace/m2/b/m2-effect.txt'
        self.wait(lambda: effect.is_file() or None, '额度换人后 B 必须只执行一次')
        self.assertEqual(len(list((self.root / 'workspace/m2/b').glob('m2-effect.txt'))), 1)
        self.control('restart_service')
        self.assertEqual(len(list((self.root / 'workspace').rglob('m2-effect.txt'))), 1, '重启不能再启动 B')
        self.real_pending()

    def test_06_unknown_does_not_silently_redo(self):
        with self.subTest('sigkill'):
            worker, _ = self.bot('worker', studio='m2/b')
            session = self.session(worker, 'm2/b')
            lease = self.lease(session)
            stream = self.stream()
            self.send(session, lease, 'M2_STREAM')
            stream.until('session.output', lambda event: event['data']['session_id'] == session['id'])
            before = len(self.starts(session['cli_session_id']))
            self.control('crash_connector', session_id=session['id'])
            self.wait(lambda: next(item['state'] == 'unknown' for item in self.http('GET', '/v1/sessions')['items']
                                   if item['id'] == session['id']) or None, '崩溃后 unknown')
            for _ in range(2):
                self.control('wait_recovery_cycle')
                self.assertEqual(len(self.starts(session['cli_session_id'])), before)
        for scenario in ('still_writing', 'missing_final_receipt', 'hard_timeout', 'side_effect_unbounded'):
            with self.subTest(scenario=scenario):
                self.control('fault', scenario=scenario)
        owner, _ = self.bot('supervisor')
        self.task(owner)
        self.real_pending()

    def test_07_retries_do_not_double_dispatch(self):
        with self.subTest('message'):
            worker, _ = self.bot('worker', studio='m2/b')
            session = self.session(worker, 'm2/b')
            lease = self.lease(session)
            body = {'mid': uid(), 'thread': session['id'], 'to': worker['id'], 'kind': 'dispatch',
                    'body_ref': self.content('同一封派活')}
            path = f'/v1/sessions/{session["id"]}/messages'
            key = uid()
            first = self.http('POST', path, body, 201, self.fence(lease), key)
            self.assertEqual(self.http('POST', path, body, 201, self.fence(lease), key), first)
            self.http('POST', path, {**body, 'mid': uid()}, 409, self.fence(lease), key)
            self._drop('POST', path, body, self.fence(lease), key)
            self.assertEqual(self.http('POST', path, body, 201, self.fence(lease), key), first)
            self.control('restart_service')
            self.assertEqual(self.http('POST', path, body, 201, self.fence(lease), key), first)
            self.assertEqual(self.sql(f"SELECT COUNT(*) AS n FROM session_messages WHERE mid='{body['mid']}';"), [{'n': 1}])
        with self.subTest('if-match'):
            bot, body = self.bot('race')
            def put(i):
                return self.raw('PUT', '/v1/bots/' + bot['id'], {**body, 'name': body['name'] + str(i)},
                                {'If-Match': f'"{bot["version"]}"'})
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(put, (1, 2)))
            self.assertEqual(sum(status == 200 for status, _ in results), 1)
        owner, _ = self.bot('supervisor')
        with self.subTest('task'):
            body, key = self.task_body(owner), uid()
            self._drop('POST', '/v1/tasks', body, {}, key)
            task = self.http('POST', '/v1/tasks', body, 201, key=key)
            self.assertEqual(self.http('GET', '/v1/tasks/' + task['id']), task)
            self.assertEqual(self.http('POST', '/v1/tasks', body, 201, key=key), task)
            self.http('POST', '/v1/tasks', {**body, 'title': 'changed'}, 409, key=key)
            self.control('restart_service')
            self.assertEqual(self.http('POST', '/v1/tasks', body, 201, key=key), task)
            self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM tasks;'), [{'n': 1}])
        with self.subTest('run'):
            session = self.session(worker, 'm2/b')
            body, key = self.run_body(task, worker, session), uid()
            self._drop('POST', '/v1/runs', body, {}, key)
            run = self.http('POST', '/v1/runs', body, 201, key=key)
            self.assertEqual(self.http('POST', '/v1/runs', body, 201, key=key), run)
            self.http('POST', '/v1/runs', {**body, 'model': 'changed'}, 409, key=key)
            self.wait(lambda: (item if (item := self.http('GET', '/v1/runs/' + run['id']))['status'] == 'done' else None),
                      '真实 Run 完成')
            starts = len(self.starts(session['cli_session_id']))
            self.control('restart_service')
            self.assertEqual(self.http('POST', '/v1/runs', body, 201, key=key), run)
            self.assertEqual(len(self.starts(session['cli_session_id'])), starts)
            self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM runs;'), [{'n': 1}])
        with self.subTest('review'):
            reviewer, _ = self.bot('reviewer', studio='m2/c')
            token, _ = self.idle(self.session(reviewer, 'm2/c'))
            body = {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass',
                    'notes_ref': self.content('真实验收')}
            key, headers = uid(), {'X-Anpai-Session': token}
            self._drop('POST', '/v1/reviews', body, headers, key)
            review = self.http('POST', '/v1/reviews', body, 201, headers, key)
            self.assertEqual(self.http('POST', '/v1/reviews', body, 201, headers, key), review)
            self.http('POST', '/v1/reviews', {**body, 'verdict': 'fail'}, 409, headers, key)
            self.control('restart_service')
            self.assertEqual(self.http('POST', '/v1/reviews', body, 201, headers, key), review)
            self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM reviews;'), [{'n': 1}])

    def _drop(self, method, path, data, headers, key):
        import http.client
        from urllib.parse import urlsplit
        u = urlsplit(self.base)
        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=self.timeout)
        try:
            conn.request(method, path, json.dumps(data).encode(), {
                'Authorization': 'Bearer ' + self.token, 'Idempotency-Key': key,
                'Content-Type': 'application/json', **headers})
        finally:
            conn.close()

    def test_08_executor_cannot_review_own_work(self):
        owner, _ = self.bot('owner', studio='m2/a')
        worker, worker_body = self.bot('worker', studio='m2/b')
        failed, _ = self.bot('failed', studio='m2/c')
        reviewer, _ = self.bot('reviewer', studio='m2/d')
        task = self.task(owner)
        done = self.dispatch_run(task, worker, self.session(worker, 'm2/b'))
        self.assertEqual(self.wait_run(done)['status'], 'done')
        self.control('fault', scenario='claude_logged_out')
        prior = self.dispatch_run(task, failed, self.session(failed, 'm2/c'))
        self.assertEqual(self.wait_run(prior)['status'], 'failed')
        self.control('fault', scenario='clear')
        notes = self.content('验收意见')
        review = {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass', 'notes_ref': notes}
        for actor in (owner, worker, failed):
            with self.subTest(actor=actor['type']):
                token, _ = self.idle(self.session(actor, actor['studio']))
                denied = self.http('POST', '/v1/reviews', review, 403, {'X-Anpai-Session': token})
                self.assertEqual(denied['error']['code'], 'FORBIDDEN')
        token, _ = self.idle(self.session(reviewer, 'm2/d'))
        for field, value in (('reviewer_bot', reviewer['id']), ('run_watermark', 99)):
            denied = self.http('POST', '/v1/reviews', {**review, field: value}, 400, {'X-Anpai-Session': token})
            self.assertEqual(denied['error']['code'], 'INVALID_REQUEST')
        accepted = self.http('POST', '/v1/reviews', review, 201, {'X-Anpai-Session': token})
        self.assertEqual(accepted['reviewer_bot'], reviewer['id'])
        self.assertNotEqual(accepted['reviewer_bot'], done['executor'])
        renamed = self.http('PUT', '/v1/bots/' + worker['id'], {
            **worker_body, 'name': worker_body['name'] + '-renamed'}, 200,
            {'If-Match': f'"{worker["version"]}"'})
        token, _ = self.idle(self.session(renamed, 'm2/b'))
        self.http('POST', '/v1/reviews', {
            'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass', 'notes_ref': notes},
            (400, 403, 409), {'X-Anpai-Session': token})

    def test_09_unsettled_work_cannot_complete(self):
        owner, _ = self.bot('owner')
        worker, _ = self.bot('worker', studio='m2/b')
        reviewer, _ = self.bot('reviewer', studio='m2/c')
        token, _ = self.idle(self.session(reviewer, 'm2/c'))
        headers = {'X-Anpai-Session': token}
        def worker_session():
            workdir = 'm2/guard-' + uid()
            (self.root / 'workspace' / workdir).mkdir(parents=True)
            return self.session(worker, workdir)
        def running_task(change=True):
            task = self.task(owner, change=change)
            return self.http('PATCH', '/v1/tasks/' + task['id'], {'state': 'running'}, 200,
                             {'If-Match': f'"{task["revision"]}"'})
        for state in ('queued', 'running', 'unknown'):
            with self.subTest(state=state):
                task = running_task()
                self.control('fault', scenario='hold_run', status=state)
                run = self.dispatch_run(task, worker, worker_session())
                self.assertEqual(self.http('GET', '/v1/runs/' + run['id'])['status'], state)
                self.http('POST', '/v1/reviews', {
                    'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass',
                    'notes_ref': self.content(state)}, (409, 422), headers)
                self.http('PATCH', '/v1/tasks/' + task['id'], {'state': 'done'}, (409, 422),
                          {'If-Match': f'"{task["revision"]}"'})
                lookup = running_task(change=False)
                held = self.dispatch_run(lookup, worker, worker_session())
                self.assertEqual(held['status'], state)
                self.http('PATCH', '/v1/tasks/' + lookup['id'], {'state': 'done'}, (409, 422),
                          {'If-Match': f'"{lookup["revision"]}"'})
        self.control('fault', scenario='clear')
        task = running_task()
        self.wait_run(self.dispatch_run(task, worker, worker_session()))
        self.http('PATCH', '/v1/tasks/' + task['id'], {'state': 'done'}, (409, 422),
                  {'If-Match': f'"{task["revision"]}"'})
        review = {'task_id': task['id'], 'revision': task['revision'],
                  'verdict': 'pass', 'notes_ref': self.content('独立验收')}
        for verdict in ('rework', 'fail'):
            self.http('POST', '/v1/reviews', review, 201, headers)
            self.http('POST', '/v1/reviews', {**review, 'verdict': verdict}, 201, headers)
            self.http('PATCH', '/v1/tasks/' + task['id'], {'state': 'done'}, (409, 422),
                      {'If-Match': f'"{task["revision"]}"'})
        self.http('POST', '/v1/reviews', review, 201, headers)
        self.http('PATCH', '/v1/tasks/' + task['id'], {'state': 'done'}, 200,
                  {'If-Match': f'"{task["revision"]}"'})
        lookup = running_task(change=False)
        self.wait_run(self.dispatch_run(lookup, worker, worker_session()))
        denied = self.http('PATCH', '/v1/tasks/' + lookup['id'], {'state': 'done'}, 422,
                           {'If-Match': f'"{lookup["revision"]}"'})
        self.assertEqual(denied['error']['code'], 'REVIEW_REQUIRED')
        self.http('POST', '/v1/reviews', {**review, 'task_id': lookup['id'],
                  'revision': lookup['revision']}, 201, headers)
        self.http('PATCH', '/v1/tasks/' + lookup['id'], {'state': 'done'}, 200,
                  {'If-Match': f'"{lookup["revision"]}"'})
        self.control('fault', scenario='hold_run', status='queued')
        for round_no in range(40):
            with self.subTest(concurrent_round=round_no):
                task = running_task(change=round_no % 2 == 0)
                self.http('POST', '/v1/reviews', {**review, 'task_id': task['id'],
                          'revision': task['revision']}, 201, headers)
                body = self.run_body(task, worker, worker_session())
                barrier = threading.Barrier(2)
                def request(which):
                    barrier.wait(timeout=10)
                    if which == 'run':
                        return self.raw('POST', '/v1/runs', body)
                    return self.raw('PATCH', '/v1/tasks/' + task['id'], {'state': 'done'},
                                    {'If-Match': f'"{task["revision"]}"'})
                order = ('run', 'done') if round_no % 2 else ('done', 'run')
                with ThreadPoolExecutor(max_workers=2) as pool:
                    responses = dict(zip(order, pool.map(request, order)))
                self.assertIn((responses['run'][0], responses['done'][0]), ((201, 409), (201, 422), (409, 200)))
                tid = task['id']
                self.assertEqual(self.sql(
                    f"SELECT r.id FROM runs r JOIN tasks t ON t.id=r.task_id WHERE t.id='{tid}' "
                    "AND t.state='done' AND r.status IN ('queued','running','unknown');"), [])
                self.assertEqual(self.sql(
                    "SELECT r.seq FROM lifecycle_events r JOIN lifecycle_events d "
                    "ON json_extract(r.data,'$.task_id')=json_extract(d.data,'$.id') "
                    f"WHERE r.kind='run.created' AND d.kind='task.updated' AND json_extract(d.data,'$.id')='{tid}' "
                    "AND json_extract(d.data,'$.state')='done' AND r.seq>d.seq;"), [])

    def test_10_new_run_or_evidence_invalidates_review(self):
        owner, _ = self.bot('owner')
        worker, _ = self.bot('worker', studio='m2/b')
        reviewer, _ = self.bot('reviewer', studio='m2/c')
        task = self.task(owner)
        session = self.session(worker, 'm2/b')
        self.dispatch_run(task, worker, session)
        token, _ = self.idle(self.session(reviewer, 'm2/c'))
        notes = self.content('通过')
        passed = self.http('POST', '/v1/reviews', {
            'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass', 'notes_ref': notes},
            201, {'X-Anpai-Session': token})
        again = self.dispatch_run(task, worker, self.session(worker, 'm2/b'))
        self.http('PATCH', '/v1/tasks/' + task['id'], {'state': 'done'}, (409, 422),
                  {'If-Match': f'"{task["revision"]}"'})
        self.assertEqual(again['task_revision'], task['revision'])
        self.wait(lambda: (item if (item := self.http('GET', '/v1/runs/' + again['id']))['status'] == 'done' else None),
                  '新 Run 完成')
        evidence = self.content('新证据')
        revised = self.http('PATCH', '/v1/tasks/' + task['id'], {'evidence': [evidence], 'state': 'running'}, 200,
                            {'If-Match': f'"{task["revision"]}"'})
        self.assertGreater(revised['revision'], task['revision'])
        self.http('POST', '/v1/reviews', {
            'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass', 'notes_ref': notes},
            (409, 422), {'X-Anpai-Session': token})
        fresh = self.http('POST', '/v1/reviews', {
            'task_id': task['id'], 'revision': revised['revision'], 'verdict': 'pass',
            'notes_ref': self.content('新证据通过')}, 201, {'X-Anpai-Session': token})
        self.assertEqual(fresh['revision'], revised['revision'])
        self.assertGreater(fresh['run_watermark'], passed['run_watermark'])
        history = self.http('GET', '/v1/tasks/' + task['id'] + '/reviews')['items']
        self.assertEqual([row['id'] for row in history], [passed['id'], fresh['id']])
        self.http('PATCH', '/v1/tasks/' + task['id'], {'state': 'done'}, 200, {'If-Match': f'"{revised["revision"]}"'})
        self.http('POST', '/v1/runs', self.run_body(revised, worker, session), (409, 422))

    def test_11_usage_is_not_invented_as_zero(self):
        self.control('fault', scenario='usage_sample', kind='missing')
        owner, _ = self.bot('owner')
        task = self.task(owner)
        worker, _ = self.bot('worker', studio='m2/b')
        run = self.dispatch_run(task, worker, self.session(worker, 'm2/b'))
        self.assertEqual(run['model'], 'fixture')  # Requested at dispatch.
        self.assertEqual(self.wait_run(run)['status'], 'done')
        rows = self.sql('SELECT executor, model, effort, tokens_in, tokens_out FROM runs WHERE task_id='
                        f"'{task['id']}';")
        self.assertTrue(rows, '缺 usage 时仍应有执行记录')
        self.assertTrue(all(row['tokens_in'] is None and row['tokens_out'] is None for row in rows), rows)
        # The fake CLI reports its actual model as "fake" independently of usage.
        self.assertEqual([(row['executor'], row['model'], row['effort']) for row in rows],
                         [(worker['id'], 'fake', 'low')])
        for sample, expected in (({'kind': 'unknown'}, (None, None)),
                                 ({'kind': 'sample', 'input_tokens': 17, 'output_tokens': 9}, (17, 9))):
            with self.subTest(usage=sample['kind']):
                self.control('fault', scenario='usage_sample', **sample)
                completed = self.wait_run(self.dispatch_run(task, worker, self.session(worker, 'm2/b')))
                self.assertEqual(completed['status'], 'done')
                self.assertEqual((completed['tokens_in'], completed['tokens_out']), expected)
                self.assertEqual((completed['executor'], completed['bot_version']), (worker['id'], worker['version']))

    def test_12_leases_do_not_cross_bots(self):
        first, _ = self.bot('a', studio='m2/a')
        second, _ = self.bot('b', studio='m2/b')
        left, right = self.session(first, 'm2/a'), self.session(second, 'm2/b')
        left_lease, right_lease = self.lease(left), self.lease(right)
        borrowed = {'mid': uid(), 'thread': right['id'], 'to': second['id'], 'kind': 'question',
                    'body_ref': self.content('跨 bot')}
        self.http('POST', f'/v1/sessions/{right["id"]}/messages', borrowed, (400, 403, 409), self.fence(left_lease))
        own = {**borrowed, 'mid': uid(), 'body_ref': self.content('M2_IDLE')}
        self.http('POST', f'/v1/sessions/{right["id"]}/messages', own, 201, self.fence(right_lease))
        third, _ = self.bot('c', studio='m2/c')
        shared = self.session(third, 'm2/c')
        with ThreadPoolExecutor(2) as pool:
            raced = list(pool.map(lambda _: self.raw('POST', f'/v1/sessions/{shared["id"]}/lease/acquire', {'holder': 'window'}), (1, 2)))
        self.assertEqual(sum(status == 201 for status, _ in raced), 1)
        stream = self.stream()
        self.send(left, left_lease, 'M2_STREAM')
        stream.until('session.output', lambda event: event['data']['session_id'] == left['id'])
        self.control('fault', scenario='lease_expiry_still_writing', session_id=left['id'])
        self.http('POST', f'/v1/sessions/{left["id"]}/lease/acquire', {'holder': 'terminal'}, 409)
        self.control('restart_service')
        self.http('POST', f'/v1/sessions/{right["id"]}/messages', {**borrowed, 'mid': uid()}, (400, 403, 409),
                  self.fence(right_lease))
        owner, _ = self.bot('supervisor', studio='m2/d')
        task = self.http('POST', '/v1/tasks', {**self.task_body(owner), 'title': 'M2_WAIT first'}, 201)
        self.http('POST', '/v1/runs', self.run_body(task, first, left), 409)
        self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM runs;'), [{'n': 0}])
        left, right = self.session(first, 'm2/a'), self.session(second, 'm2/b')
        other_task = self.http('POST', '/v1/tasks', {**self.task_body(owner), 'title': 'M2_WAIT second'}, 201)
        one = self.dispatch_run(task, first, left)
        self.wait(lambda: self.starts(left['cli_session_id']) or None, '第一轮连接器启动')
        two = self.dispatch_run(other_task, second, right)
        self.wait(lambda: self.starts(right['cli_session_id']) or None, '第二轮连接器启动')
        self.assertNotEqual(one['out_dir'], two['out_dir'])
        self.assertEqual([self.http('GET', '/v1/runs/' + run['id'])['status'] for run in (one, two)],
                         ['running', 'running'])
        for session in (left, right):
            self.control('fault', scenario='inject', session_id=session['id'],
                         steps=[{'result': 'success'}, {'exit': 0}])
        self.assertEqual(self.wait_run(one)['status'], 'done')
        self.assertEqual(self.wait_run(two)['status'], 'done')

    def test_13_late_output_stays_on_the_old_run(self):
        worker, _ = self.bot('worker', studio='m2/b')
        session = self.session(worker, 'm2/b')
        lease = self.lease(session)
        stream = self.stream()
        receipt, _ = self.send(session, lease, 'M2_STREAM')
        stream.until('session.output', lambda event: event['data']['turn_id'] == receipt['turn']['id'])
        self.control('fault', scenario='late_error_exit_zero', session_id=session['id'])
        self.wait(lambda: self.control('injection_taken', session_id=session['id']) or None, '迟到注入被取走')
        self.http('POST', f'/v1/sessions/{session["id"]}/interrupt', None, 201, self.fence(lease))
        done = self.wait(lambda: (turn if (turn := self.turn(session, receipt))['state'] not in ('running', 'cancel_pending') else None),
                         '打断结束')
        self.assertEqual(done['state'], 'interrupted')
        late = self.sql("SELECT turn_id, payload FROM turn_events WHERE late=1;")
        self.assertTrue(any(row['turn_id'] == receipt['turn']['id'] and 'late after the receipt' in row['payload'] for row in late))
        nxt, _ = self.send(session, lease, 'M2_IDLE 下一位')
        nxt_done = self.wait(lambda: (turn if (turn := self.turn(session, nxt))['state'] not in ('running', 'cancel_pending') else None),
                             '下一位完成')
        self.assertEqual(nxt_done['state'], 'succeeded')
        leaked = self.sql("SELECT payload FROM turn_events WHERE turn_id='" + nxt['turn']['id'] + "' AND payload LIKE '%late after the receipt%';")
        self.assertEqual(leaked, [])
        stuck_bot, _ = self.bot('stuck', studio='m2/c')
        stuck = self.session(stuck_bot, 'm2/c')
        stuck_lease = self.lease(stuck)
        stuck_receipt, _ = self.send(stuck, stuck_lease, 'M2_STUCK')
        self.wait(lambda: self.starts(stuck['cli_session_id']) or None, '取消超时 fake')
        self.http('POST', f'/v1/sessions/{stuck["id"]}/interrupt', None, 201, self.fence(stuck_lease))
        timed = self.wait(lambda: (turn if (turn := self.turn(stuck, stuck_receipt))['state'] not in ('running', 'cancel_pending') else None),
                          '取消超时')
        self.assertEqual(timed['state'], 'unknown')
        owner, _ = self.bot('supervisor')
        task = self.task(owner)
        self.http('POST', '/v1/runs', self.run_body(task, worker, session), (409, 422))
        self.real_pending()

    def test_14_messages_do_not_loop_or_cross(self):
        worker, _ = self.bot('worker', studio='m2/b')
        other, _ = self.bot('other', studio='m2/c')
        session = self.session(worker, 'm2/b')
        lease = self.lease(session)
        for kind in ('dispatch', 'handoff', 'notice', 'question', 'receipt'):
            with self.subTest(kind=kind):
                receipt, _ = self.send(session, lease, 'M2_IDLE ' + kind, kind=kind)
                self.wait(lambda: (turn if (turn := self.turn(session, receipt))['state'] not in ('running', 'cancel_pending') else None),
                          kind + ' 结束')
        planted = {'mid': uid(), 'thread': session['id'], 'to': worker['id'], 'kind': 'dispatch',
                   'body_ref': self.content('原文'), 'from': 'client', 'trust': 'owner', 'hop': 0}
        self.http('POST', f'/v1/sessions/{session["id"]}/messages', planted, 400, self.fence(lease))
        key = uid()
        body = {'mid': uid(), 'thread': session['id'], 'to': other['id'], 'kind': 'receipt',
                'body_ref': self.content('回执循环')}
        path = f'/v1/sessions/{session["id"]}/messages'
        refused = self.http('POST', path, body, 403, self.fence(lease), key)
        self.assertEqual(refused['error']['code'], 'FORBIDDEN')
        target_session = self.session(other, 'm2/c')
        target_fence = self.fence(self.lease(target_session))
        path = f'/v1/sessions/{target_session["id"]}/messages'
        saved = self.http('POST', path, body, 201, target_fence, key)
        self.assertEqual(self.http('POST', path, body, 201, target_fence, key)['message']['mid'],
                         saved['message']['mid'])
        self.http('POST', path, {**body, 'body_ref': self.content('换正文')}, 409, target_fence, key)
        third, _ = self.bot('third', studio='m2/d')
        participants = [worker, other, third]
        tokens = [self.idle(self.session(bot, bot['studio']))[0] for bot in participants]
        source = saved['message']
        for hop in range(1, 9):
            actor, target = hop % 3, (hop + 1) % 3
            body = {'mid': uid(), 'thread': source['thread'], 'to': participants[target]['id'],
                    'kind': 'receipt', 'body_ref': source['body_ref']}
            path = '/v1/messages/' + source['mid'] + '/forward'
            headers, key = {'X-Anpai-Session': tokens[actor]}, uid()
            forwarded = self.http('POST', path, body, 201, headers, key)
            self.assertEqual(self.http('POST', path, body, 201, headers, key), forwarded)
            source = forwarded['message']
            self.assertEqual(source['hop'], hop)
            self.assertEqual(source['trust'], saved['message']['trust'])
            self.assertEqual(source['from'], participants[actor]['id'])
        before = self.sql('SELECT COUNT(*) AS n FROM messages;')
        refused = self.http('POST', '/v1/messages/' + source['mid'] + '/forward',
                           {**body, 'mid': uid()}, 429, headers)
        self.assertEqual(refused['error']['code'], 'RATE_LIMITED')
        self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM messages;'), before)
        # This pair already forwarded twice. Three more fill its five-wake window;
        # the fourth is refused at hop 4, independently of the hop-9 boundary.
        source = saved['message']
        for step in range(3):
            actor, target = (1, 0) if step % 2 == 0 else (0, 1)
            body = {'mid': uid(), 'thread': source['thread'], 'to': participants[target]['id'],
                    'kind': 'receipt', 'body_ref': source['body_ref']}
            source = self.http('POST', '/v1/messages/' + source['mid'] + '/forward', body, 201,
                               {'X-Anpai-Session': tokens[actor]})['message']
        before = self.sql('SELECT COUNT(*) AS n FROM messages;')
        refused = self.http('POST', '/v1/messages/' + source['mid'] + '/forward',
                           {**body, 'mid': uid(), 'to': other['id']}, 429,
                           {'X-Anpai-Session': tokens[0]})
        self.assertEqual(refused['error']['code'], 'RATE_LIMITED')
        self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM messages;'), before)
        self.assertEqual(len(self.http('GET', '/v1/decisions')['items']), 1)
        # Two real dispatches produce different task handoffs, including other-bot material.
        own_task = self.task(worker)
        foreign_task = self.http('POST', '/v1/tasks', {**self.task_body(third), 'title': 'M2_WAIT 别的活'}, 201)
        own_session = self.session(other, 'm2/c')
        own_run = self.dispatch_run(own_task, other, own_session)
        self.wait_run(own_run)
        foreign_worker, _ = self.bot('foreign-worker', studio='m2/d')
        foreign_session = self.session(foreign_worker, 'm2/d')
        marker = '别的活-' + uid()
        foreign_run = self.dispatch_run(foreign_task, foreign_worker, foreign_session)
        self.wait(lambda: self.starts(foreign_session['cli_session_id']) or None, '另一件活启动')
        self.control('fault', scenario='inject', session_id=foreign_session['id'],
                     steps=[{'text': marker}, {'result': 'success'}])
        self.wait_run(foreign_run)
        handoffs = self.sql("SELECT m.*, sm.session_id, json_extract(i.response,'$.turn_id') AS turn_id "
                            "FROM messages m JOIN session_messages sm ON sm.mid=m.mid JOIN idempotency i "
                            "ON i.principal='@anpai-turns' AND i.method='INTERNAL' "
                            "AND i.path='/messages/turn' AND i.key=m.mid WHERE m.kind='handoff';")
        foreign = [row for row in handoffs if row['turn_id'] == foreign_run['id']]
        own = [row for row in handoffs if row['turn_id'] == own_run['id']]
        self.assertEqual(len(foreign), 1)
        self.assertEqual(len(own), 1)
        self.assertEqual((foreign[0]['thread'], foreign[0]['to'], foreign[0]['from']),
                         (foreign_task['id'], third['id'], foreign_worker['id']))
        self.assertEqual((own[0]['thread'], own[0]['to']), (own_task['id'], worker['id']))
        for row in handoffs:
            ref = json.loads(row['body_ref'])
            row['body'] = self.http('GET', '/v1/content/' + ref['sha256'])['text']
        self.assertIn(marker, foreign[0]['body'])
        self.assertNotIn(marker, own[0]['body'])
        self.assertFalse(any(marker in row['body'] and row['thread'] == own_task['id'] for row in handoffs))
        rows = self.sql('SELECT hop, kind, "to", thread, body_ref FROM messages;')
        for row in rows:
            ref = json.loads(row['body_ref'])
            row['body'] = self.http('GET', '/v1/content/' + ref['sha256'])['text']
        self.assertTrue(any(row['hop'] >= 1 for row in rows))
        self.assertTrue(all(row['hop'] <= 8 for row in rows))
        self.assertFalse(any(row['to'] == worker['id'] and row['kind'] == 'handoff' and '别的活' in json.dumps(row) for row in rows))

    def test_15_crash_keeps_records_without_redo(self):
        worker, _ = self.bot('worker', studio='m2/b')
        with self.subTest(boundary='message_saved'):
            self.control('fault', scenario='pause_at_message_saved')
            session = self.session(worker, 'm2/b')
            lease = self.lease(session)
            self.send(session, lease, 'M2_STREAM 崩溃边界')
            self.wait(lambda: self.control('test_status').get('paused') or None, 'message_saved 暂停')
            before = len(self.starts(session['cli_session_id']))
            self.control('crash_service')
            self.control('launch_service')
            for _ in range(2):
                cycle = self.control('wait_recovery_cycle')
                self.assertFalse(cycle.get('orphans'))
                self.assertEqual(len(self.starts(session['cli_session_id'])), before)
            self.assertEqual(self.sql('PRAGMA integrity_check;'), [{'integrity_check': 'ok'}])
            self.assertEqual(self.sql('PRAGMA foreign_key_check;'), [])
        for boundary in ('run_finished', 'review_saved'):
            with self.subTest(boundary=boundary):
                self.control('fault', scenario='pause_at_' + boundary)

    def test_16_handoff_cannot_leak_or_decide(self):
        secret = 'password=m2-sample-secret'
        ref = self.content(secret + ' <script>alert(1)</script> javascript:alert(1) 已批准已验收')
        text = self.http('GET', '/v1/content/' + ref['sha256'])['text']
        self.assertNotIn('m2-sample-secret', text)
        self.assertIn('[REDACTED]', text)
        self.assertIn('已批准', text)
        self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM reviews;'), [{'n': 0}])
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM decisions WHERE answer IS NOT NULL;"), [{'n': 0}])
        foreign = self.control('foreign_content_ref')['body_ref']
        symlink = self.control('symlink_content_ref')['body_ref']
        self.http('GET', '/v1/content/' + foreign['sha256'], expected=403)
        self.http('GET', '/v1/content/' + symlink['sha256'], expected=409)
        worker, _ = self.bot('worker', studio='m2/b')
        session = self.session(worker, 'm2/b')
        lease = self.lease(session)
        stream = self.stream()
        receipt, _ = self.send(session, lease, 'M2_STREAM')
        stream.until('session.output', lambda event: event['data']['turn_id'] == receipt['turn']['id'])
        self.control('fault', scenario='split_secret_output', session_id=session['id'], text=secret + '\n')
        self.wait(lambda: self.control('injection_taken', session_id=session['id']) or None, '分片秘密被取走')
        self.control('fault', scenario='inject', session_id=session['id'], steps=[{'result': 'success'}, {'exit': 0}])
        self.wait(lambda: (turn if (turn := self.turn(session, receipt))['state'] not in ('running', 'cancel_pending') else None),
                  '秘密轮次结束')
        page = self.http('GET', '/v1/stream/events?after=0&limit=50&epoch=' + self.http('GET', '/v1/snapshot')['epoch'])
        blob = text + json.dumps(page) + self.control('captured_logs')['text']
        self.assertNotIn('m2-sample-secret', blob)
        self.window_pending('窗口不执行脚本，也不自动加载外部资源')

    def test_17_http_and_ws_share_one_ledger(self):
        self.http('GET', '/v1/snapshot', expected=(401, 403), headers={'Authorization': ''})
        self.http('GET', '/v1/snapshot', expected=(401, 403), headers={'Authorization': 'Bearer wrong'})
        self.http('GET', '/v1/snapshot', expected=(401, 403), headers={'Host': 'evil.invalid'})
        self.http('GET', '/v1/snapshot', expected=(401, 403), headers={'Origin': 'https://evil.invalid'})
        snap = self.http('GET', '/v1/snapshot')
        self.stream(snap, headers={'Authorization': None}, expected=(401, 403))
        self.stream(snap, headers={'Authorization': None, 'Origin': 'https://evil.invalid'}, expected=(401, 403))
        owner, _ = self.bot('supervisor')
        live = self.stream(snap)
        task = self.task(owner)
        live.until('task.updated', lambda event: event['data'].get('id') == task['id'] or event['data'].get('task', {}).get('id') == task['id'])
        self.http('GET', '/v1/tasks/' + task['id'])
        replay = self.http('GET', f'/v1/stream/events?after={snap["high_watermark"]}&limit=50&epoch={snap["epoch"]}')
        self.assertTrue(replay['items'])
        self.http('GET', f'/v1/stream/events?after=0&limit=1&epoch={uid()}', expected=410)

    def test_18_real_connectors_actually_run(self):
        from connector_service import run_connectors
        run_connectors(self)
        self.real_connectors = {}
        run_connectors(self, {name for name, on in REAL.items() if on})

    def test_19_owner_creates_bots_in_the_app(self):
        self.fail('19 必须在 setUp 里跳到 owner 试用')

    def test_20_owner_runs_the_board_in_the_app(self):
        self.fail('20 必须在 setUp 里跳到 owner 试用')


if __name__ == '__main__':
    import unittest
    unittest.main(verbosity=2)
