from contextlib import redirect_stderr
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from core.backend.decisions import post_decisions_id_answer
from core.identity import ProofAuthority, ProofError
from core.identity.bridge import HumanProofBridge, load_key, runtime_directory
from core.identity.mac_peer import MacSignedPeer
from core.store import Store


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir='/private/tmp' if sys.platform == 'darwin' else None)
        self.run = Path(self.tmp.name) / 'run'
        self.store = Store(Path(self.tmp.name) / 'db')
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_owner('owner')
        self.store.create_decision('d', 'question', ['yes', 'no'], 'yes')
        self.authority = ProofAuthority(self.store, 'owner', load_key(self.run))
        self.bridge = None

    def tearDown(self):
        if self.bridge:
            self.bridge.close()
        self.store.close()
        self.tmp.cleanup()

    def start(self, verifier):
        self.bridge = HumanProofBridge(self.run, self.authority, verifier).start()

    def send(self, request):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(4)
            client.connect(str(self.bridge.path))
            client.sendall(request if isinstance(request, bytes) else json.dumps(request).encode() + b'\n')
            return json.loads(client.makefile('rb').readline())

    def test_issue_retry_and_permissions(self):
        self.start(lambda connection: b'verified-peer')
        self.assertEqual(stat.S_IMODE(self.run.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.bridge.path.stat().st_mode), 0o600)
        request = {'type': 'issue', 'request_id': 'a' * 32, 'decision_id': 'd', 'answer': 'yes'}
        issued = self.send(request)
        self.assertEqual(issued['type'], 'issued')
        self.assertEqual(len(issued['proof']), 64)
        self.assertEqual(self.send(request), issued)
        self.assertEqual(self.send(request | {'answer': 'no'})['code'], 'CONFLICT')
        self.assertNotEqual(self.send(request | {'request_id': 'b' * 32})['proof'], issued['proof'])

    @patch('core.store.sqlite._now', new=lambda: '2026-11-10T00:00:00Z')
    def test_resume_proof_binds_session_and_lease_handle(self):
        self.store.create_bot('b', 'Bot', {})
        self.store.create_session('s', 'b', 'claude', 'human', '/w', cli_session_id='native')
        self.store.register_input_resource('r', 'claude', 'native')
        self.store.link_session_resource('s', 'r')
        lease = self.store.acquire_lease('r', 'owner', 'window', '2026-11-11T00:00:00Z')
        self.start(lambda connection: b'verified-peer')
        request = {'type': 'issue_resume', 'request_id': 'c' * 32, 'session_id': 's',
                   'lease_id': lease['lease_id'], 'generation': lease['generation']}
        self.assertEqual(self.send(request)['code'], 'CONFLICT')  # a live session needs no resume
        self.assertEqual(self.send(request | {'generation': True})['code'], 'INVALID_REQUEST')
        self.store.transition_session('s', 'unknown')
        proof = self.send(request | {'request_id': 'd' * 32})['proof']
        args = ('owner', 's', lease['lease_id'], lease['generation'])
        decision = self.authority.issue(b'verified-peer', 'e' * 32, 'd', 'yes')['proof']
        for bad, values in ((proof, args[:3] + (9,)), (proof, ('other',) + args[1:]), (decision, args)):
            with self.assertRaises(ProofError):
                self.authority.consume_resume(bad, *values)
        self.assertEqual(self.authority.consume_resume(proof, *args), 'owner')
        with self.assertRaises(ProofError):
            self.authority.consume_resume(proof, *args)

    def test_unauthorized_peer_and_client_supplied_identity_are_denied(self):
        self.start(lambda connection: None)
        request = {'type': 'issue', 'request_id': 'a' * 32, 'decision_id': 'd', 'answer': 'yes'}
        self.assertEqual(self.send(request)['code'], 'FORBIDDEN')
        self.bridge.close()
        self.start(lambda connection: b'verified-peer')
        self.assertEqual(self.send(request | {'principal': 'owner'})['code'], 'INVALID_REQUEST')
        self.assertEqual(self.send(request | {'request_id': 'bad'})['code'], 'INVALID_REQUEST')
        self.assertEqual(self.send(b'{"type":"issue","type":"issue"}\n')['code'], 'INVALID_REQUEST')
        self.assertEqual(self.send(request | {'type': 'issue_resume'})['code'], 'INVALID_REQUEST')

    def test_rejection_log_has_a_reason_but_not_request_data(self):
        self.start(lambda connection: None)
        request = {'type': 'issue', 'request_id': 'a' * 32, 'decision_id': 'd', 'answer': 'private-answer'}
        log = io.StringIO()
        with redirect_stderr(log):
            self.assertEqual(self.send(request)['code'], 'FORBIDDEN')
        self.assertIn('code=FORBIDDEN', log.getvalue())
        self.assertNotIn(request['request_id'], log.getvalue())
        self.assertNotIn(request['answer'], log.getvalue())

    def test_keys_survive_restart_and_symlinks_are_rejected(self):
        key = load_key(self.run)
        self.assertEqual(load_key(self.run), key)
        self.assertEqual(stat.S_IMODE((self.run / 'human-proof.key').stat().st_mode), 0o600)
        alias = Path(self.tmp.name) / 'alias'
        alias.symlink_to(self.run, target_is_directory=True)
        with self.assertRaises(OSError):
            runtime_directory(alias)
        (self.run / 'human-proof.sock').symlink_to(self.run / 'human-proof.key')
        with self.assertRaises(FileExistsError):
            HumanProofBridge(self.run, self.authority, lambda c: b'x').start()

    def test_stale_socket_recovers_but_live_socket_is_not_replaced(self):
        path = self.run / 'human-proof.sock'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as old:
            old.bind(str(path))
        self.start(lambda connection: b'verified-peer')
        with self.assertRaises(FileExistsError):
            HumanProofBridge(self.run, self.authority, lambda c: b'x').start()
        request = {'type': 'issue', 'request_id': 'd' * 32, 'decision_id': 'd', 'answer': 'yes'}
        self.assertEqual(self.send(request)['type'], 'issued')

    def test_replaced_runtime_directory_is_rejected(self):
        self.start(lambda connection: b'verified-peer')
        moved = Path(self.tmp.name) / 'moved'
        self.run.rename(moved)
        self.run.symlink_to(moved, target_is_directory=True)
        try:
            request = {'type': 'issue', 'request_id': 'e' * 32, 'decision_id': 'd', 'answer': 'yes'}
            self.assertEqual(self.send(request)['type'], 'error')
        finally:
            self.run.unlink()
            moved.rename(self.run)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS Security framework')
    def test_real_macos_peer_rejects_an_untrusted_signature(self):
        verifier = MacSignedPeer('test.anpai.fixture', test_anchor_sha1='0' * 40)
        left, right = socket.socketpair()
        with left, right:
            self.assertIsNone(verifier(left))

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS Security framework')
    def test_real_signed_macos_peer_is_verified_by_audit_token(self):
        verifier = MacSignedPeer('com.apple.nc', test_anchor_sha1='0' * 40)
        # Exercise Security.framework against Apple's actual signed executable.
        # Production configuration never uses this test-only requirement.
        verifier.requirement = 'anchor apple and identifier "com.apple.nc"'
        self.start(verifier)
        request = {'type': 'issue', 'request_id': 'c' * 32, 'decision_id': 'd', 'answer': 'yes'}
        result = subprocess.run(['/usr/bin/nc', '-U', str(self.bridge.path)],
                                input=json.dumps(request).encode() + b'\n',
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        issued = json.loads(result.stdout)
        self.assertEqual(issued['type'], 'issued')
        ctx = SimpleNamespace(store=self.store, local_principal='owner', proof_authority=self.authority)
        status, answer = post_decisions_id_answer(ctx, {'id': 'd'}, {},
                                                {'answer': 'yes', 'proof': issued['proof']},
                                                {'Idempotency-Key': 'signed-peer'})
        self.assertEqual((status, answer['answered_by'], answer['answer']), (201, 'owner', 'yes'))

    def test_signature_configuration_is_explicit(self):
        with self.assertRaises(ValueError):
            MacSignedPeer('test.anpai')
        with self.assertRaises(ValueError):
            MacSignedPeer('test.anpai', team_id='BAD')
        with self.assertRaises(ValueError):
            MacSignedPeer('test.anpai', team_id='A' * 10, test_anchor_sha1='1' * 40)
        verifier = MacSignedPeer('test.anpai', test_anchor_sha1='A' * 40)
        self.assertIn('anchor H"' + 'A' * 40 + '"', verifier.requirement)


if __name__ == '__main__':
    unittest.main()
