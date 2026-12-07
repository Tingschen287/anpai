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
        with self.assertLogs('core.memory.read', level='WARNING') as warnings:
            status, body = self.call('GET', '/v1/memory')
            self.assertEqual(status, 200, body)
        self.assertEqual([item['content_ref']['sha256'] for item in body['items']], [items_b[0]['id']])
        from core.memory.read import partition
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
        from core.memory.read import partition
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

    def test_editor_atomic_save_between_inspection_and_rollback_is_preserved(self):
        from unittest.mock import patch
        from core.memory import batch

        batch_a, batch_b, path_a, path_b, relative = self.interrupted_a_then_done_b(queued=True)
        journal = MemoryBatches(self.store)
        before, index = journal.get(batch_a), journal.index_row(relative)
        original_remove = batch.remove_one
        saved = b'Synthetic editor atomic save after inspection\n'
        called = []

        def atomic_save(path, *args, **kwargs):
            if path == path_a:
                replacement = path.with_name('editor-save.tmp')
                replacement.write_bytes(saved)
                replacement.replace(path)
                called.append(True)
            return original_remove(path, *args, **kwargs)

        with patch.object(batch, 'remove_one', side_effect=atomic_save):
            status, body, _ = self.rollback(batch_a, 'rollback-editor-atomic-save')
        self.assertTrue(called, 'race injection must execute after inspection')
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['code'], 'CONFLICT')
        self.assertEqual(path_a.read_bytes(), saved)
        self.assertEqual(path_b.read_bytes(), p21.approved('preference'))
        self.assertEqual((journal.get(batch_a), journal.index_row(relative)), (before, index))
        self.assertEqual(journal.get(batch_b)['state'], 'done')

    def test_default_legacy_batch_is_visible_with_reason_and_preserved(self):
        from jsonschema import Draft202012Validator
        from test_review_origin_contract import memory_schema

        document = self.preview('visible-legacy')
        batch_id, items = self.approve(document, ('preference',), 'visible-legacy')
        self.forget_batch_origin(batch_id)
        path = self.root / 'workspace' / items[0]['path']
        journal = MemoryBatches(self.store)
        before, index = journal.get(batch_id), journal.index_row(items[0]['path'])
        status, body = self.call('GET', '/v1/memory')
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body['items']), 1, body)
        pending, = body['items']
        self.assertEqual(pending['origin_status'], 'pending_review')
        self.assertIn('归属待核对', pending['origin_reason'])
        self.assertIn('归属记录', pending['origin_reason'])
        self.assertTrue(Draft202012Validator(memory_schema()).is_valid(pending))
        status, body, _ = self.rollback(batch_id, 'rollback-visible-legacy')
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['code'], 'CONFLICT')
        self.assertTrue(path.is_file())
        self.assertEqual((journal.get(batch_id), journal.index_row(items[0]['path'])), (before, index))

    def test_pending_memory_never_grants_session_read_access(self):
        document = self.preview('pending-session')
        batch_id, items = self.approve(document, ('preference',), 'pending-session')
        self.forget_batch_origin(batch_id)
        token = p21.M5Control.session(p21.SimpleNamespace(backend=self.backend), self.root,
                                       cli='codex', trust='owner')['id']
        headers = {'Authorization': 'Bearer ' + token, 'X-Anpai-Session': token}
        status, body, _ = p21.request(self.service, 'GET', '/v1/memory', headers=headers)
        self.assertEqual((status, body['items']), (200, []))
        status, _, _ = p21.request(self.service, 'GET', '/v1/content/' + items[0]['id'], headers=headers)
        self.assertEqual(status, 403)

    def test_temporary_cleanup_rechecks_after_an_atomic_save(self):
        from unittest.mock import patch
        from core.memory import batch

        batch_id = 'synthetic-temp-race'
        temporary = self.shared / (batch.TEMP_PREFIX + batch_id + '-1')
        temporary.write_bytes(b'Synthetic temporary\n')
        info = temporary.stat()
        items = [{'seq': 1, 'intent_dev': info.st_dev, 'intent_ino': info.st_ino}]
        saved = b'Synthetic replacement\n'
        original_remove = batch.remove_one
        called = []

        def atomic_save(path, *args, **kwargs):
            if path == temporary:
                replacement = path.with_name('editor-temp-save')
                replacement.write_bytes(saved)
                replacement.replace(path)
                called.append(True)
            return original_remove(path, *args, **kwargs)

        with patch.object(batch, 'remove_one', side_effect=atomic_save):
            with self.assertRaises(batch.BatchError):
                batch.cleanup(self.shared, batch_id, items)
        self.assertTrue(called)
        self.assertEqual(temporary.read_bytes(), saved)

    def test_in_place_edit_between_inspection_and_rollback_is_preserved(self):
        from unittest.mock import patch
        from core.memory import batch

        batch_a, _, path_a, path_b, relative = self.interrupted_a_then_done_b(queued=True)
        journal = MemoryBatches(self.store)
        before, index = journal.get(batch_a), journal.index_row(relative)
        inode = path_a.stat().st_ino
        saved = b'Synthetic in-place editor update\n'
        original_remove = batch.remove_one

        def edit(path, *args, **kwargs):
            if path == path_a:
                path.write_bytes(saved)
                self.assertEqual(path.stat().st_ino, inode)
            return original_remove(path, *args, **kwargs)

        with patch.object(batch, 'remove_one', side_effect=edit):
            status, body, _ = self.rollback(batch_a, 'rollback-in-place-editor')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual(path_a.read_bytes(), saved)
        self.assertEqual(path_b.read_bytes(), p21.approved('preference'))
        self.assertEqual((journal.get(batch_a), journal.index_row(relative)), (before, index))

    def test_new_save_after_detach_is_preserved_with_original(self):
        from unittest.mock import patch
        from core.memory import batch

        batch_a, _, path_a, path_b, relative = self.interrupted_a_then_done_b(queued=True)
        journal = MemoryBatches(self.store)
        before, index = journal.get(batch_a), journal.index_row(relative)
        saved = b'Synthetic save after detach\n'
        original_rename = batch.os.rename
        called = []

        def replace_after_detach(src, dst, *args, **kwargs):
            result = original_rename(src, dst, *args, **kwargs)
            if src == path_a:
                path_a.write_bytes(saved)
                called.append(True)
            return result

        with patch.object(batch.os, 'rename', side_effect=replace_after_detach):
            status, body, _ = self.rollback(batch_a, 'rollback-after-detach')
        self.assertTrue(called)
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual(path_a.read_bytes(), saved)
        parked = list(path_a.parent.glob('.anpai-remove-*/' + path_a.name))
        self.assertEqual(len(parked), 1)
        self.assertEqual(parked[0].read_bytes(), p21.approved('preference'))
        self.assertEqual(path_b.read_bytes(), p21.approved('preference'))
        self.assertEqual((journal.get(batch_a), journal.index_row(relative)), (before, index))
        status, body, _ = self.rollback(batch_a, 'rollback-after-detach-retry')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual((path_a.read_bytes(), parked[0].read_bytes()), (saved, p21.approved('preference')))
        self.assertEqual((journal.get(batch_a), journal.index_row(relative)), (before, index))

    def test_save_during_detach_is_restored_when_identity_changes(self):
        from unittest.mock import patch
        from core.memory import batch

        batch_a, _, path_a, path_b, relative = self.interrupted_a_then_done_b(queued=True)
        journal = MemoryBatches(self.store)
        before, index = journal.get(batch_a), journal.index_row(relative)
        saved = b'Synthetic save during detach\n'
        original_rename = batch.os.rename
        called = []

        def save_before_detach(src, dst, *args, **kwargs):
            if src == path_a:
                replacement = path_a.with_name('editor-during-detach')
                replacement.write_bytes(saved)
                replacement.replace(path_a)
                called.append(True)
            return original_rename(src, dst, *args, **kwargs)

        with patch.object(batch.os, 'rename', side_effect=save_before_detach):
            status, body, _ = self.rollback(batch_a, 'rollback-during-detach')
        self.assertTrue(called)
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual(path_a.read_bytes(), saved)
        self.assertFalse(list(path_a.parent.glob('.anpai-remove-*/' + path_a.name)))
        self.assertEqual(path_b.read_bytes(), p21.approved('preference'))
        self.assertEqual((journal.get(batch_a), journal.index_row(relative)), (before, index))

    def test_interrupted_detach_does_not_mark_batch_rolled_back(self):
        batch_a, _, path_a, path_b, relative = self.interrupted_a_then_done_b(queued=True)
        journal = MemoryBatches(self.store)
        before, index = journal.get(batch_a), journal.index_row(relative)
        parked_dir = path_a.parent / '.anpai-remove-interrupted-test'
        parked_dir.mkdir()
        parked = parked_dir / path_a.name
        path_a.rename(parked)  # simulate process death immediately after atomic detach
        status, body, _ = self.rollback(batch_a, 'rollback-interrupted-detach')
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['code'], 'CONFLICT')
        self.assertEqual(parked.read_bytes(), p21.approved('preference'))
        self.assertEqual(path_b.read_bytes(), p21.approved('preference'))
        self.assertEqual((journal.get(batch_a), journal.index_row(relative)), (before, index))


    def test_interrupted_legacy_batch_index_is_visible_and_preserved(self):
        document = self.preview('pending-interrupted-origin')
        self.control_call('fault', name=p21.FAULT, hits=2)
        batch_id, items = self.approve(document, ('preference', 'correction'), 'pending-interrupted-origin')
        self.restart()
        journal = MemoryBatches(self.store)
        self.assertEqual(journal.get(batch_id)['state'], 'unknown')
        self.forget_batch_origin(batch_id)
        before, index = journal.get(batch_id), journal.index_row(items[0]['path'])
        status, body = self.call('GET', '/v1/memory')
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body['items']), 1, body)
        self.assertEqual(body['items'][0]['origin_status'], 'pending_review')
        self.assertIn('归属待核对', body['items'][0]['origin_reason'])
        status, body, _ = self.rollback(batch_id, 'rollback-interrupted-unbound')
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['code'], 'CONFLICT')
        self.assertEqual((journal.get(batch_id), journal.index_row(items[0]['path'])), (before, index))
        self.assertTrue((self.root / 'workspace' / items[0]['path']).is_file())

    def test_atomic_save_at_detached_unlink_remains_unsettled(self):
        from pathlib import Path
        from unittest.mock import patch

        batch_a, _, path_a, path_b, relative = self.interrupted_a_then_done_b(queued=True)
        journal = MemoryBatches(self.store)
        before, index = journal.get(batch_a), journal.index_row(relative)
        saved = b'Synthetic atomic save at detached unlink\n'
        original_unlink = Path.unlink
        called = []

        def save_at_unlink(path, *args, **kwargs):
            if path.parent.name.startswith('.anpai-remove-') and path.name == path_a.name:
                replacement = path_a.with_name('editor-unlink-save')
                replacement.write_bytes(saved)
                replacement.replace(path_a)
                called.append(True)
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', new=save_at_unlink):
            status, body, _ = self.rollback(batch_a, 'rollback-save-at-unlink')
        self.assertTrue(called)
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['code'], 'CONFLICT')
        self.assertEqual(path_a.read_bytes(), saved)
        self.assertEqual(path_b.read_bytes(), p21.approved('preference'))
        self.assertEqual((journal.get(batch_a), journal.index_row(relative)), (before, index))




    def test_workspace_health_never_leaks_unverified_memory_path(self):
        import json
        from core.backend.workspace_health import consume_schedule

        document = self.preview('health-private-memory')
        batch_id, items = self.approve(document, ('preference',), 'health-private-memory')
        self.forget_batch_origin(batch_id)
        self.mount(self.root / 'workspace', 'mount-health-private-memory')
        extra = self.root / 'workspace' / 'synthetic-health-issue.tmp'
        extra.write_text('synthetic extra\n')
        journal = MemoryBatches(self.store)
        before = journal.index_row(items[0]['path'])
        filename = (self.root / 'workspace' / items[0]['path']).name
        watermark = self.store.stream_high_watermark()
        status, health = self.call('GET', '/v1/workspace/check')
        self.assertEqual(status, 200, health)
        self.assertIn({'code': 'root_extra', 'path': extra.name}, health['issues'])
        self.assertNotIn(filename, json.dumps(health, ensure_ascii=False))
        key = 'synthetic-health-no-memory-path'
        consume_schedule(self.backend.m3, {'dedupe_key': key}, {'kind': 'health'})
        records = self.store.m5.list_workspace_checks(event_key=key)
        self.assertEqual(len(records), 1)
        self.assertIn({'code': 'root_extra', 'path': extra.name}, records[0]['issues'])
        self.assertNotIn(filename, json.dumps(records, ensure_ascii=False))
        events = self.store.stream_events(after=watermark, limit=100)['items']
        self.assertTrue(any(e['type'] == 'check.failed' for e in events))
        self.assertNotIn(filename, json.dumps(events, ensure_ascii=False))
        self.assertIsNone(journal.origin('batch', batch_id))
        self.assertEqual(journal.index_row(items[0]['path']), before)

    def test_replaced_recorded_workspace_health_is_still_recorded(self):
        from core.backend.workspace_health import consume_schedule

        workspace = self.root / 'workspace'
        self.mount(workspace, 'mount-health-replaced')
        document = self.preview('health-replaced')
        batch_id, items = self.approve(document, ('preference',), 'health-replaced')
        old = self.root / 'old-workspace'
        workspace.rename(old)
        workspace.mkdir()
        extra = workspace / 'synthetic-replacement-issue.tmp'
        extra.write_text('synthetic issue\n')
        status, health = self.call('GET', '/v1/workspace/check')
        self.assertEqual(status, 200, health)
        self.assertIn({'code': 'root_extra', 'path': extra.name}, health['issues'])
        key = 'synthetic-health-replaced'
        consume_schedule(self.backend.m3, {'dedupe_key': key}, {'kind': 'health'})
        records = self.store.m5.list_workspace_checks(event_key=key)
        self.assertEqual(len(records), 1)
        self.assertIn({'code': 'root_extra', 'path': extra.name}, records[0]['issues'])
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'done')
        self.assertTrue((old / items[0]['path']).is_file())
