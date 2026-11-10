"""Forwarding refusals retain their decision without delivering another message."""
from core.backend.events import rows
from core.backend.sessions import save_text
from core.channel import Actor, Channel
from test_tasks import TaskFixture


class ForwardTests(TaskFixture):
    def test_wake_refusal_commits_once_and_idempotent_retry_keeps_it(self):
        sender, target = self.bot('sender'), self.bot('target')
        _, headers = self.session(sender)
        session, _ = self.session(target)
        body = {'mid': 'source', 'thread': 'thread', 'to': target['id'], 'kind': 'receipt',
                'body_ref': save_text(self.backend, 'receipt', 'local')}
        source = Channel(self.store).deliver(body, actor=Actor.from_bot(self.store, sender['id']),
                                             session_id=session['id'])['message']
        for index in range(5):
            body = {**body, 'mid': 'forward-' + str(index)}
            status, receipt = self.call('post_messages_mid_forward', body, headers=headers, mid=source['mid'])
            self.assertEqual(status, 201)
            source = receipt['message']
        body = {**body, 'mid': 'refused'}
        refusal = self.call('post_messages_mid_forward', body, headers=headers, mid=source['mid'], key='limit')
        self.assertEqual((refusal[0], refusal[1]['error']['code']), (429, 'RATE_LIMITED'))
        self.assertEqual(len(rows(self.store, 'SELECT mid FROM messages')), 6)
        self.assertEqual(len(self.store.list_decisions()), 1)
        self.assertEqual(self.call('post_messages_mid_forward', body, headers=headers,
                                   mid=source['mid'], key='limit'), refusal)
        self.assertEqual(self.call('post_messages_mid_forward', {**body, 'mid': 'another'},
                                   headers=headers, mid=source['mid'])[0], 429)
        self.assertEqual(len(rows(self.store, 'SELECT mid FROM messages')), 6)
        self.assertEqual(len(self.store.list_decisions()), 1)
