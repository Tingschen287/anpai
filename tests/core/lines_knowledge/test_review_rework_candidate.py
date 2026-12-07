"""Independent review regression for legacy candidate write evidence."""
from datetime import datetime
import unittest

import test_workspace_candidate_origin as fixture

from core.store.memory_batch import MemoryBatches


class CandidateReviewReworkTests(unittest.TestCase):
    setUp = fixture.CandidateWorkspaceOriginTests.setUp
    open_backend = fixture.CandidateWorkspaceOriginTests.open_backend
    call = fixture.CandidateWorkspaceOriginTests.call
    candidate = fixture.CandidateWorkspaceOriginTests.candidate
    bundled = fixture.CandidateWorkspaceOriginTests.bundled
    answer = fixture.CandidateWorkspaceOriginTests.answer
    settled = fixture.CandidateWorkspaceOriginTests.settled
    action = fixture.CandidateWorkspaceOriginTests.action
    restart = fixture.CandidateWorkspaceOriginTests.restart
    interrupted_candidate = fixture.CandidateWorkspaceOriginTests.interrupted_candidate

    def legacy_written_candidate(self, key):
        workspace = self.root / 'workspace'
        body = {'target': {'kind': 'plugin', 'plugin_id': 'workspace'}, 'action': 'mount',
                'arguments': {'path': str(workspace)}}
        status, action = self.call('/v1/plugins/workspace/actions/mount', body, 'mount-' + key)
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        candidate, proposal, batch_id = self.interrupted_candidate(key)
        journal = MemoryBatches(self.store)
        batch = journal.get(batch_id)
        item, = batch['items']
        index = journal.index_row(proposal['path'])
        path = workspace / proposal['path']
        self.assertEqual((batch['state'], item['state'], index['batch_id']), ('writing', 'written', batch_id))
        self.assertEqual((path.stat().st_dev, path.stat().st_ino), (item['intent_dev'], item['intent_ino']))
        registered = datetime.fromisoformat(index['registered_at'].replace('Z', '+00:00')).timestamp()
        self.assertLessEqual(path.stat().st_ctime, registered)
        with self.store._write():
            self.store._conn.execute("DELETE FROM memory_workspace_origins WHERE owner_type='batch' AND owner_id=?",
                                     (batch_id,))
            self.store._conn.execute("DELETE FROM memory_workspace_origins WHERE owner_type='decision' AND owner_id=?",
                                     (proposal['decision_id'],))
            # The legacy writing timestamp records the start, before the file and index were committed.
            self.store._conn.execute("UPDATE memory_batches SET updated_at=? WHERE id=?",
                                     ('2000-01-01T00:00:00Z', batch_id))
        return candidate, proposal, batch_id, path, index

    def test_legacy_written_candidate_uses_index_time_for_recovery(self):
        candidate, proposal, batch_id, path, index = self.legacy_written_candidate('legacy-index-time')
        inode = path.stat().st_ino
        self.restart()
        self.settled()
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'done')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'accepted')
        self.assertEqual(self.action(proposal['decision_id'])['status'], 'succeeded')
        self.assertEqual((path.stat().st_ino, MemoryBatches(self.store).index_row(proposal['path'])), (inode, index))

    def test_legacy_candidate_with_older_index_time_stays_unknown(self):
        candidate, proposal, batch_id, path, _ = self.legacy_written_candidate('legacy-old-index')
        with self.store._write():
            self.store._conn.execute('UPDATE memory_index SET registered_at=? WHERE path=?',
                                     ('2000-01-01T00:00:00Z', proposal['path']))
        index = MemoryBatches(self.store).index_row(proposal['path'])
        inode = path.stat().st_ino
        self.restart()
        self.assertEqual(MemoryBatches(self.store).get(batch_id)['state'], 'unknown')
        self.assertEqual(self.store.m5.get_candidate(candidate['id'])['state'], 'bundled')
        self.assertEqual(self.action(proposal['decision_id'])['status'], 'unknown')
        self.assertEqual((path.stat().st_ino, MemoryBatches(self.store).index_row(proposal['path'])), (inode, index))
