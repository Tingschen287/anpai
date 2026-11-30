"""Real macOS audit-token and code-signature checks using headless peers."""
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import runpy
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from core.identity.bridge import HumanProofBridge
from core.identity.mac_peer import MacSignedPeer

from core.testing.safe_temp import test_directory

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('service_launch', ROOT / 'mac/Resources/service-launch.py')
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class SigningConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = Path(self.tmp.name) / 'Anpai.app'
        (self.app / 'Contents').mkdir(parents=True)
        with (self.app / 'Contents/Info.plist').open('wb') as stream:
            plistlib.dump({'CFBundleIdentifier': 'app.anpai.mac'}, stream)

    def arguments(self, metadata):
        results = [subprocess.CompletedProcess([], 0, stdout='', stderr=''),
                   subprocess.CompletedProcess([], 0, stdout='', stderr=metadata)]
        with mock.patch.object(launcher.subprocess, 'run', side_effect=results):
            return launcher.signing_arguments(self.app)

    def test_development_and_production_have_distinct_requirements(self):
        cdhash = 'ab' * 20
        dev = self.arguments(f'Identifier=app.anpai.mac\nTeamIdentifier=not set\n'
                             f'Signature=adhoc\nCDHash={cdhash}\n')
        self.assertEqual(dev, ['--signer-bundle-id', 'app.anpai.mac', '--signer-test-anchor', 'adhoc:' + cdhash])
        prod = self.arguments('Identifier=app.anpai.mac\nTeamIdentifier=ABCDEFGHIJ\n')
        self.assertEqual(prod, ['--signer-bundle-id', 'app.anpai.mac', '--signer-team-id', 'ABCDEFGHIJ'])
        self.assertIn('cdhash H"' + cdhash + '"', MacSignedPeer(dev[1], test_anchor_sha1=dev[3]).requirement)
        self.assertIn('anchor apple generic', MacSignedPeer(prod[1], team_id=prod[3]).requirement)
        # Existing development certificates keep their original anchor meaning.
        self.assertIn('anchor H"' + cdhash + '"', MacSignedPeer(dev[1], test_anchor_sha1=cdhash).requirement)

    def test_missing_or_ambiguous_identity_fails_closed(self):
        for metadata in ('Identifier=wrong.app\nSignature=adhoc\nCDHash=' + 'a' * 40,
                         'Identifier=app.anpai.mac\nSignature=adhoc\nCDHash=bad',
                         'Identifier=app.anpai.mac\nTeamIdentifier=ABCDEFGHIJ\nSignature=adhoc',
                         'Identifier=app.anpai.mac\nIdentifier=other\n'):
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                self.arguments(metadata)
        for value in ('adhoc:', 'adhoc:' + 'a' * 39, 'adhoc:' + 'a' * 40 + '" or true'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MacSignedPeer('app.anpai.mac', test_anchor_sha1=value)

    def service_exec_arguments(self, mode):
        config = Path(self.tmp.name) / 'm3.json'
        config.write_text(json.dumps({'secrets': ['synthetic-secret']}))
        config.chmod(mode)
        argv = ['service-launch.py', '--data-dir', self.tmp.name,
                '--port', '18761', '--m3-config', str(config)]
        stderr = io.StringIO()
        with mock.patch.object(launcher, 'signing_arguments', return_value=[]), \
                mock.patch.object(launcher.os, 'chdir'), \
                mock.patch.object(launcher.os, 'execv') as execv, \
                mock.patch.object(launcher.sys, 'argv', argv), \
                mock.patch.object(launcher.sys, 'stderr', stderr):
            code = launcher.main()
        return code, execv, stderr.getvalue()

    def test_service_launcher_forwards_private_m3_config(self):
        code, execv, _ = self.service_exec_arguments(0o600)
        self.assertIsNone(code)
        config = Path(self.tmp.name) / 'm3.json'
        expected = [sys.executable, '-m', 'core.api', '--data-dir', self.tmp.name,
                    '--port', '18761', '--m3-config', str(config)]
        self.assertEqual(execv.call_args.args, (sys.executable, expected))

    def test_service_launcher_opens_m3_config_without_blocking(self):
        config = Path(self.tmp.name) / 'm3.json'
        config.write_text('{}')
        config.chmod(0o600)
        with mock.patch.object(launcher.os, 'open', wraps=os.open) as open_file:
            self.assertEqual(launcher.m3_arguments(config), ['--m3-config', str(config)])
        flags = open_file.call_args.args[1]
        self.assertTrue(flags & os.O_NONBLOCK)

    def test_api_reads_m3_config_from_validated_descriptor(self):
        config = Path(self.tmp.name) / 'm3.json'
        config.write_text(json.dumps({'plugin_sources': {}}))
        config.chmod(0o600)
        validated = os.open(config, os.O_RDONLY)
        replacement = Path(self.tmp.name) / 'replacement.json'
        replacement.write_text(json.dumps({'unexpected': 'synthetic-secret'}))
        os.replace(replacement, config)
        real_open, opens = os.open, []

        def open_validated(path, flags, mode=0o777, **kwargs):
            if Path(path) == config:
                opens.append(flags)
                return os.dup(validated)
            return real_open(path, flags, mode, **kwargs)

        missing = Path(self.tmp.name) / 'missing-test-config.json'
        argv = ['core.api', '--data-dir', str(Path(self.tmp.name) / 'data'),
                '--m3-config', str(config), '--test-config', str(missing)]
        stderr = io.StringIO()
        try:
            with mock.patch('os.open', side_effect=open_validated), \
                    mock.patch.dict(os.environ, {'ANPAI_TEST_MODE': '1'}, clear=True), \
                    mock.patch.object(sys, 'argv', argv), \
                    mock.patch.object(sys, 'stderr', stderr), \
                    self.assertRaises(SystemExit) as exit_error:
                runpy.run_module('core.api', run_name='__main__')
        finally:
            os.close(validated)
        self.assertEqual(exit_error.exception.code, 2)
        self.assertNotIn('invalid M3 configuration', stderr.getvalue())
        self.assertIn(missing.name, stderr.getvalue())
        self.assertNotIn('synthetic-secret', stderr.getvalue())
        self.assertEqual(len(opens), 1)
        self.assertTrue(opens[0] & os.O_NONBLOCK)

    def test_service_launcher_rejects_non_0600_m3_config(self):
        code, execv, stderr = self.service_exec_arguments(0o644)
        self.assertEqual(code, 1)
        execv.assert_not_called()
        self.assertIn('0600', stderr)
        self.assertNotIn('synthetic-secret', stderr)


@unittest.skipUnless(sys.platform == 'darwin', 'macOS Security.framework and audit tokens')
class RealSignedPeerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='anpai-peer-', dir=test_directory('/private/tmp'))
        cls.root = Path(cls.tmp.name)
        source = cls.root / 'peer.c'
        source.write_text(r'''
#include <sys/socket.h>
#include <sys/un.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
int main(int argc, char **argv) {
    if (argc != 2) return 1;
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    struct sockaddr_un addr = {0};
    addr.sun_family = AF_UNIX;
    if (strlen(argv[1]) >= sizeof(addr.sun_path)) return 2;
    strcpy(addr.sun_path, argv[1]);
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr))) return 3;
    const char *req = "{\"type\":\"issue\",\"request_id\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\",\"decision_id\":\"d\",\"answer\":\"yes\"}\n";
    if (write(fd, req, strlen(req)) < 0) return 4;
    char result[2048];
    ssize_t count = read(fd, result, sizeof(result));
    if (count > 0) fwrite(result, 1, count, stdout);
    close(fd);
    return count > 0 ? 0 : 5;
}
''')
        cls.good = cls.root / 'good'
        cls.other = cls.root / 'other'
        subprocess.run(['/usr/bin/cc', str(source), '-o', str(cls.good)], check=True)
        cls.other.write_bytes(cls.good.read_bytes())
        cls.other.chmod(0o755)
        for path, identifier in ((cls.good, 'app.anpai.fixture'), (cls.other, 'app.anpai.other')):
            subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', '--identifier', identifier, str(path)],
                           check=True, capture_output=True)
        result = subprocess.run(['/usr/bin/codesign', '--display', '--verbose=4', str(cls.good)],
                                check=True, capture_output=True, text=True)
        cls.cdhash = next(line.partition('=')[2] for line in result.stderr.splitlines() if line.startswith('CDHash='))
        swift_main = cls.root / 'main.swift'
        swift_main.write_text('''
import Darwin
import Foundation

enum AnpaiAPI {
    struct LeaseHandle: Sendable {
        let lease_id: String
        let generation: Int
    }
}

@main
struct Main {
    static func main() async {
        let bridge = HumanProofBridge(socketPath: CommandLine.arguments[1])
        do {
            _ = try await bridge.answer(decisionID: "d", answer: "yes")
            print("issued")
        } catch {
            print(error)
            Darwin.exit(1)
        }
    }
}
''')
        cls.swift = cls.root / 'swift-peer'
        subprocess.run(['/usr/bin/swiftc', '-parse-as-library',
                        str(ROOT / 'mac/Sources/AnpaiShell/HumanProofBridge.swift'), str(swift_main),
                        '-o', str(cls.swift)], check=True, capture_output=True)
        subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', '--identifier', 'app.anpai.fixture',
                        str(cls.swift)], check=True, capture_output=True)
        result = subprocess.run(['/usr/bin/codesign', '--display', '--verbose=4', str(cls.swift)],
                                check=True, capture_output=True, text=True)
        cls.swift_cdhash = next(line.partition('=')[2] for line in result.stderr.splitlines()
                                if line.startswith('CDHash='))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def verifier(self, bundle='app.anpai.fixture', cdhash=None):
        return MacSignedPeer(bundle, test_anchor_sha1='adhoc:' + (cdhash or self.cdhash))

    def inspect_peer(self, verifier, executable, *, different_user=False):
        path = self.root / 'peer.sock'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen(1)
            server.settimeout(5)
            process = subprocess.Popen([str(executable), str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                with server.accept()[0] as connection:
                    if different_user:
                        # Keep the real kernel peer token; simulate the service running as another uid.
                        with mock.patch('core.identity.mac_peer.os.geteuid', return_value=os.geteuid() + 1), \
                             mock.patch.object(verifier, '_check_signature') as check:
                            result = verifier(connection)
                            check.assert_not_called()
                    else:
                        result = verifier(connection)
                    connection.sendall(b'ok')
                process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0)
                return result
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                path.unlink(missing_ok=True)

    def test_same_user_bundle_and_signed_code_pass(self):
        self.assertIsInstance(self.inspect_peer(self.verifier(), self.good), bytes)

    def test_different_bundle_or_cdhash_is_rejected(self):
        self.assertIsNone(self.inspect_peer(self.verifier('app.anpai.other'), self.good))
        self.assertIsNone(self.inspect_peer(self.verifier(), self.other))
        self.assertIsNone(self.inspect_peer(self.verifier(cdhash='0' * 40), self.good))

    def test_different_effective_user_is_rejected_before_signature(self):
        self.assertIsNone(self.inspect_peer(self.verifier(), self.good, different_user=True))

    def test_verified_headless_peer_can_issue_through_bridge(self):
        class Authority:
            def issue(self, peer, request_id, decision_id, answer):
                return {'type': 'issued', 'request_id': request_id, 'proof': 'fixture'}

        bridge = HumanProofBridge(self.root / 'run', Authority(), self.verifier()).start()
        self.addCleanup(bridge.close)
        result = subprocess.run([str(self.good), str(bridge.path)], capture_output=True, text=True, timeout=5, check=True)
        self.assertEqual(json.loads(result.stdout)['type'], 'issued')

    def swift_proof(self, verifier):
        class Authority:
            def issue(self, peer, request_id, decision_id, answer):
                expires = datetime.now(timezone.utc) + timedelta(seconds=60)
                return {'type': 'issued', 'request_id': request_id, 'proof': 'p' * 64,
                        'expires_at': expires.isoformat(timespec='microseconds').replace('+00:00', 'Z')}

        bridge = HumanProofBridge(self.root / 'run', Authority(), verifier).start()
        try:
            return subprocess.run([str(self.swift), str(bridge.path)], capture_output=True, text=True, timeout=10)
        finally:
            bridge.close()

    def test_swift_bridge_accepts_fractional_expiry_from_real_signed_peer(self):
        verifier = MacSignedPeer('app.anpai.fixture', test_anchor_sha1='adhoc:' + self.swift_cdhash)
        result = self.swift_proof(verifier)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), 'issued')

    def test_swift_bridge_rejects_other_bundle_or_cdhash(self):
        verifiers = [MacSignedPeer('app.anpai.other', test_anchor_sha1='adhoc:' + self.swift_cdhash),
                     MacSignedPeer('app.anpai.fixture', test_anchor_sha1='adhoc:' + '0' * 40)]
        for verifier in verifiers:
            with self.subTest(requirement=verifier.requirement):
                result = self.swift_proof(verifier)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('identityMismatch', result.stdout)


if __name__ == '__main__':
    unittest.main()
