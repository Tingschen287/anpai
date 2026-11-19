import concurrent.futures
import tempfile
import threading
import unittest
from pathlib import Path

from core.store import Store, StoreError


class DispatchGuardStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir='/private/tmp')
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.workspace = root / 'workspace'
        (self.workspace / 'project' / 'nested').mkdir(parents=True)
        (self.workspace / 'project-sibling').mkdir()
        (self.workspace / 'alias').symlink_to(self.workspace / 'project', target_is_directory=True)
        self.first = Store(root / 'ledger.db')
        self.addCleanup(self.first.close)
        self.first.create_bot('lead', 'Lead', {'model': 'fake'})
        self.first.create_session('s1', 'lead', 'fake', 'human', 'alias')
        self.first.create_session('s2', 'lead', 'fake', 'human', 'project/nested')
        for task_id in ('t1', 't2'):
            self.first.create_task(task_id, {'title': task_id, 'owner_bot': 'lead', 'change': True}, 'owner')
        self.second = Store(root / 'ledger.db')
        self.addCleanup(self.second.close)

    def run_data(self, task, session):
        return {'task_id': task, 'executor': 'lead', 'model': 'fake', 'effort': 'low',
                'session_id': session, 'bot_version': 1, 'task_revision': 1}

    def race(self, task_ids, sessions=('s1', 's2')):
        barrier = threading.Barrier(2)

        def create(index):
            barrier.wait()
            try:
                result = (self.first, self.second)[index].create_run(
                    'run' + str(index), self.run_data(task_ids[index], sessions[index]),
                    status='running', workspace=self.workspace)
                return 'created', result['id']
            except StoreError as error:
                return error.code, str(error)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(create, range(2)))

    def test_a01_same_task_serializes_across_database_connections(self):
        results = self.race(('t1', 't1'))
        self.assertEqual(sum(item[0] == 'created' for item in results), 1, results)
        failure, = [item for item in results if item[0] != 'created']
        self.assertEqual(failure[0], 'CONFLICT')
        self.assertIn('TASK_RUN_ACTIVE', failure[1])

    def test_a02_nested_alias_serializes_across_database_connections(self):
        results = self.race(('t1', 't2'))
        self.assertEqual(sum(item[0] == 'created' for item in results), 1, results)
        failure, = [item for item in results if item[0] != 'created']
        self.assertEqual(failure[0], 'CONFLICT')
        self.assertIn('WORKDIR_BUSY', failure[1])

    def test_a02_case_alias_serializes_across_database_connections(self):
        if not (self.workspace / 'PROJECT').is_dir():
            self.skipTest('filesystem is case-sensitive')
        self.first.create_session('s3', 'lead', 'fake', 'human', 'PROJECT')
        results = self.race(('t1', 't2'), ('s1', 's3'))
        self.assertEqual(sum(item[0] == 'created' for item in results), 1, results)
        self.assertIn('WORKDIR_BUSY', next(item[1] for item in results if item[0] != 'created'))

    def test_a02_case_alias_nested_serializes_across_database_connections(self):
        if not (self.workspace / 'PROJECT' / 'NESTED').is_dir():
            self.skipTest('filesystem is case-sensitive')
        self.first.create_session('s3', 'lead', 'fake', 'human', 'PROJECT/NESTED')
        results = self.race(('t1', 't2'), ('s1', 's3'))
        self.assertEqual(sum(item[0] == 'created' for item in results), 1, results)
        self.assertIn('WORKDIR_BUSY', next(item[1] for item in results if item[0] != 'created'))

    def test_a02_sibling_prefix_does_not_overlap(self):
        self.first.create_session('s3', 'lead', 'fake', 'human', 'project-sibling')
        self.first.create_run('run1', self.run_data('t1', 's1'), status='running', workspace=self.workspace)
        run = self.second.create_run('run2', self.run_data('t2', 's3'), status='running', workspace=self.workspace)
        self.assertEqual(run['status'], 'running')

    def test_a02_unresolvable_path_is_refused(self):
        (self.workspace / 'loop').symlink_to('loop')
        self.first.create_session('s3', 'lead', 'fake', 'human', 'loop')
        with self.assertRaises(StoreError) as caught:
            self.first.create_run('run1', self.run_data('t1', 's3'), workspace=self.workspace)
        self.assertIn('WORKDIR_UNCONFIRMED', str(caught.exception))

    def test_a02_missing_directory_identity_is_refused(self):
        self.first.create_session('s3', 'lead', 'fake', 'human', 'missing')
        with self.assertRaises(StoreError) as caught:
            self.first.create_run('run1', self.run_data('t1', 's3'), workspace=self.workspace)
        self.assertIn('WORKDIR_UNCONFIRMED', str(caught.exception))

    def test_a02_missing_occupied_directory_identity_is_refused(self):
        self.first.create_session('s3', 'lead', 'fake', 'human', 'project-sibling')
        self.first.create_run('run1', self.run_data('t1', 's1'), status='running', workspace=self.workspace)
        (self.workspace / 'alias').unlink()
        with self.assertRaises(StoreError) as caught:
            self.second.create_run('run2', self.run_data('t2', 's3'), workspace=self.workspace)
        self.assertIn('WORKDIR_UNCONFIRMED', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
