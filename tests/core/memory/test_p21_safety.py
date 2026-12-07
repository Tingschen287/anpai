"""Safety properties of the shared-memory batch journal using a synthetic ledger."""
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.memory.batch import AFTER_WRITE, BatchError, Interrupted, area, undo, verify, write_all
from core.memory.workspace import capture
from core.store import Store, StoreError
from core.store.memory_batch import MemoryBatches
from core.testing import m5_memory
from core.testing.control import ControlServer, call


class BatchSafetyTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix='p21-safety-'))
        self.root = Path(temp)
        self.folder = area(self.root, create=True)
        self.store = self.enterContext(Store(self.root / 'ledger.sqlite'))
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.journal = MemoryBatches(self.store)
        self.preview = 'a' * 64
        self.content = b'synthetic approved memory\n'
        self.sha = hashlib.sha256(self.content).hexdigest()
        self.path = '03.knowledge/memory/one.md'
        self.item = {'seq': 1, 'item_id': self.sha, 'path': self.path, 'sha256': self.sha,
                     'kind': 'preference', 'source': 'memory/one.md', 'existed': False,
                     'prior_sha256': None, 'prior_mode': None}
        self.action = {'target': {'kind': 'core'}, 'action': 'memory_propose',
                       'arguments': {'preview_id': self.preview, 'items': [self.sha]}}
        self.store.create_decision('d1', 'confirm', ['approve', 'reject'], 'reject',
                                   action=self.action, action_approve_option='approve')
        self.store.create_action_invocation('a1', 'owner', self.action['target'], self.action['action'],
                                            self.action['arguments'], effect='local', outcome='decision',
                                            status='awaiting_decision', shadow=True, decision_id='d1')

    def approve(self, *, outcome='allow', answer='approve'):
        self.store.answer_decision('d1', answer, 'owner', 'mac_signed')
        proof = 'approval' if answer == 'approve' else 'denial'
        if proof == 'denial':
            self.store.register_owner('owner')
        self.store.record_gate_check('a1', outcome, shadow=True, decision_id='d1', decision_proof=proof,
                                     status='shadowed' if outcome == 'allow' else 'denied')

    def stage(self, **changes):
        self.journal.stage('batch', decision_id='d1', preview_id=self.preview,
                           principal='owner', items=[{**self.item, **changes}])

    def write(self, checkpoint=lambda name: None):
        write_all(self.folder, 'batch', self.journal.items('batch'), self.journal,
                  lambda item: self.content, checkpoint)

    def test_no_write_can_be_staged_before_human_approval_and_gate_recheck(self):
        with self.assertRaises(StoreError):
            self.stage()
        self.assertEqual(self.journal.list(), [])
        self.store.answer_decision('d1', 'approve', 'owner', 'mac_signed')
        with self.assertRaises(StoreError):
            self.stage()
        self.assertEqual(self.journal.list(), [])

    def test_rejected_approval_and_wrong_selection_are_refused(self):
        self.approve(outcome='deny')
        with self.assertRaises(StoreError):
            self.stage()
        self.assertEqual(self.journal.list(), [])

    def test_approved_items_are_bound_to_decision_and_content(self):
        self.approve()
        for changes in ({'item_id': 'f' * 64}, {'sha256': 'f' * 64}, {'seq': '../escape'}):
            with self.subTest(changes=changes), self.assertRaises(StoreError):
                self.stage(**changes)
        self.stage()
        self.assertEqual(self.journal.get('batch')['state'], 'approved')

    def test_pending_items_cannot_be_marked_as_a_successful_batch(self):
        self.approve()
        self.stage()
        self.journal.start('batch')
        with self.assertRaises(StoreError):
            self.journal.finish('batch', 'done')
        self.assertEqual(self.journal.get('batch')['state'], 'writing')

    def test_same_content_created_after_snapshot_is_not_claimed_or_removed(self):
        self.approve()
        self.stage()
        self.journal.start('batch')
        target = self.folder / 'one.md'
        target.write_bytes(self.content)
        inode = target.stat().st_ino
        with self.assertRaises(BatchError):
            self.write()
        self.assertEqual(target.stat().st_ino, inode)
        self.assertIsNone(self.journal.index_row(self.path))
        self.journal.finish('batch', 'failed')
        with self.assertRaises(BatchError):
            undo(self.folder, 'batch', self.journal.items('batch'), self.journal)
        self.assertEqual(target.read_bytes(), self.content)

    def test_real_half_write_is_recorded_and_can_be_rolled_back_without_replay(self):
        self.approve()
        self.stage()
        self.journal.start('batch')
        def fail(name):
            self.assertEqual(name, AFTER_WRITE)
            raise Interrupted(name)
        with self.assertRaises(Interrupted):
            self.write(fail)
        saved = self.journal.get('batch')
        self.assertEqual((saved['state'], saved['items'][0]['state']), ('writing', 'pending'))
        self.assertTrue(verify(self.folder, saved['items'])[0]['matches'])
        self.assertEqual(self.journal.recover(), 1)
        self.assertEqual((self.journal.get('batch')['state'], self.journal.pending()), ('unknown', None))
        result = undo(self.folder, 'batch', self.journal.items('batch'), self.journal)
        self.journal.rollback('batch', result['items'])
        self.assertFalse((self.folder / 'one.md').exists())
        self.assertEqual(self.journal.index_entries(), [])
        self.assertEqual(self.journal.get('batch')['auto_replays'], 0)

    def test_replaced_file_is_not_deleted_even_if_contents_match(self):
        self.approve()
        self.stage()
        self.journal.start('batch')
        with self.assertRaises(Interrupted):
            self.write(lambda _: (_ for _ in ()).throw(Interrupted()))
        self.journal.recover()
        target = self.folder / 'one.md'
        alternate = self.folder / 'alternate.md'
        alternate.write_bytes(self.content)
        alternate.replace(target)
        with self.assertRaises(BatchError):
            undo(self.folder, 'batch', self.journal.items('batch'), self.journal)
        self.assertEqual(target.read_bytes(), self.content)
        self.assertEqual(self.journal.get('batch')['state'], 'unknown')

    def test_competing_file_created_during_write_is_never_overwritten(self):
        self.approve()
        self.stage()
        self.journal.start('batch')
        target = self.folder / 'one.md'
        def competitor(*args, **kwargs):
            target.write_bytes(b'synthetic competing file\n')
            raise FileExistsError()
        with patch('core.memory.batch.os.link', side_effect=competitor), self.assertRaises(BatchError):
            self.write()
        self.assertEqual(target.read_bytes(), b'synthetic competing file\n')
        self.assertIsNone(self.journal.index_row(self.path))

    def test_rollback_cannot_claim_success_without_a_complete_inspection_report(self):
        self.approve()
        self.stage()
        self.journal.start('batch')
        self.write()
        self.journal.finish('batch', 'done')
        with self.assertRaises(StoreError):
            self.journal.rollback('batch', [])
        self.assertEqual(self.journal.get('batch')['state'], 'done')
        self.assertEqual(self.journal.index_row(self.path)['batch_id'], 'batch')

    def test_control_socket_arms_fault_and_hits_after_the_file_is_written(self):
        self.approve()
        self.stage()
        self.journal.start('batch')
        backend = SimpleNamespace()
        control = SimpleNamespace(backend=backend, commands={}, observers={}, idle_checks=[])
        m5_memory.install(control)
        socket = self.root / 'control.sock'
        server = ControlServer(socket, lambda request: control.commands['fault'](
            self.root, name=request['name'], hits=request['hits'])).start()
        self.addCleanup(server.close)
        reply = call(socket, {'name': AFTER_WRITE, 'hits': 1})
        self.assertTrue(reply['ok'], reply)
        with self.assertRaises(Interrupted):
            self.write(backend.memory_checkpoint)
        self.assertEqual(control.observers['faults'](self.root, name=AFTER_WRITE), [{'hits': 1}])
        self.assertEqual((self.folder / 'one.md').read_bytes(), self.content)
        self.assertEqual((self.journal.get('batch')['state'], self.journal.items('batch')[0]['state']),
                         ('writing', 'pending'))


    def test_stage_refuses_a_workspace_other_than_the_reviewed_one(self):
        self.approve()
        reviewed = capture(self.root)
        other = self.root / 'other'
        other.mkdir()
        self.journal.bind_origin('decision', 'd1', reviewed)
        with self.assertRaises(StoreError) as error:
            self.journal.stage('batch', decision_id='d1', preview_id=self.preview,
                               principal='owner', items=[self.item], origin=capture(other))
        self.assertEqual(error.exception.code, 'CONFLICT')
        self.assertEqual(self.journal.list(), [])
        self.assertEqual(self.journal.index_entries(), [])


if __name__ == '__main__':
    unittest.main()
