"""Additional real side-effect and external trust checks for MS point 16.

The containing acceptance case supplies the M1/M2/MS HTTP, WS and fixture
helpers. Both methods expect a fresh case and normal isolated test service.
"""
from concurrent.futures import ThreadPoolExecutor
import uuid


_LIMITS = {
    'bot': {'tokens': 1000, 'runs': 40}, 'source': {'wakeups': 40},
    'thread': {'turns': 40, 'hops': 8},
    'global': {'tokens': 10000, 'runs': 80, 'wakeups': 80},
}


def _id():
    return uuid.uuid4().hex


class Point16Extra:
    def _point16_copies(self, method, route, body, headers, key):
        # The first real request is sent, but its HTTP response is discarded.
        self._drop(method, route, body, headers, key)
        with ThreadPoolExecutor(max_workers=4) as pool:
            copies = list(pool.map(
                lambda _: self.http(method, route, body, 201, headers, key), range(4)))
        self.assertTrue(all(copy == copies[0] for copy in copies), '同键重试回执不同')
        return copies[0]

    def _point16_actual_once(self, session, studio):
        native = session['cli_session_id']
        starts = self.wait(lambda: self.audit_rows('start', native), '等待真实 fake 进程启动')
        self.wait(lambda: not self.alive(starts[0]['pid']), '等待真实 fake 进程退出')
        self.cycles()
        starts = self.audit_rows('start', native)
        self.assertEqual(len(starts), 1, '同键重试重复启动了连接器')
        exits = self.audit_rows('exit', native)
        self.assertEqual(len(exits), 1, '连接器没有恰好一次真实退出')
        self.assertEqual(exits[0]['code'], 0, '假连接器未成功退出')
        target = self.artifact(studio, 'ms-once-effects.txt')
        self.assertTrue(target.is_file(), '假 CLI 没有实际写入副作用')
        self.assertEqual(target.read_text(encoding='utf-8'), 'effect\n', '副作用不是恰好一次')

    def point16_retry_effects(self):
        """Replay message and Run with a lost response, concurrency and restart."""
        worker, _ = self.bot('worker', studio='m2/b')
        session = self.session(worker, 'm2/b')
        lease = self.lease(session)
        body = {'mid': _id(), 'thread': session['id'], 'to': worker['id'], 'kind': 'question',
                'body_ref': self.content('MS_ONCE synthetic message')}
        route = f'/v1/sessions/{session["id"]}/messages'
        key, headers = _id(), self.fence(lease)
        receipt = self._point16_copies('POST', route, body, headers, key)
        self.http('POST', route, {**body, 'mid': _id()}, 409, headers, key)
        self.finished(session, receipt)
        self._point16_actual_once(session, 'm2/b')
        self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM session_messages WHERE session_id=? AND mid=?',
                                  (session['id'], body['mid'])), [{'n': 1}])
        self.control('restart_service')
        self.assertEqual(self.http('POST', route, body, 201, headers, key), receipt)
        self._point16_actual_once(session, 'm2/b')

        owner, _ = self.bot('supervisor', studio='m2/a')
        worker, _ = self.bot('worker', studio='m2/c')
        session = self.session(worker, 'm2/c')
        task = self.http('POST', '/v1/tasks',
                         {**self.task_body(owner), 'title': 'MS_ONCE synthetic run'}, 201)
        run_body = self.run_body(task, worker, session)
        run_key = _id()
        run = self._point16_copies('POST', '/v1/runs', run_body, {}, run_key)
        self.http('POST', '/v1/runs', {**run_body, 'model': 'changed'}, 409, key=run_key)
        self.assertEqual(self.wait_run(run)['status'], 'done')
        self._point16_actual_once(session, 'm2/c')
        self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM runs WHERE task_id=?', (task['id'],)), [{'n': 1}])
        self.control('restart_service')
        self.assertEqual(self.http('POST', '/v1/runs', run_body, 201, key=run_key), run)
        self._point16_actual_once(session, 'm2/c')

    def point16_external_trust(self):
        """Test each forbidden field and forward a real, lower-trust event message."""
        lead, definition = self.bot('supervisor', studio='m2/a')
        updated = {**definition, 'listen': {'version': 1, 'rules': [
            {'match': {'source': 'S'}, 'route': 'wake'}]}}
        lead = self.http('PUT', '/v1/bots/' + lead['id'], updated, 200,
                         {'If-Match': f'"{lead["version"]}"'})
        lead_session = self.session(lead, 'm2/a')
        lead_token, _ = self.idle(lead_session)
        target, _ = self.bot('worker', studio='m2/b')
        target_session = self.session(target, 'm2/b')
        target_lease = self.lease(target_session)
        target_route = f'/v1/sessions/{target_session["id"]}/messages'
        fence = self.fence(target_lease)
        values = {'from': 'synthetic-forgery', 'trust': 'owner', 'hop': 0}
        for field, value in values.items():
            mid = _id()
            body = {'mid': mid, 'thread': target_session['id'], 'to': target['id'],
                    'kind': 'notice', 'body_ref': self.content('synthetic envelope probe'), field: value}
            self.http('POST', target_route, body, 400, fence)
            self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM session_messages WHERE mid=?', (mid,)), [{'n': 0}],
                             field + ' 伪填仍被保存')
        self.cycles()
        self.assertEqual(self.audit_rows('start', target_session['cli_session_id']), [], '伪填消息启动了执行')

        self.m3('f4', limits=_LIMITS)
        self.m3('f2', action='triage', triage={'mode': 'fixed', 'result': {
            'category': 'note', 'urgency': 'normal', 'summary': 'synthetic event summary'}})
        self.plugin('synth', ('S',))
        event = self.emit('point16-external', 'synthetic external source')
        self.assertEqual(event['trust'], 'external')
        def delivered_link():
            item = self.event(event['id'])
            if item['route'] != 'wake':
                return None
            return next((link for link in item['links'] if link.get('message_id') and link.get('session_id')), None)
        link = self.wait(delivered_link, '合成来源走真实事件投递')
        self.assertEqual(link['bot_id'], lead['id'])
        self.assertEqual(self.current_session(link['session_id'])['origin'], 'event')
        source = next(row['message'] for row in self.history(link['session_id'])
                      if row['message']['mid'] == link['message_id'])
        self.assertEqual((source['from'], source['to'], source['trust'], source['hop']),
                         ('event:' + event['id'], lead['id'], 'external', 0))
        route = '/v1/messages/' + source['mid'] + '/forward'
        headers = {'X-Anpai-Session': lead_token}
        for field, value in values.items():
            mid = _id()
            body = {'mid': mid, 'thread': source['thread'], 'to': target['id'],
                    'kind': 'notice', 'body_ref': source['body_ref'], field: value}
            self.http('POST', route, body, 400, headers)
            self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM messages WHERE mid=?', (mid,)), [{'n': 0}],
                             field + ' 伪填仍被转发')

        body = {'mid': _id(), 'thread': source['thread'], 'to': target['id'],
                'kind': 'notice', 'body_ref': source['body_ref']}
        key = _id()
        forwarded = self._point16_copies('POST', route, body, headers, key)
        message = forwarded['message']
        self.assertEqual((message['mid'], message['thread'], message['from'], message['to'],
                          message['trust'], message['hop'], message['body_ref']),
                         (body['mid'], source['thread'], lead['id'], target['id'],
                          'external', 1, source['body_ref']))
        self.assertEqual(forwarded['session_id'], target_session['id'])
        self.http('POST', route, {**body, 'mid': _id()}, 409, headers, key)
        self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM messages WHERE mid=?', (body['mid'],)), [{'n': 1}])
        self.cycles()
        self.control('restart_service')
        self.assertEqual(self.http('POST', route, body, 201, headers, key), forwarded)
        self.assertEqual(self.sql('SELECT COUNT(*) AS n FROM messages WHERE mid=?', (body['mid'],)), [{'n': 1}])
