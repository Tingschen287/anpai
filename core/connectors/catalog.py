"""Read-only model catalogs behind GET /v1/connectors?catalog=1.

Discovery never hands a credential to anyone and never touches the ledger. OpenCode and Codex
each run one fixed read-only command in a fresh private directory that replaces HOME and every
config root, without proxy settings and without the user's configuration. The models a user
configured in OpenCode are added from the key names of their opencode.jsonc/json alone: a
restricted JSONC reader keeps `provider.<id>.models.<model>` and scans past every value, so an
inline key or a `{file:...}` reference is never read, kept or reported. Raw stdout and stderr
stay inside this module: only validated model ids, the effort ceilings and a fixed error code
leave it. Cleanup signals the read's own process group and nothing else.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import os
import re
import select
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from ._environment import child_environment
from ._opencode_supervisor import ISOLATION_ENV, _identity, _Refused, _user_config
from .agy import EFFORTS as AGY_EFFORTS
from .codex import EFFORTS as CODEX_EFFORTS
from .service import EFFORTS as CLAUDE_EFFORTS
from .wiring import OPENCODE_EFFORTS

TTL = 60
TIMEOUT = 10  # a cold `opencode --standalone models` read takes about 1.3 s on a real machine
MAX_OUTPUT = 2 * 1024 * 1024
MAX_MODELS = 2048
MAX_ID = 160
MAX_CONFIG = 512 * 1024  # bytes of the user's opencode.jsonc/json read for key names
MAX_TOKEN = 6 * MAX_ID  # raw bytes of one JSON key: every character written as a \u escape
MAX_ENTRIES = 64
EFFORT_ORDER = ('default', 'low', 'medium', 'high', 'xhigh', 'max')
ROOTS = ('HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME')
NETWORK_ENV = frozenset({'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy',
                         'all_proxy', 'no_proxy', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'NODE_EXTRA_CA_CERTS'})
FETCH_DISABLE = {'OPENCODE_DISABLE_MODELS_FETCH': '1'}
_ID = re.compile(r'[^\s\x00-\x1f\x7f-\x9f\ud800-\udfff\ufeff]+')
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
    'antigravity': _ordered(AGY_EFFORTS),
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
    """The contract's id: 1..160 characters, no whitespace, control character or lone surrogate,
    and no leading dash."""
    return (type(value) is str and 1 <= len(value) <= MAX_ID and not value.startswith('-')
            and _ID.fullmatch(value) is not None)


def _ordered_models(found):
    return tuple(sorted(found, key=lambda model: model.id))[:MAX_MODELS]


def parse_opencode(output):
    """One bundled model id per line of `opencode --standalone models`."""
    try:
        text = output.decode('utf-8')
    except UnicodeDecodeError:
        raise _DiscoveryError('invalid_output') from None
    found = set()
    for line in text.split('\n'):
        if line.endswith('\r'):
            line = line[:-1]
        if not line:
            continue
        if not _model_id(line):
            raise _DiscoveryError('invalid_output')
        found.add(Model(line, 'bundled', None))
    return _ordered_models(found)


def parse_agy(output):
    """Tab-separated `agy models` output: skip status lines, take column 0 as model id."""
    try:
        text = output.decode('utf-8')
    except UnicodeDecodeError:
        raise _DiscoveryError('invalid_output') from None
    found = set()
    for raw_line in text.split('\n'):
        line = raw_line.rstrip('\r')
        if '\r' in line:
            line = line.rsplit('\r', 1)[-1]
        stripped = line.strip()
        if not stripped or stripped.endswith('Fetching available models...'):
            continue
        model_id = line.split('\t', 1)[0].strip()
        if not _model_id(model_id):
            raise _DiscoveryError('invalid_output')
        found.add(Model(model_id, 'bundled', None))
    return _ordered_models(found)


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON field')
    return result


def parse_codex(output):
    """`codex debug models --bundled`: keep listable entries, intersect their reasoning levels."""
    try:
        data = json.loads(output, object_pairs_hook=_unique_fields)
        if not isinstance(data, dict) or not isinstance(data.get('models'), list):
            raise ValueError('no models array')
    except (ValueError, TypeError, RecursionError):
        raise _DiscoveryError('invalid_output') from None
    found = {}
    for item in data['models']:
        if not isinstance(item, dict):
            raise _DiscoveryError('invalid_output')
        visibility = item.get('visibility')
        if visibility is not None and type(visibility) is not str:
            raise _DiscoveryError('invalid_output')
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
                raise _DiscoveryError('invalid_output')
            efforts = _ordered(level['effort'] for level in levels if level['effort'] in CODEX_EFFORTS)
        found.setdefault(model_id, Model(model_id, 'bundled', efforts))
    return _ordered_models(found.values())


class _Jsonc:
    """A one-pass JSONC reader that keeps only the key names it is asked for.

    A value is scanned past, never stored: a string is located by its quotes and dropped, so
    neither an inline key nor a `{file:...}` or `{env:...}` reference is ever read or kept.
    """

    def __init__(self, data):
        self.data, self.pos = data, 0

    def ws(self):
        data, end = self.data, len(self.data)
        while self.pos < end:
            if data[self.pos] in b' \t\r\n':
                self.pos += 1
            elif data.startswith(b'//', self.pos):
                stop = data.find(b'\n', self.pos)
                self.pos = end if stop < 0 else stop + 1
            elif data.startswith(b'/*', self.pos):
                stop = data.find(b'*/', self.pos + 2)
                if stop < 0:
                    raise ValueError('unterminated comment')
                self.pos = stop + 2
            else:
                return

    def take(self, byte):
        if self.pos < len(self.data) and self.data[self.pos] == byte:
            self.pos += 1
            return True
        return False

    def expect(self, byte):
        if not self.take(byte):
            raise ValueError('unexpected character')

    def string(self, limit):
        """The raw contents of the string at `pos`, or None past `limit` bytes (scanned to its end all the same)."""
        self.expect(0x22)
        data, start = self.data, self.pos
        while self.pos < len(data):
            byte = data[self.pos]
            if byte == 0x5C:
                self.pos += 2
            elif byte == 0x22:
                raw = data[start:self.pos]
                self.pos += 1
                return raw if len(raw) <= limit else None
            else:
                self.pos += 1
        raise ValueError('unterminated string')

    def key(self, limit=MAX_TOKEN):
        """A decoded object key, or None for one too long or not decodable; its value is skipped alike."""
        raw = self.string(limit)
        if raw is None:
            return None
        try:
            return json.loads(b'"' + raw + b'"')
        except ValueError:
            return None

    def skip(self):
        """Scan past any value without keeping any of it."""
        self.ws()
        if self.pos >= len(self.data):
            raise ValueError('missing value')
        byte = self.data[self.pos]
        if byte == 0x22:
            self.string(0)
        elif byte in (0x7B, 0x5B):
            self.pos += 1
            closing = 0x7D if byte == 0x7B else 0x5D
            while True:
                self.ws()
                if self.take(closing):
                    return
                if self.take(0x2C):
                    continue
                if byte == 0x7B:
                    self.string(MAX_CONFIG)
                    self.ws()
                    self.expect(0x3A)
                self.skip()
        elif byte in b'-0123456789':
            while self.pos < len(self.data) and self.data[self.pos] in b'+-.eE0123456789':
                self.pos += 1
        else:
            for literal in (b'true', b'false', b'null'):
                if self.data.startswith(literal, self.pos):
                    self.pos += len(literal)
                    return
            raise ValueError('unexpected value')


def _models(reader, provider, found):
    reader.ws()
    if not reader.take(0x7B):
        reader.skip()
        return
    while True:
        reader.ws()
        if reader.take(0x7D):
            return
        model = reader.key()
        reader.ws()
        reader.expect(0x3A)
        reader.skip()
        if model:
            candidate = provider + '/' + model
            if _model_id(candidate):
                found.add(candidate)
        reader.ws()
        if reader.take(0x2C):
            continue
        reader.expect(0x7D)
        return


def _provider(reader, provider, found):
    reader.ws()
    if not reader.take(0x7B):
        reader.skip()
        return
    while True:
        reader.ws()
        if reader.take(0x7D):
            return
        # `models` is the only field read; options, apiKey, headers, mcp, plugin, instructions,
        # command, agent and anything else are skipped without their values being kept.
        key = reader.key(16)
        reader.ws()
        reader.expect(0x3A)
        if key == 'models':
            _models(reader, provider, found)
        else:
            reader.skip()
        reader.ws()
        if reader.take(0x2C):
            continue
        reader.expect(0x7D)
        return


def _providers(reader, found):
    reader.ws()
    if not reader.take(0x7B):
        reader.skip()
        return
    while True:
        reader.ws()
        if reader.take(0x7D):
            return
        provider = reader.key()
        reader.ws()
        reader.expect(0x3A)
        if provider:
            _provider(reader, provider, found)
        else:
            reader.skip()
        reader.ws()
        if reader.take(0x2C):
            continue
        reader.expect(0x7D)
        return


def _model_keys(data):
    """Key names at provider.<id>.models.<model>, or providers.<id>.models.<model>, of a JSONC document."""
    reader = _Jsonc(data)
    reader.ws()
    reader.expect(0x7B)
    found = set()
    while True:
        reader.ws()
        if reader.take(0x7D):
            break
        key = reader.key(16)  # only two short fixed names navigate; every other field is skipped unread
        reader.ws()
        reader.expect(0x3A)
        if key in ('provider', 'providers'):
            _providers(reader, found)
        else:
            reader.skip()
        reader.ws()
        if not reader.take(0x2C):
            reader.ws()
            reader.expect(0x7D)
            break
    reader.ws()
    if reader.pos != len(data):
        raise ValueError('trailing content')  # the whole document was read, or nothing is taken from it
    return found


def configured_models(path):
    """Ids of the models the user configured, from the key names of `path` alone.

    The document is opened once, through O_NOFOLLOW, as a regular file of at most 512 KiB.
    Values are never kept and `{file:...}` references are never followed, so an inline key or a
    referenced secret is neither read nor reported.
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
                     | getattr(os, 'O_CLOEXEC', 0))
    except OSError:
        raise _DiscoveryError('failed') from None
    try:
        info = os.fstat(fd)
        chunks, total = [], 0
        if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_CONFIG:
            while total <= MAX_CONFIG:
                chunk = os.read(fd, min(65536, MAX_CONFIG + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                chunks.append(chunk)
        if not stat.S_ISREG(info.st_mode) or total > MAX_CONFIG:
            raise _DiscoveryError('failed')
    finally:
        os.close(fd)
    try:
        return _model_keys(b''.join(chunks))
    except (ValueError, IndexError, RecursionError):
        raise _DiscoveryError('failed') from None


def _merge(bundled, configured):
    """The bundled list plus the configured ids; an id in both stays configured."""
    models = {model.id: model for model in bundled}
    for model_id in sorted(configured):
        models[model_id] = Model(model_id, 'configured', None)
    return tuple(models[key] for key in sorted(models))[:MAX_MODELS]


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


def _await_exit(pid, timeout):
    """EOF can precede exit. Observe exit without releasing the group leader's PID."""
    if hasattr(os, 'waitid'):
        deadline = time.monotonic() + timeout
        while not os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _DiscoveryError('timeout')
            time.sleep(min(0.01, remaining))
    else:  # macOS Python does not expose waitid.
        with closing(select.kqueue()) as queue:
            event = select.kevent(pid, filter=select.KQ_FILTER_PROC,
                                  flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                  fflags=select.KQ_NOTE_EXIT)
            try:
                queue.control([event], 0, 0)
            except ProcessLookupError:
                return
            if not queue.control(None, 1, timeout):
                raise _DiscoveryError('timeout')


def _stop(proc, exited):
    """Signal once while the leader still reserves the group ID, then only wait."""
    reaped = False
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Darwin can report EPERM when only the unreaped leader remains.
        if not exited or os.uname().sysname != 'Darwin':
            raise
    finally:
        try:
            status = proc.wait(timeout=5)
            reaped = True
        except subprocess.TimeoutExpired:
            pass
    if not reaped:
        raise _DiscoveryError('timeout')
    return status


def run(argv, *, env, cwd, timeout, limit, clock):
    """Run one fixed read-only command; return at most `limit` bytes of stdout. stderr is never read."""
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True, bufsize=0)
    except (FileNotFoundError, PermissionError, NotADirectoryError):
        raise _DiscoveryError('unavailable') from None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise _DiscoveryError('failed') from None
    exited = False
    try:
        deadline = clock() + timeout
        output = _read(proc.stdout, limit, deadline, clock)
        _await_exit(proc.pid, max(deadline - clock(), 0.1))
        exited = True
    finally:
        try:
            if proc.stdout is not None and not proc.stdout.closed:
                proc.stdout.close()
        finally:
            status = _stop(proc, exited)
    if status:
        raise _DiscoveryError('failed')
    return output


@contextmanager
def _private_directory(prefix):
    """A fresh 0o700 directory for one read, removed afterwards.

    A straggler's very last write can make the removal race; a few short retries cover it, and a
    directory that still cannot be removed is left to the system's temporary cleanup rather
    than failing the read. No process outside the read's own group is signalled for it.
    """
    name = tempfile.mkdtemp(prefix=prefix)
    try:
        yield Path(name).resolve(strict=True)
    finally:
        for attempt in range(6):
            try:
                shutil.rmtree(name)
                break
            except OSError:
                time.sleep(0.1 * (attempt + 1))


def _isolated(cli, root, **overrides):
    """The CLI's runtime variables without proxy or certificate settings, with HOME and every
    config root inside `root`."""
    runtime = {name: value for name, value in child_environment(cli).items() if name not in NETWORK_ENV}
    return {**runtime, **dict.fromkeys(ROOTS, str(root)), **overrides}


class _OpenCode:
    cli = 'opencode'
    arguments = ('--standalone', 'models')

    @staticmethod
    def config(env):
        """The user's config document by metadata only; it is never handed to the CLI."""
        try:
            return _user_config(env)
        except (_Refused, OSError, RuntimeError, TypeError, ValueError):
            raise _DiscoveryError('failed') from None

    @classmethod
    def models(cls, executable, config, options):
        # A. The CLI sees an empty HOME and nothing of the user's: no config, no proxy, no fetch.
        with _private_directory('anpai-catalog-opencode-') as root:
            output = run((str(executable), *cls.arguments),
                         env=_isolated(cls.cli, root, **ISOLATION_ENV, **FETCH_DISABLE),
                         cwd=root, timeout=options.timeout, limit=options.limit, clock=options.clock)
        bundled = parse_opencode(output)
        # B. Only key names leave the user's document, read here and by nobody else.
        configured = configured_models(config[0]) if config is not None else ()
        return _merge(bundled, configured)


class _Codex:
    cli = 'codex'
    arguments = ('debug', 'models', '--bundled')

    @staticmethod
    def config(env):
        return None  # the bundled catalog needs no configuration

    @classmethod
    def models(cls, executable, config, options):
        with _private_directory('anpai-catalog-codex-') as root:
            output = run((str(executable), *cls.arguments), env=_isolated(cls.cli, root, CODEX_HOME=str(root)),
                         cwd=root, timeout=options.timeout, limit=options.limit, clock=options.clock)
        return parse_codex(output)


class _Antigravity:
    cli = 'antigravity'
    arguments = ('models',)

    @staticmethod
    def config(env):
        return None

    @classmethod
    def models(cls, executable, config, options):
        # `agy models` requires the user's existing Antigravity sign-in under HOME
        # (an empty HOME returns exit code 1 "Please sign in to view available models").
        # Preserve HOME read-only while isolating cwd and XDG roots to a fresh 0o700
        # directory, stripping proxies/certs and service callbacks, and never reading
        # or exposing any credential files or raw CLI output.
        with _private_directory('anpai-catalog-antigravity-') as root:
            runtime = {name: value for name, value in child_environment(cls.cli).items()
                       if name not in NETWORK_ENV}
            xdg = {name: str(root) for name in ROOTS if name != 'HOME'}
            output = run((str(executable), *cls.arguments),
                         env={**runtime, **xdg}, cwd=root,
                         timeout=options.timeout, limit=options.limit, clock=options.clock)
        return parse_agy(output)


PROBES = {'opencode': _OpenCode, 'codex': _Codex, 'antigravity': _Antigravity}


def _command(driver):
    """The absolute executable the connector's own CLIProbe resolved, with that probe's reason.

    A failed `--version` still names the binary; the reason beside it means no read may run.
    """
    launch = getattr(getattr(driver, 'probe', None), 'launch_info', None)
    if launch is None:
        return None, 'no version probe'
    return launch()[:2]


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
    joins a read in flight. A failed read returns the last good models of that key, or else of
    that connector, with the error beside them. Nothing here holds the ledger or writes a log.
    """

    def __init__(self, *, clock=time.monotonic, ttl=TTL, timeout=TIMEOUT, limit=MAX_OUTPUT):
        self.clock, self.ttl, self.timeout, self.limit = clock, ttl, timeout, limit
        self.lock = threading.Lock()
        self.cached = {}      # key -> (expires, Catalog)
        self.last_good = {}   # key -> tuple[Model, ...] from the last successful read of that key
        self.last_by_cli = {}  # cli -> tuple[Model, ...] from the last successful read of that connector
        self.flights = {}     # key -> _Flight

    def public(self, cli, driver, *, refresh=False):
        return self.get(cli, driver, refresh=refresh).public()

    def get(self, cli, driver, *, refresh=False):
        efforts = EFFORTS.get(cli, ())
        probe = PROBES.get(cli)
        if probe is None:
            return Catalog((), efforts, 'unsupported')
        command, reason = _command(driver)
        if reason or not command:
            return Catalog((), efforts, 'unavailable')
        try:
            binary = _identity(Path(command[0]))
        except (_Refused, OSError, RuntimeError, ValueError):
            return Catalog((), efforts, 'unavailable')
        try:
            config = probe.config(child_environment(cli))
        except _DiscoveryError as exc:
            # The document cannot be named (an explicit path is gone or not a file): the connector's
            # last good list is still the best answer, with the reason beside it.
            with self.lock:
                previous = self.last_by_cli.get(cli, ())
            return Catalog(previous, efforts, exc.code)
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
            if not flight.done.wait(self.timeout + 10):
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
        efforts = EFFORTS[cli]
        previous = self.last_good.get(key) or self.last_by_cli.get(cli, ())
        try:
            models = probe.models(executable, key[2], self)
        except _DiscoveryError as exc:
            catalog = Catalog(previous, efforts, exc.code)
        except Exception:  # noqa: BLE001 - a failed read is a code, never a message
            catalog = Catalog(previous, efforts, 'failed')
        else:
            with self.lock:
                self.last_good[key] = self.last_by_cli[cli] = models
                _prune(self.last_good)
                _prune(self.last_by_cli)
            catalog = Catalog(models, efforts, None)
        with self.lock:
            self.cached[key] = (self.clock() + self.ttl, catalog)
            _prune(self.cached)
        return catalog
