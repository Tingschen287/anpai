"""Read-only model catalogs behind GET /v1/connectors?catalog=1.

Discovery never opens a credential and never touches the ledger. OpenCode and Codex each run
one fixed read-only command in a fresh private directory that replaces HOME and every config
root. Python only names the user's opencode.jsonc/json by file metadata and lets the CLI read
that file itself. Raw stdout and stderr stay inside this module: only validated model ids,
the effort ceilings and a fixed error code leave it.

Each read also records the processes below its CLI while that CLI runs. OpenCode 2.6.6 answers
`--standalone models` through a `serve --stdio` helper that detaches into a session of its own and
keeps writing caches under the isolated HOME after the CLI exits; a timeout kills the read's
process group, and whatever was recorded below the CLI is cleaned up once the read is over.
"""
from dataclasses import dataclass
import json
import os
import re
import selectors
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from ._environment import child_environment
from ._opencode_supervisor import ISOLATION_ENV, _identity, _Refused, _user_config
from .claude import ClaudeConnector, _process_key
from .codex import EFFORTS as CODEX_EFFORTS
from .service import EFFORTS as CLAUDE_EFFORTS
from .wiring import OPENCODE_EFFORTS

TTL = 60
TIMEOUT = 10  # a cold `opencode --standalone models` read takes about 4 s on a real machine
MAX_OUTPUT = 2 * 1024 * 1024
FAMILY_INTERVAL = 0.25  # seconds between recordings of the processes below a running CLI
GRACE = 0.5  # seconds a helper the CLI left behind gets to exit on its own
MAX_MODELS = 2048
MAX_ID = 160
MAX_ENTRIES = 64
EFFORT_ORDER = ('default', 'low', 'medium', 'high', 'xhigh', 'max')
BUNDLED_PROVIDERS = frozenset({'opencode', 'opencode-go'})
ROOTS = ('HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME')
_ID = re.compile(r'[^\s\x00-\x1f\x7f-\x9f\ufeff]+')
_EFFORT = re.compile(r'[a-z][a-z0-9_-]{0,23}')


def _ordered(values):
    """Deduplicated efforts in the shared rank order; anything off the contract pattern is dropped."""
    rank = {name: index for index, name in enumerate(EFFORT_ORDER)}
    unique = sorted(set(values), key=lambda value: (rank.get(value, len(rank)), value))
    return tuple(value for value in unique if type(value) is str and _EFFORT.fullmatch(value))


# Connector-level ceilings: what this backend can pass today, independent of discovery.
EFFORTS = {
    'opencode': _ordered(OPENCODE_EFFORTS),
    'codex': _ordered(CODEX_EFFORTS),
    'claude-code': _ordered(('default', *CLAUDE_EFFORTS)),
    'acp': ('default',),
    'grok': ('default',),
}


