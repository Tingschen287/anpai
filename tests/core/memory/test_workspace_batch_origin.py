"""Batch effects remain bound to the workspace where they were approved."""
import os
import unittest

import test_p21_batch as p21

from core.store.memory_batch import MemoryBatches


class WorkspaceBatchOriginTests(unittest.TestCase):
    setUp = p21.BatchTests.setUp
    open_store = p21.BatchTests.open_store
    open_service = p21.BatchTests.open_service
    call = p21.BatchTests.call
    action = p21.BatchTests.action
    content = p21.BatchTests.content
    preview = p21.BatchTests.preview
    propose = p21.BatchTests.propose
    answer = p21.BatchTests.answer
    approve = p21.BatchTests.approve
    rollback = p21.BatchTests.rollback
    observe = p21.BatchTests.observe
    settled = p21.BatchTests.settled
    restart = p21.BatchTests.restart

    def open_backend(self):
        backend = p21.Backend(self.store, self.data,
                              proofs=p21.ProofAuthority(self.store, p21.LOCAL, b'k' * 32))
        self.addCleanup(backend.close)
        self.control = p21.SimpleNamespace(backend=backend, root=self.root, commands={}, observers={}, idle_checks=[])
        p21.m5_memory.install(self.control)
        return backend.start()

    def mount(self, path, key):
        body = {'target': {'kind': 'plugin', 'plugin_id': 'workspace'}, 'action': 'mount',
                'arguments': {'path': str(path)}}
        status, action = self.call('POST', '/v1/plugins/workspace/actions/mount', body, key)
        self.assertEqual(status, 201, action)
        self.assertEqual(action['status'], 'succeeded')

    def test_rollback_after_mount_removes_files_from_batch_origin(self):
        document = self.preview('cross-workspace')
        batch_id, items = self.approve(document, ('preference',), 'cross-workspace')
        original = self.root / 'workspace' / items[0]['path']
        self.assertTrue(original.is_file())
        other = self.root / 'other-workspace'
        other.mkdir()
        self.mount(other, 'mount-other')
        status, action, _ = self.rollback(batch_id, 'rollback-origin')
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        self.assertFalse(original.exists(), 'rollback must remove the file in the batch origin')
        self.assertFalse((other / items[0]['path']).exists())
        self.assertIsNone(MemoryBatches(self.store).index_row(items[0]['path']))
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'rolled_back')

    def test_missing_origin_conflicts_without_deleting_files_or_index(self):
        document = self.preview('missing-origin')
        batch_id, items = self.approve(document, ('preference',), 'missing-origin')
        original = self.root / 'workspace'
        relocated = self.root / 'relocated-workspace'
        original.rename(relocated)
        other = self.root / 'other-workspace'
        other.mkdir()
        self.mount(other, 'mount-after-origin-missing')
        before = MemoryBatches(self.store).get(batch_id)
        index = MemoryBatches(self.store).index_entries()
        file = relocated / items[0]['path']
        content = file.read_bytes()
        status, body, _ = self.rollback(batch_id, 'rollback-missing-origin')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual(MemoryBatches(self.store).get(batch_id), before)
        self.assertEqual(MemoryBatches(self.store).index_entries(), index)
        self.assertEqual(file.read_bytes(), content)
        self.assertFalse((other / items[0]['path']).exists())

    def forget_batch_origin(self, batch_id):
        with self.store._write():
            self.store._conn.execute("DELETE FROM memory_workspace_origins WHERE owner_type='batch' AND owner_id=?",
                                     (batch_id,))

    def test_legacy_batch_origin_is_inferred_from_owned_file(self):
        self.mount(self.root / 'workspace', 'mount-legacy-a')
        document = self.preview('legacy-proven')
        batch_id, items = self.approve(document, ('preference',), 'legacy-proven')
        original = self.root / 'workspace' / items[0]['path']
        self.forget_batch_origin(batch_id)
        other = self.root / 'other-workspace'
        other.mkdir()
        self.mount(other, 'mount-legacy-proven')
        status, action, _ = self.rollback(batch_id, 'rollback-legacy-proven')
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        self.assertFalse(original.exists())
        self.assertIsNone(MemoryBatches(self.store).index_row(items[0]['path']))
        self.assertEqual(MemoryBatches(self.store).origin('batch', batch_id)['path'], str(self.root / 'workspace'))

    def test_legacy_batch_with_only_same_bytes_elsewhere_conflicts(self):
        document = self.preview('legacy-unknown')
        batch_id, items = self.approve(document, ('preference',), 'legacy-unknown')
        self.forget_batch_origin(batch_id)
        relocated = self.root / 'relocated-workspace'
        (self.root / 'workspace').rename(relocated)
        original = relocated / items[0]['path']
        other = self.root / 'other-workspace'
        target = other / items[0]['path']
        target.parent.mkdir(parents=True)
        target.write_bytes(original.read_bytes())
        self.assertNotEqual(target.stat().st_ino, original.stat().st_ino)
        self.mount(other, 'mount-legacy-unknown')
        before = MemoryBatches(self.store).get(batch_id)
        index = MemoryBatches(self.store).index_entries()
        content = original.read_bytes()
        status, body, _ = self.rollback(batch_id, 'rollback-legacy-unknown')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual(MemoryBatches(self.store).get(batch_id), before)
        self.assertEqual(MemoryBatches(self.store).index_entries(), index)
        self.assertEqual((original.read_bytes(), target.read_bytes()), (content, content))
        self.assertIsNone(MemoryBatches(self.store).origin('batch', batch_id))

    def test_legacy_batch_with_two_matching_origins_conflicts(self):
        document = self.preview('legacy-ambiguous')
        batch_id, items = self.approve(document, ('preference',), 'legacy-ambiguous')
        self.forget_batch_origin(batch_id)
        original = self.root / 'workspace' / items[0]['path']
        other = self.root / 'other-workspace'
        target = other / items[0]['path']
        target.parent.mkdir(parents=True)
        os.link(original, target)
        self.mount(other, 'mount-legacy-ambiguous')
        index = MemoryBatches(self.store).index_entries()
        status, body, _ = self.rollback(batch_id, 'rollback-legacy-ambiguous')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertTrue(original.is_file())
        self.assertTrue(target.is_file())
        self.assertEqual(MemoryBatches(self.store).index_entries(), index)
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'done')

    def test_preview_must_be_repeated_in_new_workspace(self):
        document = self.preview('preview-a')
        item = next(row for row in document['items'] if row['kind'] == 'preference')
        other = self.root / 'other-workspace'
        other.mkdir()
        self.mount(other, 'mount-preview-b')
        status, body = self.action('memory_propose', {'preview_id': document['id'], 'items': [item['id']]},
                                   'propose-old-preview')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        new = self.preview('preview-b')
        self.assertEqual(new['id'], document['id'])  # content hashes may be equal across spaces
        batch_id, items = self.approve(new, ('preference',), 'preview-b')
        self.assertTrue((other / items[0]['path']).is_file())
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'done')

    def test_approval_after_switch_still_uses_reviewed_workspace(self):
        document = self.preview('approval-a')
        proposal, items = self.propose(document, ('preference',), 'approval-a')
        other = self.root / 'other-workspace'
        other.mkdir()
        self.mount(other, 'mount-before-approval')
        self.assertEqual(self.answer(proposal['decision_id'], key='answer-after-mount')[0], 201)
        self.settled()
        self.assertTrue((self.root / 'workspace' / items[0]['path']).is_file())
        self.assertFalse((other / items[0]['path']).exists())

    def test_pending_batch_writer_and_restart_use_original_workspace(self):
        document = self.preview('pending-a')
        proposal, items = self.propose(document, ('preference',), 'pending-a')
        self.backend.memory_writer.drain = lambda: None
        self.assertEqual(self.answer(proposal['decision_id'], key='answer-pending-a')[0], 201)
        batch, = MemoryBatches(self.store).by_decision(proposal['decision_id'])
        other = self.root / 'other-workspace'
        other.mkdir()
        self.mount(other, 'mount-before-restart')
        self.restart()
        self.settled()
        self.assertEqual(MemoryBatches(self.store).get(batch['id'])['state'], 'done')
        self.assertTrue((self.root / 'workspace' / items[0]['path']).is_file())
        self.assertFalse((other / items[0]['path']).exists())

    def test_shared_index_hides_batches_from_other_workspaces(self):
        document = self.preview('read-a')
        _, items = self.approve(document, ('preference',), 'read-a')
        self.assertEqual(len(self.call('GET', '/v1/memory')[1]['items']), 1)
        original = self.root / 'workspace' / items[0]['path']
        other = self.root / 'other-workspace'
        same = other / items[0]['path']
        same.parent.mkdir(parents=True)
        same.write_bytes(original.read_bytes())
        self.mount(other, 'mount-read-b')
        status, body = self.call('GET', '/v1/memory')
        self.assertEqual((status, body['items']), (200, []))
        self.mount(self.root / 'workspace', 'mount-read-a')
        self.assertEqual(len(self.call('GET', '/v1/memory')[1]['items']), 1)

    def test_legacy_file_moved_to_later_workspace_is_not_an_origin_proof(self):
        document = self.preview('legacy-moved')
        batch_id, items = self.approve(document, ('preference',), 'legacy-moved')
        self.forget_batch_origin(batch_id)
        original = self.root / 'workspace' / items[0]['path']
        other = self.root / 'other-workspace'
        moved = other / items[0]['path']
        moved.parent.mkdir(parents=True)
        original.rename(moved)
        self.mount(other, 'mount-legacy-moved')
        before = MemoryBatches(self.store).get(batch_id)
        index = MemoryBatches(self.store).index_entries()
        status, body, _ = self.rollback(batch_id, 'rollback-legacy-moved')
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['code'], 'CONFLICT')
        self.assertTrue(moved.is_file())
        self.assertEqual(MemoryBatches(self.store).get(batch_id), before)
        self.assertEqual(MemoryBatches(self.store).index_entries(), index)

    def test_legacy_default_without_recorded_selection_conflicts(self):
        document = self.preview('legacy-unrecorded-default')
        batch_id, items = self.approve(document, ('preference',), 'legacy-unrecorded-default')
        self.forget_batch_origin(batch_id)
        original = self.root / 'workspace' / items[0]['path']
        index = MemoryBatches(self.store).index_entries()
        status, body, _ = self.rollback(batch_id, 'rollback-unrecorded-default')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertTrue(original.is_file())
        self.assertEqual(MemoryBatches(self.store).index_entries(), index)
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'done')

    def test_unbatched_index_cannot_be_adopted_by_another_workspace(self):
        path = self.shared / 'existing.md'
        path.write_text('Synthetic existing entry\n')
        self.control.commands['index_existing'](self.root, paths=[str(path)])
        self.assertEqual(len(self.call('GET', '/v1/memory')[1]['items']), 1)
        other = self.root / 'other-workspace'
        copy = other / '03.knowledge/memory/existing.md'
        copy.parent.mkdir(parents=True)
        copy.write_bytes(path.read_bytes())
        self.mount(other, 'mount-unbatched')
        self.assertEqual(self.call('GET', '/v1/memory')[1]['items'], [])
        with self.store._write():
            self.store._conn.execute("DELETE FROM memory_workspace_origins WHERE owner_type='index'")
        status, body = self.call('GET', '/v1/memory')
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body['items']), 1, body)
        pending, = body['items']
        self.assertEqual(pending['origin_status'], 'pending_review')
        self.assertIn('归属待核对', pending['origin_reason'])
        self.assertIn('归属记录', pending['origin_reason'])
        self.assertTrue(path.is_file())
        self.assertTrue(copy.is_file())

    def test_existing_index_in_another_workspace_cannot_make_batch_succeed(self):
        original = self.shared / 'preference.md'
        original.write_bytes(p21.approved('preference'))
        self.control.commands['index_existing'](self.root, paths=[str(original)])
        index = MemoryBatches(self.store).index_entries()
        other = self.root / 'other-workspace'
        target = other / '03.knowledge/memory/preference.md'
        target.parent.mkdir(parents=True)
        target.write_bytes(original.read_bytes())
        self.mount(other, 'mount-existing-conflict')
        document = self.preview('existing-conflict')
        action, _ = self.propose(document, ('preference',), 'existing-conflict')
        status, body = self.answer(action['decision_id'], key='answer-existing-conflict')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual(MemoryBatches(self.store).by_decision(action['decision_id']), [])
        self.assertEqual(MemoryBatches(self.store).index_entries(), index)
        self.assertEqual(original.read_bytes(), target.read_bytes())
