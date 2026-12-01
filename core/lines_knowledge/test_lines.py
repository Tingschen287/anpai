"""Standing-line behavior through the ledger and event intake."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, ledger
from core.backend.m5_routes import record_event
from core.store import StoreError


def line_body(bot, source='daily', rules=None, trust='owner'):
    return {'name': 'line-' + bot, 'lead_bot': bot, 'handbook_dir': 'handbook/' + bot,
            'schedule': '0 1 * * *', 'inputs': {'version': 1, 'rules': rules if rules is not None else
                [{'match': {'source': source}, 'route': 'list'}]}, 'trust': trust}


class LineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(TemporaryDirectory())
        self.root = Path(self.tmp)
        self.open_backend()
        for bot in ('a', 'b'):
            self.store.create_bot(bot, bot, {'listen': {'version': 1, 'rules': []}, 'trust': 'owner'})

    def open_backend(self):
        is_new = not (self.root / 'data' / 'ledger.sqlite3').exists()
        self.store = ledger(self.root / 'data')
        if is_new:
            self.store.register_principal('local', 'human', 'mac_signed')
        self.backend = Backend(self.store, self.root / 'data')
        self.addCleanup(self.store.close)

    def call(self, operation, body=None, key='key', query=None, headers=None):
        return self.backend.handle(operation, {}, query or {}, body,
                                   {'Idempotency-Key': key, **(headers or {})})

    def create(self, body, key):
        return self.call('post_lines', body, key)[1]

    def receive(self, key, text='synthetic', source='daily', sender='source'):
        return self.backend.intake.receive(source=source, sender_id=sender, dedupe_key=key,
            raw_text=text, principal='local', source_receipt=partial(record_event, self.backend))

    def tasks(self):
        return self.call('get_tasks')[1]['items']

    def test_lines_roundtrip_pagination_and_idempotency(self):
        a, b = line_body('a'), line_body('b', source='else', trust='external')
        one = self.create(a, 'a')
        two = self.create(b, 'b')
        self.assertEqual(self.create(a, 'a'), one)
        with self.assertRaises(APIError) as error:
            self.create({**a, 'name': 'changed'}, 'a')
        self.assertEqual(error.exception.code, 'IDEMPOTENCY_CONFLICT')
        first = self.call('get_lines', query={'limit': '1'})[1]
        second = self.call('get_lines', query={'limit': '1', 'after': str(first['next_after'])})[1]
        self.assertEqual(first['items'], [one])
        self.assertEqual(second['items'], [two])
        self.assertIsNone(second['next_after'])
        self.assertEqual(self.call('get_lines', query={'bot': 'b'})[1]['items'], [two])
        self.assertEqual({k: one[k] for k in a}, a)
        self.assertEqual({k: two[k] for k in b}, b)

    def test_schema_permissions_and_missing_bot_rejected(self):
        a = line_body('a')
        for body in ({**a, 'inputs': {'version': 1, 'rules': [{'match': {}, 'route': 'list'}]}},
                     {**a, 'trust': 'colleague'}, {**a, 'extra': True}):
            with self.subTest(body=body), self.assertRaises(APIError):
                self.create(body, 'invalid')
        with self.assertRaises(APIError):
            self.call('post_lines', a, headers={'X-Anpai-Session': 'fixture'})
        with self.assertRaises(APIError) as missing:
            self.create(line_body('unknown'), 'missing')
        self.assertEqual(missing.exception.code, 'NOT_FOUND')
        self.assertEqual(self.call('get_lines')[1]['items'], [])

    def test_event_match_first_rule_ignore_and_restart(self):
        rules = [{'match': {'source': 'daily', 'sender_id': 'source', 'text_contains': 'skip'}, 'route': 'ignore'},
                 {'match': {'source': 'daily', 'sender_id': 'source', 'text_contains': 'yes'}, 'route': 'list'}]
        a = self.create(line_body('a', rules=rules), 'a')
        self.create(line_body('b', source='other'), 'b')
        self.receive('skip', text='skip yes')
        self.receive('wrong-sender', text='yes', sender='other')
        self.receive('case', text='YES')
        self.assertEqual(self.tasks(), [])
        first = self.receive('ok', text='yes')
        self.assertEqual(self.receive('ok', text='yes')['id'], first['id'])
        tasks = self.tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual((tasks[0]['line_id'], tasks[0]['owner_bot'], tasks[0]['graph_ref']),
                         (a['id'], 'a', None))
        self.assertFalse(tasks[0]['change'])
        self.store.close()
        self.open_backend()
        self.assertEqual(self.receive('ok', text='yes')['id'], first['id'])
        self.assertEqual(self.tasks(), tasks)

    def test_two_matching_lines_and_concurrent_replay_make_one_each(self):
        lines = [self.create(line_body(bot), bot) for bot in ('a', 'b')]
        with ThreadPoolExecutor(max_workers=4) as pool:
            events = list(pool.map(lambda _: self.receive('same'), range(8)))
        self.assertEqual(len({e['id'] for e in events}), 1)
        tasks = self.tasks()
        self.assertEqual({t['line_id'] for t in tasks}, {line['id'] for line in lines})
        self.assertEqual(len(tasks), 2)

    def test_failure_rolls_back_event_and_all_line_tasks(self):
        for bot in ('a', 'b'):
            self.create(line_body(bot), bot)
        create_task = self.store.create_task
        count = []
        def fail_second(*args, **kwargs):
            count.append(True)
            if len(count) == 2:
                raise StoreError('CONFLICT')
            return create_task(*args, **kwargs)
        with patch.object(self.store, 'create_task', side_effect=fail_second):
            with self.assertRaises(StoreError):
                self.receive('rollback')
        self.assertEqual(self.tasks(), [])
        self.assertEqual(self.store.list_events()['items'], [])
        self.receive('rollback')
        self.assertEqual(len(self.tasks()), 2)


if __name__ == '__main__':
    unittest.main()
