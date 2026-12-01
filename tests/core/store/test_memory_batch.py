"""P21 durable batch journal: approval, ownership, recovery and index rollback."""
import hashlib
import tempfile
import unittest
from pathlib import Path

from core.store import Store, StoreError
from core.store.memory_batch import MemoryBatches, entry_id

A, B, C = (hashlib.sha256(bytes([number])).hexdigest() for number in (1, 2, 3))
PATHS = ('03.knowledge/memory/preference.md', '03.knowledge/memory/correction.md',
         '03.knowledge/memory/other.md')


class MemoryBatchStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.tmp) / 'ledger.sqlite3'
        self.store = Store(self.path, epoch='test')
        self.addCleanup(lambda: self.store.close())
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.journal = MemoryBatches(self.store)

    def reopen(self):
        self.store.close()
        self.store = Store(self.path, epoch='test')
        self.journal = MemoryBatches(self.store)

    def item(self, seq, item_id, path, **changes):
        return {'seq': seq, 'item_id': item_id, 'path': path, 'sha256': item_id, 'kind': 'preference',
                'source': f'memory/{seq}.md', 'existed': False, 'prior_sha256': None, 'prior_mode': None, **changes}

    def stage(self, batch_id='batch', items=None, decision_id='decision-1'):
        items = items or [self.item(1, A, PATHS[0])]
        preview_id = 'f' * 64
        action = {'target': {'kind': 'core'}, 'action': 'memory_propose',
                  'arguments': {'preview_id': preview_id, 'items': [item['item_id'] for item in items]}}
        try:
            self.store.get_decision(decision_id)
        except StoreError as error:
            if error.code != 'NOT_FOUND':
                raise
            self.store.create_decision(decision_id, 'confirm', ['yes', 'no'], 'no', action=action,
                                       action_approve_option='yes')
            self.store.create_action_invocation('invocation-' + decision_id, 'owner', action['target'], action['action'],
                                                action['arguments'], effect='local', outcome='decision',
                                                status='awaiting_decision', shadow=True, decision_id=decision_id)
            self.store.answer_decision(decision_id, 'yes', 'owner', 'mac_signed')
            self.store.record_gate_check('invocation-' + decision_id, 'allow', shadow=True,
                                         decision_id=decision_id, decision_proof='approval', status='shadowed')
        self.journal.stage(batch_id, decision_id=decision_id, preview_id=preview_id, principal='owner', items=items)
        return self.journal.get(batch_id)

    def written(self, batch, seq, *, existing=False):
        if not existing:
            self.journal.intent(batch, seq, 11, seq + 100)
        self.journal.written(batch, seq)

    def test_a_ledger_without_the_tables_reads_empty_and_recovers_nothing(self):
        self.assertEqual((self.journal.pending(), self.journal.list(), self.journal.index_entries(),
                          self.journal.index_row(PATHS[0]), self.journal.recover()), (None, [], [], None, 0))
        for read in (lambda: self.journal.get('missing'), lambda: self.journal.items('missing'),
                     lambda: self.journal.rollback('missing', [])):
            with self.assertRaises(StoreError) as caught:
                read()
            self.assertEqual(caught.exception.code, 'NOT_FOUND')

    def test_staging_keeps_the_existing_target_and_index_snapshot(self):
        self.journal.register(PATHS[0], sha256=A, kind='existing')
        batch = self.stage(items=[self.item(1, A, PATHS[0], existed=True, prior_sha256=A, prior_mode=0o600),
                                  self.item(2, B, PATHS[1])])
        self.assertEqual((batch['state'], batch['auto_replays'], batch['decision_id']), ('approved', 0, 'decision-1'))
        first, second = batch['items']
        self.assertEqual((first['state'], first['existed'], first['prior_sha256'], first['prior_mode'],
                          first['prior_index']['kind'], first['prior_index']['sha256']),
                         ('pending', True, A, 0o600, 'existing', A))
        self.assertEqual((second['state'], second['existed'], second['prior_index']), ('pending', False, None))
        self.assertEqual(self.journal.index_row(PATHS[0])['id'], entry_id(PATHS[0]))
        with self.assertRaises(StoreError):
            self.stage()
        self.assertEqual((self.journal.pending()['id'], self.journal.by_decision('decision-1')[0]['id']),
                         ('batch', 'batch'))

    def test_the_write_bracket_journals_each_file_with_its_index_row(self):
        self.stage(items=[self.item(1, A, PATHS[0]), self.item(2, B, PATHS[1], kind='correction')])
        self.assertEqual(self.journal.start('batch')['state'], 'writing')
        self.written('batch', 1)
        self.written('batch', 2)
        row = self.journal.index_row(PATHS[0])
        self.assertEqual((row['id'], row['sha256'], row['batch_id'], row['item_id'], row['kind']),
                         (entry_id(PATHS[0]), A, 'batch', A, 'preference'))
        self.assertEqual([item['state'] for item in self.journal.items('batch')], ['written', 'written'])
        self.assertEqual(self.journal.finish('batch', 'done')['state'], 'done')
        for again in (lambda: self.journal.start('batch'), lambda: self.journal.written('batch', 1),
                      lambda: self.journal.finish('batch', 'failed')):
            with self.assertRaises(StoreError):
                again()
        self.assertEqual([row['path'] for row in self.journal.index_entries()], sorted(PATHS[:2]))

    def test_recovery_marks_a_writing_batch_unknown_and_never_replays(self):
        self.stage()
        self.journal.start('batch')
        self.reopen()
        self.assertEqual(self.journal.recover(), 1)
        batch = self.journal.get('batch')
        self.assertEqual((batch['state'], batch['auto_replays'], batch['items'][0]['state']), ('unknown', 0, 'pending'))
        self.assertEqual((self.journal.recover(), self.journal.pending()), (0, None))
        with self.assertRaises(StoreError):
            self.journal.start('batch')
        with self.assertRaises(StoreError):
            self.journal.finish('batch', 'done')

    def test_rollback_preserves_existing_and_other_batch_index_rows(self):
        self.journal.register(PATHS[0], sha256=A, kind='existing')
        self.stage(items=[self.item(1, A, PATHS[0], existed=True, prior_sha256=A), self.item(2, B, PATHS[1])])
        self.journal.start('batch')
        self.written('batch', 1, existing=True)
        self.written('batch', 2)
        self.journal.finish('batch', 'done')
        self.stage('later', [self.item(1, C, PATHS[2])], decision_id='decision-2')
        self.journal.start('later')
        self.written('later', 1)
        self.journal.finish('later', 'done')
        report = [{'seq': 1, 'path': PATHS[0], 'action': 'kept_existing'},
                  {'seq': 2, 'path': PATHS[1], 'action': 'removed'}]
        batch = self.journal.rollback('batch', report)
        self.assertEqual((batch['state'], batch['detail']), ('rolled_back', report))
        self.assertEqual((self.journal.index_row(PATHS[0])['sha256'], self.journal.index_row(PATHS[0])['batch_id']),
                         (A, None))
        self.assertIsNone(self.journal.index_row(PATHS[1]))
        self.assertEqual(self.journal.index_row(PATHS[2])['batch_id'], 'later')
        with self.assertRaises(StoreError):
            self.journal.rollback('batch', report)

    def test_cannot_claim_another_batch_or_register_over_its_index(self):
        self.stage()
        self.journal.start('batch')
        self.written('batch', 1)
        self.journal.finish('batch', 'done')
        with self.assertRaises(StoreError):
            self.stage('later', [self.item(1, A, PATHS[0], existed=True, prior_sha256=A)], 'decision-2')
        with self.assertRaises(StoreError):
            self.journal.register(PATHS[0], sha256=A, kind='existing')
        self.assertEqual(self.journal.index_row(PATHS[0])['batch_id'], 'batch')

    def test_failure_keeps_details_and_rollback_drops_only_owned_index(self):
        self.stage()
        self.journal.start('batch')
        self.written('batch', 1)
        self.assertEqual(self.journal.finish('batch', 'failed', detail={'error': 'synthetic'})['detail'],
                         {'error': 'synthetic'})
        self.journal.rollback('batch', [{'seq': 1, 'path': PATHS[0], 'action': 'removed'}])
        self.assertEqual(self.journal.index_entries(), [])


if __name__ == '__main__':
    unittest.main()
