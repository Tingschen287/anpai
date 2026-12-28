"""Launch the loopback service, connector registry and human-proof bridge."""
import argparse
import json
import os
import re
import shlex
import signal
import stat
import sys
from pathlib import Path

from core.backend import Backend, ledger, seed
from core.backend.dispatch_rules import ROLE
from core.backend.events import atomic, rows
from core.backend.registry import LOCAL
from core.connectors.service import ClaudeCode
from core.connectors.wiring import production_connectors
from core.identity import ProofAuthority
from core.identity.bridge import HumanProofBridge, load_key
from core.identity.mac_peer import MacSignedPeer

from .service import LocalService

ROOT = Path(__file__).resolve().parents[2]
MAC_RUNTIME = Path.home() / 'Library' / 'Application Support' / 'Anpai' / 'run'


def valid_dispatch_policy(policy):
    fields = {'enabled', 'mode', 'advisory_roles', 'policy_dir', 'policy_repo',
              'policy_subdir', 'metrics_db', 'timeout_s'}
    if not isinstance(policy, dict) or policy.keys() - fields:
        return False
    if type(policy.get('enabled', False)) is not bool or policy.get('mode', 'shadow') not in ('shadow', 'active'):
        return False
    roles = policy.get('advisory_roles', [])
    if not isinstance(roles, list) or any(not isinstance(role, str) or not ROLE.fullmatch(role) for role in roles):
        return False
    timeout = policy.get('timeout_s', .5)
    if type(timeout) not in (int, float) or not 0 < timeout <= .5:
        return False
    if 'policy_dir' in policy and 'policy_repo' in policy:
        return False
    for key in ('policy_dir', 'policy_repo', 'metrics_db'):
        if key in policy:
            path = policy[key]
            if not isinstance(path, str) or '\0' in path or not Path(path).is_absolute():
                return False
    if 'policy_subdir' in policy:
        subdir = policy['policy_subdir']
        if ('policy_repo' not in policy or not isinstance(subdir, str)
                or not all(re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._-]*', part) for part in subdir.split('/'))):
            return False
    return True


parser = argparse.ArgumentParser()
parser.add_argument('--data-dir', type=Path, help='default ~/.anpai')
parser.add_argument('--port', type=int, default=18761)
parser.add_argument('--fallback-port', action='store_true')
parser.add_argument('--runtime-dir', type=Path, default=os.environ.get('ANPAI_RUNTIME_DIR'),
                    help='human-proof bridge; default <data-dir>/run, or the Mac App default without --data-dir')
parser.add_argument('--workspace', type=Path, default=os.environ.get('ANPAI_WORKSPACE', Path.home()),
                    help='session workdirs are relative to it')
parser.add_argument('--claude-command', default=os.environ.get('ANPAI_CLAUDE_COMMAND'))
parser.add_argument('--decision-ttl', type=float, default=7 * 86400, help='seconds; 0 never expires')
parser.add_argument('--stream-max-events', type=int, default=os.environ.get('ANPAI_STREAM_MAX_EVENTS', '10000'),
                    help='maximum retained stream events (default 10000)')
parser.add_argument('--m3-config', type=Path, help='plugin sources and secret filters (JSON); quotas use <data-dir>/limits.json')
# Fixed by the trusted App bundle; without them the bridge refuses every peer.
parser.add_argument('--signer-bundle-id', default=os.environ.get('ANPAI_SIGNER_BUNDLE_ID'))
parser.add_argument('--signer-team-id', default=os.environ.get('ANPAI_SIGNER_TEAM_ID'))
parser.add_argument('--signer-test-anchor', default=os.environ.get('ANPAI_SIGNER_TEST_ANCHOR'))
parser.add_argument('--test-config', type=Path,
                    help='tests only, together with ANPAI_TEST_MODE=1; the App never passes it (core/testing)')
args = parser.parse_args()
if args.stream_max_events < 1:
    parser.error('--stream-max-events must be positive')
m3_config = {}
if args.m3_config:
    descriptor = None
    try:
        descriptor = os.open(args.m3_config, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) |
                             getattr(os, 'O_NONBLOCK', 0))
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError('invalid M3 configuration')
        with os.fdopen(descriptor, 'r', encoding='utf-8') as stream:
            descriptor = None
            m3_config = json.loads(stream.read())
        allowed = {'limits', 'timezone', 'plugin_sources', 'secrets', 'dispatch_policy'}
        if (not isinstance(m3_config, dict) or m3_config.keys() - allowed
                or not valid_dispatch_policy(m3_config.get('dispatch_policy', {}))):
            raise ValueError('invalid M3 configuration')
        sources = m3_config.get('plugin_sources', {})
        if not isinstance(sources, dict) or any(not isinstance(k, str) or not isinstance(v, list)
                or any(not isinstance(item, str) or not item for item in v) for k, v in sources.items()):
            raise ValueError('invalid plugin sources')
        secrets = m3_config.get('secrets', [])
        if not isinstance(secrets, list) or any(not isinstance(item, str) or not item for item in secrets):
            raise ValueError('invalid secret filters')
    except (OSError, ValueError):
        parser.error('invalid M3 configuration')
    finally:
        if descriptor is not None:
            os.close(descriptor)
