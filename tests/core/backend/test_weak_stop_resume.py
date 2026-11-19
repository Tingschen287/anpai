"""A departed native CLI leader is not proof that its process group stopped."""
import os
import signal
import subprocess
import sys
import time

from core.api import APIError
from core.backend import Backend, ledger
from core.backend.events import rows
from core.backend.processes import observe, running
from core.backend.sessions import record_process
from core.store import StoreError
from core.testing import Probe
from test_backend import Proofs
from test_dispatching import Worker
from test_tasks import TaskFixture


class WeakStopResumeTests(TaskFixture):
    def open_backend(self):
        self.store = ledger(self.directory)
        self.addCleanup(self.store.close)
        self.worker = Worker()
        self.worker.workspace = self.directory.parent / 'workspace'
        self.backend = Backend(self.store, self.directory, {'codex': self.worker, 'fake': self.worker})
        self.addCleanup(self.backend.close)
        self.backend.probe = Probe()
        self.backend.probe.dispatch_quota = {'tiers': {'frontier': 'ok'}}

    def test_restart_with_live_group_blocks_mismatched_resume_without_settling_run(self):
        owner = self.bot('owner', kind='supervisor')
        definition = {'name': 'worker', 'avatar': 'A', 'type': 'worker', 'mode': 'resident',
                      'executors': [{'cli': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'low',
                                     'reasoning': {'default': '低', 'min': '低', 'max': '高'}}],
                      'studio': 'test', 'brief': 'test/brief.md',
                      'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
        worker = self.call('post_bots', definition)[1]
        session, _ = self.session(worker)
        task = self.task(owner)
        held = []
        self.worker.send = lambda turn, text: held.append(turn)
        run = self.call('post_runs', {**self.run_input(task, session), 'effort': 'high',
                                     'effort_reason': '需要推理'})[1]
        deadline = time.monotonic() + 5
        while not held and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(len(held), 1)
        sid = run['session_id']
        old_session = self.store.get_session(sid)
        with self.assertRaises(StoreError):
            self.store.require_resume_executor(old_session, definition['executors'][0])

        # A synthetic leader starts a child in its own group and then exits. No CLI is run.
        script = ("import subprocess,sys; "
                  "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'], "
                  "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
                  "print(p.pid,flush=True); sys.stdin.readline()")
        leader = subprocess.Popen([sys.executable, '-c', script], start_new_session=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        def cleanup_leader():
            if leader.poll() is None:
                leader.kill()
                leader.wait(timeout=5)
            leader.stdin.close()
            leader.stdout.close()
        self.addCleanup(cleanup_leader)
        child_pid = int(leader.stdout.readline())
        def cleanup_child():
            try:
                if os.getpgid(child_pid) == leader.pid:
                    os.kill(child_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        self.addCleanup(cleanup_child)
        child_identity = observe(child_pid)
        self.assertIsNotNone(child_identity)
        self.assertTrue(record_process(self.backend, run['id'], leader))
        leader.stdin.write('exit\n')
        leader.stdin.flush()
        self.assertEqual(leader.wait(timeout=5), 0)
        self.assertTrue(running(child_identity))
        self.assertEqual(child_identity['pgid'], leader.pid)

        self.backend.close()
        self.store.close()
        self.open_backend()
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_owner('owner')
        proofs = self.backend.proofs = Proofs()
        self.backend.start()
        self.assertTrue(running(child_identity))
        self.assertEqual(self.store.get_run(run['id'])['status'], 'unknown')
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)[1]
        request = {'lease_id': lease['lease_id'], 'generation': lease['generation'],
                   'confirm': True, 'proof': 'p' * 32}
        with self.assertRaises(APIError) as rejected:
            self.call('post_session_resume', request, id=sid, key='weak-stop')
        self.assertEqual(rejected.exception.status, 409)
        self.assertEqual(self.store.get_run(run['id'])['status'], 'unknown')
        self.assertEqual(rejected.exception.code, 'TURN_STOP_UNCONFIRMED')
        self.assertEqual(proofs.used, set())
        self.assertEqual(rows(self.store, 'SELECT * FROM turn_stop_evidence WHERE turn_id=?', run['id']), [])
        self.assertEqual(rows(self.store, 'SELECT * FROM turn_unknown_resolutions WHERE turn_id=?', run['id']), [])
        self.assertEqual(rows(self.store, "SELECT * FROM idempotency WHERE method='POST' AND path=? AND key=?",
                              f'/v1/sessions/{sid}/resume', 'weak-stop'), [])
