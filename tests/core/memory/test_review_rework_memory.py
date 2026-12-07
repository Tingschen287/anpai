"""Independent review regressions for workspace-bound memory batches."""
import unittest

import test_p21_batch as p21
import test_workspace_batch_origin as origin_fixture

from core.backend.sessions import save_text
from core.memory.workspace import capture, root as workspace
from core.store import StoreError
from core.store.memory_batch import MemoryBatches


class MemoryReviewReworkTests(unittest.TestCase):
    setUp = origin_fixture.WorkspaceBatchOriginTests.setUp
    open_store = origin_fixture.WorkspaceBatchOriginTests.open_store
    open_backend = origin_fixture.WorkspaceBatchOriginTests.open_backend
    open_service = origin_fixture.WorkspaceBatchOriginTests.open_service
    call = origin_fixture.WorkspaceBatchOriginTests.call
    action = origin_fixture.WorkspaceBatchOriginTests.action
    content = origin_fixture.WorkspaceBatchOriginTests.content
    preview = origin_fixture.WorkspaceBatchOriginTests.preview
    propose = origin_fixture.WorkspaceBatchOriginTests.propose
    answer = origin_fixture.WorkspaceBatchOriginTests.answer
    approve = origin_fixture.WorkspaceBatchOriginTests.approve
    rollback = origin_fixture.WorkspaceBatchOriginTests.rollback
    observe = origin_fixture.WorkspaceBatchOriginTests.observe
    settled = origin_fixture.WorkspaceBatchOriginTests.settled
    restart = origin_fixture.WorkspaceBatchOriginTests.restart
    mount = origin_fixture.WorkspaceBatchOriginTests.mount
    forget_batch_origin = origin_fixture.WorkspaceBatchOriginTests.forget_batch_origin
    control_call = p21.BatchTests.control_call

    def interrupted_a_then_done_b(self, *, queued=False):
        document_a = self.preview('rework-a')
        if queued:
            self.backend.memory_writer.drain = lambda: None
            action_a, items = self.propose(document_a, ('preference',), 'rework-a')
            self.assertEqual(self.answer(action_a['decision_id'], key='answer-rework-a')[0], 201)
            batch_a, = MemoryBatches(self.store).by_decision(action_a['decision_id'])
            batch_a = batch_a['id']
        else:
            self.control_call('fault', name=p21.FAULT, hits=1)
            batch_a, items = self.approve(document_a, ('preference',), 'rework-a')
            journal = MemoryBatches(self.store)
            self.assertEqual((journal.get(batch_a)['state'], journal.items(batch_a)[0]['state']),
                             ('writing', 'pending'))
            self.assertIsNone(journal.index_row(items[0]['path']))
            self.restart()
            self.assertEqual(MemoryBatches(self.store).get(batch_a)['state'], 'unknown')
        other = self.root / 'other-workspace'
        other.mkdir()
        self.mount(other, 'mount-rework-b')
        document_b = self.preview('rework-b')
        if queued:
            action_b, _ = self.propose(document_b, ('preference',), 'rework-b')
            self.assertEqual(self.answer(action_b['decision_id'], key='answer-rework-b')[0], 201)
            journal = MemoryBatches(self.store)
            batch_b, = journal.by_decision(action_b['decision_id'])
            batch_b = batch_b['id']
            self.assertEqual((journal.get(batch_a)['state'], journal.get(batch_b)['state']),
                             ('approved', 'approved'))
            self.backend.memory_writer.write(batch_b)
            self.backend.memory_writer.write(batch_a)
            self.assertEqual(journal.get(batch_a)['state'], 'failed')
        else:
            batch_b, _ = self.approve(document_b, ('preference',), 'rework-b')
        journal = MemoryBatches(self.store)
        relative = items[0]['path']
        path_a, path_b = self.root / 'workspace' / relative, other / relative
        self.assertEqual((path_a.read_bytes(), path_b.read_bytes()),
                         (p21.approved('preference'), p21.approved('preference')))
        self.assertEqual(journal.index_row(relative)['batch_id'], batch_b)
        return batch_a, batch_b, path_a, path_b, relative

    def assert_rollback_keeps_b(self, queued):
        batch_a, batch_b, path_a, path_b, relative = self.interrupted_a_then_done_b(queued=queued)
        journal = MemoryBatches(self.store)
        row = journal.index_row(relative)
        status, action, report = self.rollback(batch_a, 'rollback-rework-a')
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        self.assertEqual(report['items'][0]['action'], 'removed')
        self.assertFalse(path_a.exists())
        self.assertEqual(path_b.read_bytes(), p21.approved('preference'))
        self.assertEqual(journal.index_row(relative), row)
        self.assertEqual((journal.get(batch_a)['state'], journal.get(batch_b)['state']), ('rolled_back', 'done'))

    def test_interrupted_a_then_same_name_b_rolls_back_a_only(self):
        self.assert_rollback_keeps_b(False)

    def test_two_approved_batches_same_name_roll_back_a_only(self):
        self.assert_rollback_keeps_b(True)

    def test_unknown_index_owner_conflicts_and_keeps_both_files(self):
        batch_a, batch_b, path_a, path_b, relative = self.interrupted_a_then_done_b(queued=True)
        self.forget_batch_origin(batch_b)
        original = path_b.read_bytes()
        inode = path_b.stat().st_ino
        replacement = path_b.with_name('replacement.md')
        replacement.write_bytes(original)
        replacement.replace(path_b)  # same bytes, provably different inode
        self.assertNotEqual(path_b.stat().st_ino, inode)
        journal = MemoryBatches(self.store)
        before, row = journal.get(batch_a), journal.index_row(relative)
        status, body, _ = self.rollback(batch_a, 'rollback-owner-unknown')
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['code'], 'CONFLICT')
        self.assertEqual((path_a.read_bytes(), path_b.read_bytes()), (original, original))
        self.assertEqual((journal.get(batch_a), journal.index_row(relative)), (before, row))

    def test_unknown_old_batch_does_not_block_confirmed_other_workspace_read(self):
        document_a = self.preview('unbound-a')
        batch_a, items_a = self.approve(document_a, ('correction',), 'unbound-a')
        self.forget_batch_origin(batch_a)  # default workspace had no recorded mount
        old_path = self.root / 'workspace' / items_a[0]['path']
        old_row = MemoryBatches(self.store).index_row(items_a[0]['path'])
        other = self.root / 'other-workspace'
        other.mkdir()
        self.mount(other, 'mount-readable-b')
        document_b = self.preview('readable-b')
        batch_b, items_b = self.approve(document_b, ('preference',), 'readable-b')
        from core.memory.read import partition
        with self.assertLogs('core.memory.read', level='WARNING') as warnings:
            status, body = self.call('GET', '/v1/memory')
        self.assertEqual(status, 200, body)
        self.assertEqual([item['content_ref']['sha256'] for item in body['items']], [items_b[0]['id']])
        confirmed, unverified = partition(self.backend)
        self.assertEqual([row['path'] for row in confirmed], [items_b[0]['path']])
        self.assertEqual([row['path'] for row in unverified], [items_a[0]['path']])
        self.assertTrue(any('1 legacy entries awaiting workspace verification' in line for line in warnings.output))
        self.assertTrue(old_path.is_file())
        journal = MemoryBatches(self.store)
        self.assertEqual(journal.index_row(items_a[0]['path']), old_row)
        self.assertEqual(journal.index_row(items_b[0]['path'])['batch_id'], batch_b)

    def test_same_idempotency_key_replays_origin_conflict(self):
        document = self.preview('retry-conflict')
        batch_id, items = self.approve(document, ('preference',), 'retry-conflict')
        relocated = self.root / 'relocated-workspace'
        (self.root / 'workspace').rename(relocated)
        journal = MemoryBatches(self.store)
        before, index = journal.get(batch_id), journal.index_entries()
        responses = [self.rollback(batch_id, key)[:2] for key in ('same-key', 'same-key', 'new-key')]
        self.assertEqual([status for status, _ in responses], [409, 409, 409])
        self.assertEqual([body['error']['code'] for _, body in responses], ['CONFLICT'] * 3)
        self.assertEqual(responses[0][1]['error']['message'], responses[1][1]['error']['message'])
        self.assertEqual((journal.get(batch_id), journal.index_entries()), (before, index))
        self.assertTrue((relocated / items[0]['path']).is_file())

    def test_register_cannot_claim_same_hash_legacy_index_without_origin(self):
        original = self.shared / 'legacy.md'
        text = 'Synthetic legacy indexed entry\n'
        original.write_text(text)
        ref = save_text(self.backend, text, p21.LOCAL)
        relative = '03.knowledge/memory/legacy.md'
        journal = MemoryBatches(self.store)
        prior = journal.register(relative, sha256=ref['sha256'], kind='existing')
        self.assertIsNone(journal.origin('index', relative))
        other = self.root / 'other-workspace'
        duplicate = other / relative
        duplicate.parent.mkdir(parents=True)
        duplicate.write_text(text)
        self.mount(other, 'mount-register-b')
        with self.assertRaises(StoreError) as error:
            journal.register(relative, sha256=ref['sha256'], kind='existing', origin=capture(workspace(self.backend)))
        self.assertEqual(error.exception.code, 'CONFLICT')
        self.assertEqual(journal.index_row(relative), prior)
        self.assertIsNone(journal.origin('index', relative))
        self.assertEqual((original.read_text(), duplicate.read_text()), (text, text))

    def test_unbatched_legacy_index_is_separate_from_confirmed_entries(self):
        from core.memory.read import partition
        path = self.shared / 'legacy.md'
        text = 'Synthetic legacy unbatched memory\n'
        path.write_text(text)
        ref = save_text(self.backend, text, p21.LOCAL)
        journal = MemoryBatches(self.store)
        journal.register('03.knowledge/memory/legacy.md', sha256=ref['sha256'], kind='existing')
        other = self.root / 'other-workspace'
        other.mkdir()
        self.mount(other, 'mount-unbatched-b')
        document = self.preview('unbatched-b')
        _, items = self.approve(document, ('preference',), 'unbatched-b')
        with self.assertLogs('core.memory.read', level='WARNING'):
            status, body = self.call('GET', '/v1/memory')
        self.assertEqual(status, 200, body)
        self.assertEqual([row['content_ref']['sha256'] for row in body['items']], [items[0]['id']])
        confirmed, unverified = partition(self.backend)
        self.assertEqual([row['path'] for row in confirmed], [items[0]['path']])
        self.assertEqual([row['path'] for row in unverified], ['03.knowledge/memory/legacy.md'])
        self.assertTrue(path.is_file())

    def test_replaced_recorded_workspace_remains_a_read_conflict(self):
        document = self.preview('replaced-read')
        batch_id, items = self.approve(document, ('preference',), 'replaced-read')
        relocated = self.root / 'relocated-workspace'
        (self.root / 'workspace').rename(relocated)
        (self.root / 'workspace').mkdir()
        status, body = self.call('GET', '/v1/memory')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertTrue((relocated / items[0]['path']).is_file())
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'done')

    def test_foreign_unbatched_index_in_b_keeps_b_when_a_rolls_back(self):
        document = self.preview('foreign-unbatched-a')
        self.control_call('fault', name=p21.FAULT, hits=1)
        batch_a, items = self.approve(document, ('preference',), 'foreign-unbatched-a')
        self.restart()
        other = self.root / 'other-workspace'
        target_b = other / items[0]['path']
        target_b.parent.mkdir(parents=True)
        target_b.write_bytes(p21.approved('preference'))
        self.mount(other, 'mount-unbatched-index-b')
        self.control_call('index_existing', paths=[str(target_b)])
        journal = MemoryBatches(self.store)
        row = journal.index_row(items[0]['path'])
        self.assertIsNone(row['batch_id'])
        status, action, report = self.rollback(batch_a, 'rollback-foreign-unbatched')
        self.assertEqual((status, action['status'], report['items'][0]['action']), (201, 'succeeded', 'removed'))
        self.assertFalse((self.root / 'workspace' / items[0]['path']).exists())
        self.assertEqual(target_b.read_bytes(), p21.approved('preference'))
        self.assertEqual(journal.index_row(items[0]['path']), row)

    def test_replaced_a_file_is_never_removed_despite_confirmed_b_index(self):
        batch_a, _, path_a, path_b, relative = self.interrupted_a_then_done_b(queued=True)
        original = path_a.read_bytes()
        replacement = path_a.with_name('replacement.md')
        replacement.write_bytes(original)
        inode = path_a.stat().st_ino
        replacement.replace(path_a)
        self.assertNotEqual(path_a.stat().st_ino, inode)
        journal = MemoryBatches(self.store)
        before, row = journal.get(batch_a), journal.index_row(relative)
        status, body, _ = self.rollback(batch_a, 'rollback-replaced-a')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual((path_a.read_bytes(), path_b.read_bytes()), (original, original))
        self.assertEqual((journal.get(batch_a), journal.index_row(relative)), (before, row))

    def test_conflicting_foreign_index_in_same_workspace_is_not_marked_rolled_back(self):
        batch_a, batch_b, path_a, path_b, relative = self.interrupted_a_then_done_b(queued=True)
        journal = MemoryBatches(self.store)
        origin = journal.origin('batch', batch_a)
        with self.store._write():
            self.store._conn.execute("UPDATE memory_workspace_origins SET path=?,dev=?,ino=? "
                                     "WHERE owner_type='batch' AND owner_id=?",
                                     (origin['path'], origin['dev'], origin['ino'], batch_b))
        before, row = journal.get(batch_a), journal.index_row(relative)
        status, body, _ = self.rollback(batch_a, 'rollback-same-workspace-owner')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertTrue(path_a.is_file())
        self.assertTrue(path_b.is_file())
        self.assertEqual((journal.get(batch_a), journal.index_row(relative)), (before, row))

    def test_successful_rollback_same_key_remains_successful(self):
        document = self.preview('successful-retry')
        batch_id, items = self.approve(document, ('preference',), 'successful-retry')
        first = self.rollback(batch_id, 'successful-retry')
        second = self.rollback(batch_id, 'successful-retry')
        self.assertEqual((first[0], second[0]), (201, 201))
        self.assertEqual((first[1]['id'], first[1]['status']), (second[1]['id'], 'succeeded'))
        self.assertFalse((self.root / 'workspace' / items[0]['path']).exists())

    def test_same_origin_index_registration_remains_idempotent(self):
        path = self.shared / 'registered.md'
        text = 'Synthetic same workspace registration\n'
        path.write_text(text)
        ref = save_text(self.backend, text, p21.LOCAL)
        journal = MemoryBatches(self.store)
        relative = '03.knowledge/memory/registered.md'
        location = capture(workspace(self.backend))
        first = journal.register(relative, sha256=ref['sha256'], kind='existing', origin=location)
        second = journal.register(relative, sha256=ref['sha256'], kind='existing', origin=location)
        self.assertEqual((first, journal.origin('index', relative)), (second, location))
        self.assertEqual(path.read_text(), text)