from core.limits import load_config
try:
    quota_config = load_config((args.data_dir or Path.home() / '.anpai') / 'limits.json')
except ValueError as exc:
    parser.error(str(exc))
# Production quotas have one source of truth; in-process tests may inject config.
for field in ('limits', 'timezone'):
    m3_config.pop(field, None)
m3_config.update(quota_config)
test = None
if args.test_config is not None or os.environ.get('ANPAI_TEST_MODE'):
    from core.testing import activate  # a production start never imports test code
    try:
        test = activate(args.test_config, os.environ, args.data_dir)
    except (OSError, ValueError) as exc:  # half a request, or a bad file: refuse before taking the lock
        parser.error(str(exc))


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


signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
# The data-directory lock is taken first, so a second instance never touches the ledger.
service = LocalService(args.data_dir or Path.home() / '.anpai', port=args.port,
                       fallback_port=args.fallback_port).start()
store = backend = bridge = None
try:
    store = ledger(service.data_dir, stream_max_events=args.stream_max_events)
    own(store, LOCAL)
    runtime = args.runtime_dir or (MAC_RUNTIME if args.data_dir is None and sys.platform == 'darwin'
                                   else service.data_dir / 'run')
    authority = ProofAuthority(store, LOCAL, load_key(runtime))
    claude_command = None if args.claude_command is None else shlex.split(args.claude_command)
    if test:
        connectors = {'claude-code': ClaudeCode(store, args.workspace,
                                               command=('claude',) if claude_command is None else claude_command,
                                               allowed_tools=('Bash(anpai:*)',))}
        connectors.update(test.connectors(store, args.workspace, service.data_dir))
        m3_config.update({k: v for k, v in (test.config.get('m3') or {}).items()
                          if k in ('limits', 'timezone')})
    else:
        connectors = production_connectors(store, args.workspace, claude_command)
        m3_config.update(triage=connectors['claude-code'].triage, triage_timeout=30)
    backend = Backend(store, service.data_dir, connectors, authority,
                      decision_ttl=args.decision_ttl or None, m3_config=m3_config)
    backend.set_window_redaction_value(service.token)
    # Session tools reach this service through bin/anpai with these variables.
    backend.callback = {'ANPAI_BASE_URL': 'http://%s:%d' % service.address,
                        'ANPAI_PYTHON': sys.executable,
                        'PATH': os.pathsep.join([str(ROOT / 'bin'), os.environ.get('PATH', os.defpath)])}
    if test:
        test.attach(backend).prepare()  # test policy and probes before startup recovery
    backend.start()  # finish restart recovery before accepting session identities over HTTP
    service.backend, service.events = backend, backend.events
    if test is None:
        seed.ensure(store)  # a fresh ledger gets one supervisor; test fixtures bring their own bots
    if test:
        test.start()  # control socket and recovery cycles, after restart recovery
    bridge = HumanProofBridge(runtime, authority, verifier()).start()
    print(json.dumps({'host': service.address[0], 'port': service.address[1]}), flush=True)
    service._thread.join()
except KeyboardInterrupt:
    pass
finally:
    for item in (test, bridge, backend, service, store):
        if item is not None:
            item.close()
