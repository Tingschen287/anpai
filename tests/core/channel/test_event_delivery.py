import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.channel import Channel
from core.store import Store, StoreError


class EventDeliveryTests(unittest.TestCase):
    def test_message_and_link_commit_once_or_both_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            with Store(Path(directory) / 'ledger.sqlite') as store:
                store.create_bot('lead', 'Lead', {})
                store.create_session('s', 'lead', 'fake', 'event', '/synthetic')
                ref = {'path': 'content/synthetic', 'sha256': hashlib.sha256(b'summary').hexdigest()}
                store.put_content(ref['sha256'], ref['path'], 'p')
                store.record_event('e', 'synthetic', 'u', ref, 'k', 'external')
                store.route_event('e', 'wake', links=[{'bot_id': 'lead'}])
                channel = Channel(store)
                with patch.object(store, 'link_event', side_effect=StoreError('CONFLICT')):
                    with self.assertRaises(StoreError):
                        channel.deliver_event('e', 's', ref)
                self.assertEqual(store.list_messages('s')['items'], [])
                first = channel.deliver_event('e', 's', ref)
                self.assertEqual(first, channel.deliver_event('e', 's', ref))
                self.assertEqual(len(store.list_messages('s')['items']), 1)
                self.assertEqual(first['message']['trust'], 'external')
                self.assertEqual(store.get_event('e')['links'][-1]['message_id'], first['message']['mid'])
            with Store(Path(directory) / 'ledger.sqlite') as reopened:
                self.assertEqual(first, Channel(reopened).deliver_event('e', 's', ref))
                self.assertEqual(len(reopened.list_messages('s')['items']), 1)


if __name__ == '__main__':
    unittest.main()