class _DiscoveryError(Exception):
    """A fixed code only, so no CLI output can leave a probe through a message."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Model:
    id: str
    source: str
    efforts: tuple[str, ...] | None  # None: the CLI reported nothing for this model

    def public(self):
        item = {'id': self.id, 'source': self.source}
        if self.efforts is not None:
            item['supported_efforts'] = list(self.efforts)
        return item


@dataclass(frozen=True)
class Catalog:
    models: tuple[Model, ...]
    efforts: tuple[str, ...]
    error: str | None = None

    def public(self):
        item = {'models': [model.public() for model in self.models],
                'supported_efforts': list(self.efforts)}
        if self.error is not None:
            item['model_discovery_error'] = self.error
        return item


def _model_id(value):
    return type(value) is str and 1 <= len(value) <= MAX_ID and _ID.fullmatch(value) is not None


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON field')
    return result


def parse_opencode(output, *, configured):
    """One model id per line. The provider before the first slash decides the source."""
    found = {}
    for line in output.decode('utf-8').split('\n'):
        if line.endswith('\r'):
            line = line[:-1]
        if not line:
            continue
        if not _model_id(line):
            raise _DiscoveryError('invalid_output')
        bundled = line.split('/', 1)[0] in BUNDLED_PROVIDERS
        found.setdefault(line, Model(line, 'bundled' if bundled or not configured else 'configured', None))
    return tuple(sorted(found.values(), key=lambda model: model.id))[:MAX_MODELS]


def parse_codex(output):
    """`codex debug models --bundled`: keep listable entries, intersect their reasoning levels."""
    data = json.loads(output, object_pairs_hook=_unique_fields)
    if not isinstance(data, dict) or not isinstance(data.get('models'), list):
        raise ValueError('no models array')
    found = {}
    for item in data['models']:
        if not isinstance(item, dict):
            raise ValueError('invalid entry')
        visibility = item.get('visibility')
        if visibility is not None and type(visibility) is not str:
            raise ValueError('invalid visibility')
        if visibility is not None and visibility != 'list':
            continue
        model_id = item.get('slug') if item.get('slug') is not None else item.get('id')
        if not _model_id(model_id):
            continue  # nothing the owner could select
        levels = item.get('supported_reasoning_levels')
        if levels is None:
            efforts = None
        else:
            if not isinstance(levels, list) or not all(
                    isinstance(level, dict) and type(level.get('effort')) is str for level in levels):
                raise ValueError('invalid reasoning levels')
            efforts = _ordered(level['effort'] for level in levels if level['effort'] in CODEX_EFFORTS)
        found.setdefault(model_id, Model(model_id, 'bundled', efforts))
    return tuple(sorted(found.values(), key=lambda model: model.id))[:MAX_MODELS]


def _read(stream, limit, deadline, clock):
    """Collect stdout up to `limit` bytes. EOF ends the read; the budget and the cap end the CLI."""
    fd = stream.fileno()
    os.set_blocking(fd, False)
    chunks, total = [], 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while True:
                remaining = deadline - clock()
                if remaining <= 0:
                    raise _DiscoveryError('timeout')
                if not selector.select(remaining):
                    continue
                try:
                    data = os.read(fd, min(65536, limit + 1 - total))
                except BlockingIOError:
                    continue
                if not data:
                    return b''.join(chunks)
                total += len(data)
                if total > limit:
                    raise _DiscoveryError('invalid_output')
                chunks.append(data)
    finally:
        stream.close()


def _stop(proc):
    """Kill the process group this call created if it still runs, then reap the child.

    The child was started in its own session and has not been reaped, so its pid still names
    that group and nothing else.
    """
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    if proc.stdout is not None and not proc.stdout.closed:
        proc.stdout.close()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


class _Family:
    """The processes below one read's CLI, recorded while that CLI is still alive.

    `opencode --standalone models` starts `serve --stdio`, which calls setsid and keeps working
    under the isolated HOME after the CLI exits. Such a helper is in no group or session of ours
    by then, so each descendant's kernel identity is recorded while it still has a parent in
    the tree; afterwards only a process with the same pid, start time and uid is a target. A helper
    that appears and is orphaned between two recordings is never seen, like in turn stops.
    """

    def __init__(self, root):
        self.root, self.members, self.done = root, {}, threading.Event()

    def watch(self):
        while not self.done.is_set():
            try:
                self.snapshot()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass  # a process vanished or the table could not be read just now; the next pass may
            self.done.wait(FAMILY_INTERVAL)

    def snapshot(self):
        table = ClaudeConnector._process_table()
        if not table:
            return
        family = {self.root}
        while True:
            grown = {pid for pid, entry in table.items() if entry[0] in family} - family
            if not grown:
                break
            family |= grown
        for pid in family - {self.root} - set(self.members):
            try:
                self.members[pid] = _process_key(ClaudeConnector._process_info(pid))
            except (ProcessLookupError, OSError, ValueError):
                pass  # already gone: nothing left to clean up

    def alive(self):
        alive = []
        for pid, anchor in list(self.members.items()):
            try:
                info = ClaudeConnector._process_info(pid)
            except (ProcessLookupError, OSError, ValueError):
                continue  # gone, or not verifiable: never a target
            if _process_key(info) == anchor:
                alive.append(pid)
        return alive

    def finish(self, grace):
        """Give the recorded helpers a moment to exit on their own, then kill the rest and wait."""
        def settle(deadline):
            alive = self.alive()
            while alive and time.monotonic() < deadline:
                time.sleep(0.05)
                alive = self.alive()
            return alive

        for pid in settle(time.monotonic() + grace):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        settle(time.monotonic() + 2)


def run(argv, *, env, cwd, timeout, limit, clock, grace):
    """Run one fixed read-only command; return at most `limit` bytes of stdout. stderr is never read."""
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True, bufsize=0)
    except (FileNotFoundError, PermissionError, NotADirectoryError):
        raise _DiscoveryError('unavailable') from None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise _DiscoveryError('failed') from None
    family = _Family(proc.pid)
    try:
        watcher = threading.Thread(target=family.watch, daemon=True, name='anpai-catalog-family')
        watcher.start()
    except RuntimeError:
        watcher = None  # no thread to record helpers; the read itself still runs
    deadline = clock() + timeout
    try:
        output = _read(proc.stdout, limit, deadline, clock)
        try:
            status = proc.wait(timeout=max(deadline - clock(), 0.1))
        except subprocess.TimeoutExpired:
            raise _DiscoveryError('timeout') from None
    finally:
        _stop(proc)
        family.done.set()
        if watcher is not None:
            watcher.join(timeout=FAMILY_INTERVAL + 5)
        try:
            family.finish(grace)
        except Exception:  # noqa: BLE001 - cleanup never decides the read's outcome
            pass
    if status:
        raise _DiscoveryError('failed')
    return output


def _isolated(cli, root, **overrides):
    """The CLI's allowlisted runtime variables, with HOME and every config root inside `root`."""
    return {**child_environment(cli), **dict.fromkeys(ROOTS, str(root)), **overrides}


