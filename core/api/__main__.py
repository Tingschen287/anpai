"""Launch the loopback service: ledger backend, Claude connector and the human-proof bridge."""
import argparse
import json
import os
import shlex
import signal
import sys
from pathlib import Path

from core.backend import Backend, ledger
from core.backend.events import atomic, rows
from core.backend.registry import LOCAL
from core.connectors.service import ClaudeCode
from core.identity import ProofAuthority
from core.identity.bridge import HumanProofBridge, load_key
from core.identity.mac_peer import MacSignedPeer

from .service import LocalService

ROOT = Path(__file__).resolve().parents[2]
MAC_RUNTIME = Path.home() / 'Library' / 'Application Support' / 'Anpai' / 'run'

parser = argparse.ArgumentParser()
parser.add_argument('--data-dir', type=Path, help='default ~/.anpai')
parser.add_argument('--port', type=int, default=18761)
parser.add_argument('--runtime-dir', type=Path, default=os.environ.get('ANPAI_RUNTIME_DIR'),
                    help='human-proof bridge; default <data-dir>/run, or the Mac App default without --data-dir')
parser.add_argument('--workspace', type=Path, default=os.environ.get('ANPAI_WORKSPACE', Path.home()),
                    help='session workdirs are relative to it')
parser.add_argument('--claude-command', default=os.environ.get('ANPAI_CLAUDE_COMMAND', 'claude'))
parser.add_argument('--decision-ttl', type=float, default=7 * 86400, help='seconds; 0 never expires')
# Fixed by the trusted App bundle; without them the bridge refuses every peer.
parser.add_argument('--signer-bundle-id', default=os.environ.get('ANPAI_SIGNER_BUNDLE_ID'))
parser.add_argument('--signer-team-id', default=os.environ.get('ANPAI_SIGNER_TEAM_ID'))
parser.add_argument('--signer-test-anchor', default=os.environ.get('ANPAI_SIGNER_TEST_ANCHOR'))
args = parser.parse_args()


def own(store, principal):
    """The bearer holder is the owner; answers and resumes still need the bridge's proof."""
    with atomic(store):
        if not rows(store, 'SELECT 1 FROM principals WHERE id=?', principal):
            store.register_principal(principal, 'human', 'mac_signed')
        if not rows(store, 'SELECT 1 FROM owner_principals WHERE principal_id=?', principal):
            store.register_owner(principal)


def verifier():
    if args.signer_bundle_id:
        return MacSignedPeer(args.signer_bundle_id, team_id=args.signer_team_id,
                             test_anchor_sha1=args.signer_test_anchor)
    return lambda connection: None


signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
# The data-directory lock is taken first, so a second instance never touches the ledger.
service = LocalService(args.data_dir or Path.home() / '.anpai', port=args.port).start()
store = backend = bridge = None
try:
    store = ledger(service.data_dir)
    own(store, LOCAL)
    runtime = args.runtime_dir or (MAC_RUNTIME if args.data_dir is None and sys.platform == 'darwin'
                                   else service.data_dir / 'run')
    authority = ProofAuthority(store, LOCAL, load_key(runtime))
    claude = ClaudeCode(store, args.workspace, command=shlex.split(args.claude_command),
                        allowed_tools=('Bash(anpai:*)',))
    backend = Backend(store, service.data_dir, {'claude-code': claude}, authority,
                      decision_ttl=args.decision_ttl or None)
    # A supervisor's tool calls reach this service through bin/anpai with these variables.
    backend.callback = {'ANPAI_BASE_URL': 'http://%s:%d' % service.address,
                        'ANPAI_TOKEN_FILE': str(service.data_dir / 'run' / 'token'),
                        'ANPAI_PYTHON': sys.executable,
                        'PATH': os.pathsep.join([str(ROOT / 'bin'), os.environ.get('PATH', os.defpath)])}
    service.backend, service.events = backend, backend.events
    backend.start()  # restart recovery runs before the address is announced
    bridge = HumanProofBridge(runtime, authority, verifier()).start()
    print(json.dumps({'host': service.address[0], 'port': service.address[1]}), flush=True)
    service._thread.join()
except KeyboardInterrupt:
    pass
finally:
    for item in (bridge, backend, service, store):
        if item is not None:
            item.close()