class _OpenCode:
    cli = 'opencode'
    arguments = ('--standalone', 'models')

    @staticmethod
    def config(env):
        """The user's config document by metadata only; the CLI reads it, Python never does."""
        try:
            return _user_config(env)
        except (_Refused, OSError, RuntimeError, TypeError, ValueError):
            raise _DiscoveryError('failed') from None

    @classmethod
    def models(cls, executable, config, options):
        try:
            # A fresh private directory is the HOME, every XDG root and the working directory.
            with tempfile.TemporaryDirectory(prefix='anpai-catalog-opencode-', ignore_cleanup_errors=True) as name:
                root = Path(name).resolve(strict=True)
                overrides = {**ISOLATION_ENV}
                if config is not None:
                    overrides['OPENCODE_CONFIG'] = str(config[0])
                output = run((str(executable), *cls.arguments), env=_isolated(cls.cli, root, **overrides),
                             cwd=root, timeout=options.timeout, limit=options.limit, clock=options.clock,
                             grace=options.grace)
            return parse_opencode(output, configured=config is not None)
        except (ValueError, RecursionError):
            raise _DiscoveryError('invalid_output') from None


class _Codex:
    cli = 'codex'
    arguments = ('debug', 'models', '--bundled')

    @staticmethod
    def config(env):
        return None  # the bundled catalog needs no configuration

    @classmethod
    def models(cls, executable, config, options):
        try:
            with tempfile.TemporaryDirectory(prefix='anpai-catalog-codex-', ignore_cleanup_errors=True) as name:
                root = Path(name).resolve(strict=True)
                output = run((str(executable), *cls.arguments), env=_isolated(cls.cli, root, CODEX_HOME=str(root)),
                             cwd=root, timeout=options.timeout, limit=options.limit, clock=options.clock,
                             grace=options.grace)
            return parse_codex(output)
        except (ValueError, RecursionError):
            raise _DiscoveryError('invalid_output') from None


PROBES = {'opencode': _OpenCode, 'codex': _Codex}


def _command(driver):
    """The absolute executable the connector's own CLIProbe verified; no second resolver."""
    launch = getattr(getattr(driver, 'probe', None), 'launch_info', None)
    if launch is None:
        return None, 'no version probe'
    command, reason = launch()[:2]
    return (command, reason) if command else (None, reason)


class _Flight:
    __slots__ = ('done', 'result')

    def __init__(self):
        self.done, self.result = threading.Event(), None


def _prune(entries):
    while len(entries) > MAX_ENTRIES:
        entries.pop(next(iter(entries)))


class ModelCatalog:
    """Cached catalogs keyed by (cli, binary identity, config metadata identity).

    Concurrent requests for one key share a single read. `refresh` skips the cache but still
    joins a read in flight. A failed read returns the last good models of that key with the
    error beside them. Nothing here holds the ledger or writes a log.
    """

    def __init__(self, *, clock=time.monotonic, ttl=TTL, timeout=TIMEOUT, limit=MAX_OUTPUT, grace=GRACE):
        self.clock, self.ttl, self.timeout, self.limit, self.grace = clock, ttl, timeout, limit, grace
        self.lock = threading.Lock()
        self.cached = {}     # key -> (expires, Catalog)
        self.last_good = {}  # key -> tuple[Model, ...] from the last successful read
        self.flights = {}    # key -> _Flight

    def public(self, cli, driver, *, refresh=False):
        return self.get(cli, driver, refresh=refresh).public()

    def get(self, cli, driver, *, refresh=False):
        efforts = EFFORTS.get(cli, ())
        probe = PROBES.get(cli)
        if probe is None:
            return Catalog((), efforts, 'unsupported')
        command, _ = _command(driver)
        if command is None:
            return Catalog((), efforts, 'unavailable')
        try:
            binary = _identity(Path(command[0]))
        except (_Refused, OSError, RuntimeError, ValueError):
            return Catalog((), efforts, 'unavailable')
        try:
            config = probe.config(child_environment(cli))
        except _DiscoveryError as exc:
            return Catalog((), efforts, exc.code)
        key = (cli, binary, config)
        with self.lock:
            cached = self.cached.get(key)
            if cached is not None and not refresh and self.clock() < cached[0]:
                return cached[1]
            flight = self.flights.get(key)
            owner = flight is None
            if owner:
                flight = self.flights[key] = _Flight()
        if not owner:
            if not flight.done.wait(self.timeout + self.grace + 20):
                return Catalog((), efforts, 'timeout')
            return flight.result
        catalog = Catalog((), efforts, 'failed')
        try:
            catalog = self._discover(cli, probe, command[0], key)
        finally:
            with self.lock:
                self.flights.pop(key, None)
                flight.result = catalog
                flight.done.set()
        return catalog

    def _discover(self, cli, probe, executable, key):
        efforts, previous = EFFORTS[cli], self.last_good.get(key, ())
        try:
            models = probe.models(executable, key[2], self)
        except _DiscoveryError as exc:
            catalog = Catalog(previous, efforts, exc.code)
        except Exception:  # noqa: BLE001 - a failed read is a code, never a message
            catalog = Catalog(previous, efforts, 'failed')
        else:
            with self.lock:
                self.last_good[key] = models
                _prune(self.last_good)
            catalog = Catalog(models, efforts, None)
        with self.lock:
            self.cached[key] = (self.clock() + self.ttl, catalog)
            _prune(self.cached)
        return catalog
