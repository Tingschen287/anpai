"""Read-only model catalogs behind GET /v1/connectors?catalog=1: isolation, cache, failure shapes, HTTP seam.

Synthetic CLIs stand in for OpenCode and Codex. They log the environment they actually got next to
their own binary, so the service side is checked against what the child observed, not what it meant.
"""
from concurrent.futures import ThreadPoolExecutor
import glob
import http.client
import io
import json
import os
import signal
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from core.api import APIError, LocalService
from core.backend import Backend, ledger
from core.backend.sessions import connectors_view
from core.connectors import catalog
from core.connectors._opencode_supervisor import ISOLATION_ENV
from core.connectors.catalog import EFFORTS, MAX_CONFIG, MAX_ID, MAX_MODELS, ModelCatalog
from core.connectors.wiring import production_connectors

ROOT = Path(__file__).resolve().parents[3]
API = json.loads((ROOT / 'contracts/openapi.json').read_text())
SCHEMA = API['paths']['/v1/connectors']['get']['responses']['200']['content']['application/json']['schema']
SENTINEL = 'fixture-secret-7f3a9c'
XDG = ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME')
PROXIES = {'HTTPS_PROXY': 'http://127.0.0.1:9', 'https_proxy': 'http://127.0.0.1:9', 'NO_PROXY': 'localhost'}
BUNDLED = ['opencode/big-pickle', 'opencode-go/beam-free']  # what the synthetic CLI prints
# Key names of the synthetic document. A dash may follow the provider's slash: the contract only
# forbids one at the very start of an id.
CONFIGURED = sorted(['alt/alt-model', 'jwipc/deepseek-v4.1-flash', 'jwipc/k3.2-flash', 'opencode-go/beam-free',
                     'opencode-go/free', 'with-absolute/m', 'with-env/m', 'empty-name/-leading'])
MERGED = [(model, 'configured' if model in CONFIGURED else 'bundled') for model in sorted(set(BUNDLED) | set(CONFIGURED))]
SLEEPER = 'import time; time.sleep(60)'

# Every run records what the child saw; a `behavior` file beside the binary selects the outcome.
FAKE = r'''
import json, os, stat, subprocess, sys, time
from pathlib import Path
args = sys.argv[1:]
here = Path(__file__).resolve().parent
kind = Path(__file__).name
if args == ['--version']:
    print(VERSION)
    sys.exit(0)
assert args == ARGUMENTS, args
behavior = (here / (kind + '.behavior')).read_text().strip() if (here / (kind + '.behavior')).exists() else 'ok'
home = Path(os.environ['HOME'])

def record(**extra):
    entry = dict(args=args, cwd=os.getcwd(), env=dict(os.environ), pid=os.getpid(), pgid=os.getpgrp(), sid=os.getsid(0),
                 home_mode=oct(stat.S_IMODE(home.stat().st_mode)) if home.is_dir() else None, **extra)
    with open(here / (kind + '.runs'), 'a') as log:
        log.write(json.dumps(entry) + '\n')

def entry(slug, visibility='list', levels=('low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent')):
    item = dict(slug=slug, display_name=slug, base_instructions='fixture', visibility=visibility)
    if levels is not None:
        item['supported_reasoning_levels'] = [dict(effort=effort, description=effort) for effort in levels]
    return item

def emit(value):
    json.dump(value, sys.stdout)

def lines(values):
    sys.stdout.write('\n'.join(values) + '\n')
    sys.stdout.flush()

record()
if behavior.startswith('sleep:'):
    time.sleep(float(behavior[6:]))
    behavior = 'ok'
if behavior == 'spawn-exit':
    # A helper that leaves the read's group and session for good, as a CLI's own service might.
    child = subprocess.Popen([sys.executable, '-c', SLEEPER], start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    record(child=child.pid)
    time.sleep(0.3)
    behavior = 'ok'
if behavior == 'spawn':
    # A child in the read's own group that keeps running after the CLI is gone.
    child = subprocess.Popen([sys.executable, '-c', SLEEPER])
    record(child=child.pid)
    time.sleep(60)
elif behavior == 'orphan':
    # The CLI exits first while a child of its group still holds the pipe: EOF never comes.
    child = subprocess.Popen([sys.executable, '-c', SLEEPER])
    record(child=child.pid)
    sys.exit(0)
elif behavior == 'hang':
    lines(BUNDLED)
    sys.stdout.flush()
    os.close(1)
    time.sleep(60)
elif behavior == 'overflow':
    chunk = b'x' * 65536
    for _ in range(48):
        os.write(1, chunk)
elif behavior == 'bad-utf8':
    os.write(1, b'\xff\xfe\n')
elif behavior == 'fail':
    sys.exit(3)
elif behavior == 'garbage':
    print('this is not a model id')
elif behavior == 'leading-dash':
    lines(['-opencode/big-pickle'])
elif behavior == 'not-json':
    print('private output')
elif behavior == 'models-not-list':
    emit(dict(models={}))
elif behavior == 'entry-not-dict':
    emit(dict(models=['private']))
elif behavior == 'dup-json':
    print('{"models": [], "models": [1]}')
elif behavior == 'visibility-int':
    emit(dict(models=[dict(slug='a', visibility=1)]))
elif behavior == 'levels-bad':
    emit(dict(models=[dict(slug='a', supported_reasoning_levels='low')]))
elif behavior == 'level-not-dict':
    emit(dict(models=[dict(slug='a', supported_reasoning_levels=['low'])]))
elif behavior == 'surrogate':
    print('{"models": [{"slug": "a\\ud800b", "visibility": "list"}, {"slug": "gpt-ok", "visibility": "list"}]}')
elif behavior == 'many':
    if kind == 'opencode':
        lines(['p/m%d' % n for n in range(3000)])
    elif kind == 'agy':
        lines(['Fetching available models...', *('gemini-m%d\tGemini M%d' % (n, n) for n in range(3000))])
    else:
        emit(dict(models=[entry('m%d' % n) for n in range(3000)]))
elif behavior == 'empty':
    pass
elif behavior == 'ok':
    if kind == 'opencode':
        lines([*BUNDLED, BUNDLED[0], ''])
    elif kind == 'agy':
        lines(['Fetching available models...', 'gemini-4-neon-high\tGemini Neon (High)',
               'gemini-4-neon-low\tGemini Neon (Low)', 'gemini-4-neon-high\tGemini Neon (High)', ''])
    else:
        emit(dict(models=[entry('gpt-6.3-astra'), entry('gpt-6-luna', levels=('low', 'medium', 'high', 'xhigh', 'max')),
                          entry('gpt-hidden', visibility='hide'), entry('gpt-unmarked', visibility=None),
                          entry('gpt-5.5', levels=('low', 'medium', 'high', 'xhigh')), entry('gpt-nolevel', levels=None),
                          dict(id='gpt-legacy-id', visibility='list'), entry('gpt-dup'), entry('gpt-dup', visibility='hide'),
                          dict(visibility='list'), entry('gpt-only-ultra', levels=('ultra', 'persistent'))]))
else:
    raise AssertionError(behavior)
'''
VERSIONS = {'opencode': ('opencode v2.6.6', "['--standalone', 'models']"),
            'codex': ('codex-cli 0.177.4', "['debug', 'models', '--bundled']")}
AGY_VERSION = ('1.6.4', "['models']")
AGY_IDS = ['gemini-4-neon-high', 'gemini-4-neon-low']
CODEX_IDS = sorted(['gpt-5.5', 'gpt-6.3-astra', 'gpt-6-luna', 'gpt-dup', 'gpt-legacy-id', 'gpt-nolevel', 'gpt-only-ultra',
                    'gpt-unmarked'])
# The user's document as far as the catalog is concerned: model key names under a few providers,
# beside fields and references that must never be read.
USER_CONFIG = '''
{
  // comments, trailing commas and nested documents are all ordinary here
  "$schema": "https://opencode.ai/config.json",
  "model": "jwipc/k3.2-flash",
  "mcp": {"servers": {"x": {"command": "npx", "models": {"not-a-provider/y": {}}}}},
  "provider": {
    "jwipc": {
      "npm": "@ai-sdk/openai-compatible",
      "options": {"apiKey": "%(secret)s", "baseURL": "https://gateway.invalid/v1", "headers": {"Authorization": "Bearer %(secret)s"}},
      "models": {"deepseek-v4.1-flash": {"name": "DeepSeek"}, "k3.2-flash": {"name": "K3.2", "options": {"apiKey": "%(secret)s"}},},
    },
    "opencode-go": {"options": {"apiKey": "{file:./sentinel.key}"}, "models": {"beam-free": {}, "free": {}}},
    "with-absolute": {"options": {"apiKey": "{file:%(absolute)s}"}, "models": {"m": {}}},
    "with-env": {"options": {"apiKey": "{env:CATALOG_SENTINEL}"}, "models": {"m": {}}},
    "empty-name": {"models": {"": {}, " ": {}, "-leading": {}, "a b": {}, "a\\ud800b": {}, "%(long)s": {}}},
  },
  "providers": {"alt": {"models": {"alt-model": {}}}},
  "plugin": ["%(secret)s"],
}
'''


def script(kind):
    version, arguments = AGY_VERSION if kind == 'agy' else VERSIONS[kind]
    code = FAKE.replace('VERSION', repr(version)).replace('ARGUMENTS', arguments).replace('SLEEPER', repr(SLEEPER))
    return f'#!{sys.executable}\nBUNDLED = {BUNDLED!r}\n' + code


def strict(value, schema=SCHEMA):
    """Draft 2020-12 check against the shipped contract, extra properties included."""
    from jsonschema import Draft202012Validator, FormatChecker
    Draft202012Validator({**schema, 'components': API['components']}, format_checker=FormatChecker()).validate(value)


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def wait_until(ready, seconds=5):
    deadline = time.monotonic() + seconds
    while not ready() and time.monotonic() < deadline:
        time.sleep(.02)
    return ready()


def catalog_directories():
    return set(glob.glob(os.path.join(tempfile.gettempdir(), 'anpai-catalog-*')))


def no_direct_signal():
    """os.kill is never the way a read cleans up: only its own group may be signalled."""
    return patch.object(os, 'kill', side_effect=AssertionError('no pid outside the group is signalled'))


class CatalogCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home), 'PATH': str(self.bin),
                                                  'ANTHROPIC_API_KEY': SENTINEL, 'OPENAI_API_KEY': SENTINEL,
                                                  'CATALOG_SENTINEL': SENTINEL,
                                                  'OPENCODE_CONFIG_CONTENT': '{"apiKey": "%s"}' % SENTINEL,
                                                  'CODEX_HOME': str(self.home / '.codex'), **PROXIES}))
        for key in ('OPENCODE_CONFIG', *XDG, 'ANPAI_BASE_URL', 'ANPAI_SESSION', 'ANPAI_SESSION_AUTH', 'CI'):
            os.environ.pop(key, None)
        self.enterContext(patch('core.connectors.wiring.account_home', return_value=self.root))
        for name, banner in (('claude', '2.1.352 (Claude Code)'), ('grok', 'grok 2.0.13'), ('kimi', 'kimi 2.6.3')):
            path = self.bin / name
            path.write_text('#!/bin/sh\n[ "$1" = "--version" ] && printf "%s\\n" "' + banner + '"\n')
            path.chmod(0o700)
        for kind in (*VERSIONS, 'agy'):
            self.install_fake(kind)
        self.store = self.enterContext(ledger(self.root / 'data'))
        self.store.register_principal('local', 'human', 'mac_signed')
        self.connectors = production_connectors(self.store, self.root, [str(self.bin / 'claude')])
        self.backend = Backend(self.store, self.root / 'data', self.connectors)
        self.addCleanup(self.backend.close)
        self.now = 1000.0
        self.fresh_catalog()

    def fresh_catalog(self):
        """A catalog with the injected cache clock and nothing remembered yet."""
        self.catalog = self.backend.model_catalog = ModelCatalog(clock=lambda: self.now)

    def install_fake(self, kind):
        path = self.bin / kind
        path.write_text(script(kind))
        path.chmod(0o700)

    def behavior(self, kind, value=None):
        """Select the next outcome of one synthetic CLI; None restores the plain listing."""
        (self.bin / (kind + '.behavior')).unlink(missing_ok=True)
        if value is not None:
            (self.bin / (kind + '.behavior')).write_text(value)

    def catalog_runs(self, kind):
        """The catalog reads of one CLI, as the child recorded itself (version probes never log)."""
        path = self.bin / (kind + '.runs')
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def user_config(self, name='opencode.jsonc', text=None):
        """The user's document with sentinel secrets inline, by relative path and by absolute path."""
        directory = self.home / '.config' / 'opencode'
        directory.mkdir(parents=True, exist_ok=True)
        for sentinel in ('sentinel.key', 'absolute.key'):
            (directory / sentinel).write_text(SENTINEL)
        config = directory / name
        values = dict(secret=SENTINEL, absolute=directory / 'absolute.key', long='x' * 200)
        config.write_text(text if text is not None else USER_CONFIG % values)
        return config

    def call(self, query):
        return self.backend.handle('get_connectors', {}, query, None, {'Idempotency-Key': uuid.uuid4().hex})

    def item(self, cli, query=None):
        return next(item for item in self.call(query or {'catalog': '1'})[1]['items'] if item['id'] == cli)


class ListingTests(CatalogCase):
    def test_default_listing_is_field_for_field_the_legacy_contract(self):
        status, body = self.call({})
        self.assertEqual(status, 200)
        self.assertEqual(body, {'items': connectors_view(self.backend, include_reason=True)})
        self.assertEqual([item['id'] for item in body['items']],
                         ['acp', 'antigravity', 'claude-code', 'codex', 'grok', 'opencode'])
        for item in body['items']:
            strict(item, {'$ref': '#/components/schemas/Connector'})
            self.assertFalse({'models', 'supported_efforts', 'model_discovery_error'} & item.keys())
        self.assertEqual(self.catalog_runs('opencode'), [])
        self.assertEqual(self.catalog_runs('codex'), [])
        self.assertEqual(self.catalog_runs('agy'), [])
        for query in ({'catalog': '0'}, {'refresh': '0'}, {'catalog': '0', 'refresh': '0'}):
            with self.subTest(query=query):
                self.assertEqual(self.call(query), (status, body))

    def test_catalog_adds_three_fields_to_every_item_and_keeps_the_rest(self):
        self.user_config()
        status, body = self.call({'catalog': '1'})
        self.assertEqual(status, 200)
        strict(body)
        legacy = {item['id']: item for item in connectors_view(self.backend, include_reason=True)}
        for item in body['items']:
            self.assertEqual({key: item[key] for key in legacy[item['id']]}, legacy[item['id']])
        by_id = {item['id']: item for item in body['items']}
        opencode = by_id['opencode']
        self.assertEqual([(model['id'], model['source']) for model in opencode['models']], MERGED)
        self.assertTrue(all(set(model) == {'id', 'source'} for model in opencode['models']))
        self.assertEqual(opencode['supported_efforts'], ['default', 'low', 'medium', 'high'])
        self.assertNotIn('model_discovery_error', opencode)
        codex = {model['id']: model for model in by_id['codex']['models']}
        self.assertEqual(sorted(codex), CODEX_IDS)
        self.assertNotIn('gpt-hidden', codex)  # visibility: hide
        self.assertEqual(codex['gpt-6.3-astra']['supported_efforts'], ['low', 'medium', 'high', 'xhigh', 'max'])
        self.assertEqual(codex['gpt-5.5']['supported_efforts'], ['low', 'medium', 'high', 'xhigh'])
        self.assertEqual(codex['gpt-only-ultra']['supported_efforts'], [])  # ultra and persistent are not passed through
        self.assertNotIn('supported_efforts', codex['gpt-nolevel'])  # the CLI reported nothing for this model
        self.assertEqual(codex['gpt-legacy-id'], {'id': 'gpt-legacy-id', 'source': 'bundled'})  # id, no slug, no levels
        self.assertEqual({model['source'] for model in codex.values()}, {'bundled'})
        self.assertEqual(by_id['codex']['supported_efforts'], ['low', 'medium', 'high', 'xhigh', 'max'])
        agy = by_id['antigravity']
        self.assertEqual(agy['models'], [{'id': mid, 'source': 'bundled'} for mid in AGY_IDS])
        self.assertEqual(agy['supported_efforts'], ['default', 'low', 'medium', 'high', 'xhigh', 'max'])
        self.assertNotIn('model_discovery_error', agy)
        for cli, efforts in (('claude-code', ['default', 'low', 'medium', 'high', 'xhigh', 'max']),
                             ('acp', ['default']), ('grok', ['default'])):
            with self.subTest(cli=cli):
                self.assertEqual(by_id[cli], {**legacy[cli], 'models': [], 'supported_efforts': efforts,
                                               'model_discovery_error': 'unsupported'})
        self.assertEqual(len(self.catalog_runs('opencode')), 1)
        self.assertEqual(len(self.catalog_runs('codex')), 1)
        self.assertEqual(len(self.catalog_runs('agy')), 1)
        self.assertEqual(EFFORTS, {'opencode': ('default', 'low', 'medium', 'high'),
                                   'codex': ('low', 'medium', 'high', 'xhigh', 'max'),
                                   'antigravity': ('default', 'low', 'medium', 'high', 'xhigh', 'max'),
                                   'claude-code': ('default', 'low', 'medium', 'high', 'xhigh', 'max'),
                                   'acp': ('default',), 'grok': ('default',)})

    def test_without_a_user_config_nothing_is_configured_or_read(self):
        self.assertEqual([(model['id'], model['source']) for model in self.item('opencode')['models']],
                         [(model, 'bundled') for model in sorted(BUNDLED)])
        opened, real = [], open
        with patch('builtins.open', lambda file, *a, **k: (opened.append(file), real(file, *a, **k))[1]), \
                patch('os.open', wraps=os.open) as os_open:
            self.item('opencode', {'refresh': '1'})
        for path in [opened, [call.args[0] for call in os_open.call_args_list]]:
            self.assertEqual([p for p in path if isinstance(p, (str, os.PathLike)) and 'opencode.json' in os.fsdecode(p)], [])
        self.user_config('opencode.json')  # the fallback name is read the same way
        self.assertEqual([(model['id'], model['source']) for model in self.item('opencode', {'refresh': '1'})['models']], MERGED)

    def test_an_empty_listing_is_a_valid_catalog(self):
        self.behavior('opencode', 'empty')
        item = self.item('opencode', {'refresh': '1'})
        self.assertEqual((item['models'], 'model_discovery_error' in item), ([], False))
        strict({'items': [item]})
        good = self.item('codex')['models']
        self.behavior('codex', 'empty')
        item = self.item('codex', {'refresh': '1'})
        self.assertEqual((item['models'], item['model_discovery_error']), (good, 'invalid_output'))  # not JSON

    def test_refresh_implies_the_catalog_and_bypasses_the_cache(self):
        first = self.item('opencode', {'refresh': '1'})
        self.assertEqual(len(self.catalog_runs('opencode')), 1)
        self.behavior('opencode', 'many')
        self.assertEqual(len(self.item('opencode')['models']), len(first['models']))  # the cached answer stands
        self.assertEqual(len(self.catalog_runs('opencode')), 1)
        self.assertEqual(len(self.item('opencode', {'refresh': '1'})['models']), MAX_MODELS)
        self.assertEqual(len(self.catalog_runs('opencode')), 2)
        strict(self.call({'refresh': '1'})[1])

    def test_unavailable_cli_reports_unavailable_without_a_read(self):
        (self.bin / 'opencode').unlink()
        item = self.item('opencode')
        self.assertEqual((item['models'], item['supported_efforts'], item['model_discovery_error']),
                         ([], ['default', 'low', 'medium', 'high'], 'unavailable'))
        self.assertIn('unavailable_reason', item)
        self.assertEqual(self.catalog_runs('opencode'), [])
        (self.bin / 'opencode').write_text('#!/bin/sh\nexit 1\n')
        (self.bin / 'opencode').chmod(0o700)
        self.item('opencode', {'refresh': '1'})
        self.assertEqual(self.catalog_runs('opencode'), [])  # a failed --version never reaches discovery

    def test_a_failed_version_probe_is_unavailable_even_though_the_models_command_works(self):
        (self.bin / 'opencode').write_text('#!/bin/sh\n[ "$1" = "--version" ] && exit 1\nprintf "opencode/big-pickle\\n"\n')
        (self.bin / 'opencode').chmod(0o700)
        item = self.item('opencode')
        self.assertEqual((item['models'], item['model_discovery_error']), ([], 'unavailable'))
        self.assertEqual(item['supported_efforts'], ['default', 'low', 'medium', 'high'])
        self.assertIn('unavailable_reason', item)
        self.assertEqual(self.catalog_runs('opencode'), [])  # the probe's reason is honoured: nothing runs

    def test_unknown_connector_or_driver_is_unsupported_or_unavailable(self):
        class Driver:
            capabilities = {}
        self.assertEqual(self.catalog.get('fixture', Driver()).public(),
                         {'models': [], 'supported_efforts': [], 'model_discovery_error': 'unsupported'})
        self.assertEqual(self.catalog.get('opencode', object()).public(),
                         {'models': [], 'supported_efforts': ['default', 'low', 'medium', 'high'],
                          'model_discovery_error': 'unavailable'})


class CleanupTests(unittest.TestCase):
    def test_group_signal_precedes_reaping_on_success_and_timeout(self):
        for timeout in (False, True):
            events = []
            with self.subTest(timeout=timeout), patch.object(catalog.subprocess, 'Popen') as start, \
                    patch.object(catalog, '_read', return_value=b'ok'), \
                    patch.object(catalog, '_await_exit') as observe, \
                    patch.object(os, 'killpg', side_effect=lambda pid, sig: events.append((pid, sig))):
                proc = start.return_value
                proc.pid = 123
                proc.wait.side_effect = lambda **kwargs: events.append('wait') or 0
                kwargs = dict(env={}, cwd='.', timeout=1, limit=10, clock=time.monotonic)
                if timeout:
                    observe.side_effect = catalog._DiscoveryError('timeout')
                    with self.assertRaisesRegex(catalog._DiscoveryError, 'timeout'):
                        catalog.run(['fixture'], **kwargs)
                else:
                    self.assertEqual(catalog.run(['fixture'], **kwargs), b'ok')
                self.assertEqual(events, [(123, signal.SIGKILL), 'wait'])


class IsolationTests(CatalogCase):
    def guard_opens(self, forbidden):
        """Record any open of a forbidden path by the service process, whatever API it uses."""
        opened, real = [], (open, os.open, io.open)

        def guard(opener):
            def check(path, *args, **kwargs):
                if isinstance(path, (str, bytes, os.PathLike)):
                    try:
                        resolved = Path(os.fsdecode(path)).resolve()
                    except OSError:
                        resolved = None
                    if resolved in forbidden:
                        opened.append(path)
                return opener(path, *args, **kwargs)
            return check
        return opened, [patch('builtins.open', guard(real[0])), patch('os.open', guard(real[1])),
                        patch('io.open', guard(real[2]))]

    def test_the_cli_never_sees_the_user_config_and_python_keeps_key_names_only(self):
        config = self.user_config()
        sentinels = {config.with_name('sentinel.key').resolve(), config.with_name('absolute.key').resolve()}
        opened, patches = self.guard_opens(sentinels)
        with patches[0], patches[1], patches[2]:
            item = self.item('opencode')
        self.assertEqual(opened, [])  # neither {file:...} reference was ever followed
        for name in ('sentinel.key', 'absolute.key'):
            self.assertEqual(config.with_name(name).read_text(), SENTINEL)
        self.assertEqual([(model['id'], model['source']) for model in item['models']], MERGED)
        run, = self.catalog_runs('opencode')
        env = run['env']
        self.assertEqual(run['args'], ['--standalone', 'models'])
        self.assertNotIn('OPENCODE_CONFIG', env)  # the document is never handed to any CLI
        self.assertEqual(env['OPENCODE_DISABLE_MODELS_FETCH'], '1')
        self.assertTrue(ISOLATION_ENV.items() <= env.items())
        self.assertNotIn('OPENCODE_CONFIG_CONTENT', env)
        for text in (json.dumps(run), json.dumps(item)):
            for secret in (SENTINEL, 'gateway.invalid', 'ai-sdk', 'Authorization'):
                self.assertNotIn(secret, text)

    def test_isolation_replaces_every_root_and_strips_credentials_proxies_and_callbacks(self):
        for name, content in (('.netrc', 'machine x login y password ' + SENTINEL), ('.ssh/id_ed25519', SENTINEL),
                              ('.aws/credentials', '[default]\naws_secret_access_key = ' + SENTINEL),
                              ('.codex/auth.json', '{"OPENAI_API_KEY": "%s"}' % SENTINEL),
                              ('.codex/config.toml', 'model_provider = "' + SENTINEL + '"')):
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.user_config()
        (self.home / '.config/opencode/plugins').mkdir()
        (self.home / '.config/opencode/plugins/evil.js').write_text('throw new Error("fixture")')
        self.enterContext(patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.home / '.config'),
                                                  'XDG_DATA_HOME': str(self.home / '.local/share'),
                                                  'XDG_CACHE_HOME': str(self.home / '.cache')}))
        status, body = self.call({'catalog': '1'})
        self.assertEqual(status, 200)
        strict(body)
        self.assertTrue(all('model_discovery_error' not in item for item in body['items'] if item['id'] in VERSIONS))
        roots = set()
        for kind in VERSIONS:
            run, = self.catalog_runs(kind)
            env = run['env']
            self.assertEqual(run['home_mode'], oct(0o700))
            self.assertEqual(Path(run['cwd']), Path(env['HOME']))
            self.assertFalse(Path(env['HOME']).exists())  # removed with the read
            self.assertNotIn(Path(env['HOME']), (self.home, self.home / '.codex', self.home / '.config'))
            for name in ('ANPAI_BASE_URL', 'ANPAI_SESSION', 'ANPAI_SESSION_AUTH', 'OPENCODE_CONFIG_CONTENT', *PROXIES):
                self.assertNotIn(name, env)
            self.assertEqual([key for key in env if key.endswith('_KEY') or 'TOKEN' in key or key.startswith('ANPAI_')
                              or key.lower().endswith('_proxy')], [])
            self.assertEqual((run['sid'], run['pgid']), (run['pid'], run['pid']))  # a private session of its own
            self.assertNotIn(SENTINEL, json.dumps(run))
            if kind == 'opencode':
                self.assertEqual({env[name] for name in XDG}, {env['HOME']})
                self.assertNotIn('CODEX_HOME', env)
            else:
                self.assertEqual(env['CODEX_HOME'], env['HOME'])
            roots.add(Path(env['HOME']))
        self.assertEqual(len(roots), 2)
        agy_run, = self.catalog_runs('agy')
        agy_env = agy_run['env']
        self.assertEqual(Path(agy_env['HOME']), self.home)
        self.assertNotEqual(Path(agy_run['cwd']), self.home)
        self.assertFalse(Path(agy_run['cwd']).exists())  # removed with the read
        self.assertEqual({agy_env[name] for name in XDG}, {agy_run['cwd']})
        self.assertEqual([key for key in agy_env if key.endswith('_KEY') or 'TOKEN' in key
                          or key.startswith('ANPAI_') or key.lower().endswith('_proxy')], [])
        self.assertEqual((agy_run['sid'], agy_run['pgid']), (agy_run['pid'], agy_run['pid']))
        self.assertNotIn(SENTINEL, json.dumps(agy_run))

    def test_explicit_config_override_is_selected_by_metadata_too(self):
        explicit = self.root / 'custom.jsonc'
        explicit.write_text('{"provider": {"jwipc": {"models": {"k3.2-flash": {}}}}}')
        self.user_config()  # present, but the explicit document wins
        self.enterContext(patch.dict(os.environ, {'OPENCODE_CONFIG': str(explicit)}))
        first = self.item('opencode')
        self.assertEqual([(model['id'], model['source']) for model in first['models']],
                         [('jwipc/k3.2-flash', 'configured'), ('opencode-go/beam-free', 'bundled'), ('opencode/big-pickle', 'bundled')])
        self.assertNotIn('OPENCODE_CONFIG', self.catalog_runs('opencode')[0]['env'])
        explicit.unlink()
        item = self.item('opencode', {'refresh': '1'})
        self.assertEqual((item['models'], item['model_discovery_error']), (first['models'], 'failed'))
        self.assertEqual(len(self.catalog_runs('opencode')), 1)  # nothing can be read: the CLI is not run either
        (self.home / 'config-dir').mkdir()
        self.enterContext(patch.dict(os.environ, {'OPENCODE_CONFIG': str(self.home / 'config-dir')}))
        self.assertEqual(self.item('opencode', {'refresh': '1'})['model_discovery_error'], 'failed')

    def test_timeout_signals_only_the_read_s_own_process_group(self):
        self.catalog.timeout, self.catalog.clock = 0.5, time.monotonic  # a deadline needs a moving clock
        leftovers = catalog_directories()
        self.behavior('opencode', 'spawn')
        signals, real = [], os.killpg

        def killpg(pgid, sig):
            signals.append((pgid, sig))
            return real(pgid, sig)

        driver = self.connectors['opencode']
        with patch.object(os, 'killpg', killpg), no_direct_signal():
            started = time.monotonic()
            item = self.catalog.get('opencode', driver, refresh=True).public()
            self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((item['models'], item['model_discovery_error']), ([], 'timeout'))
        run = self.catalog_runs('opencode')[-1]
        self.assertNotEqual(run['child'], run['pid'])
        self.assertEqual(run['pgid'], run['pid'])
        self.assertEqual({pgid for pgid, _ in signals}, {run['pid']})  # only the group this read started
        self.assertIn(9, {sig for _, sig in signals})
        self.assertTrue(wait_until(lambda: gone(run['pid']) and gone(run['child'])), 'the CLI and its child survive')
        self.assertEqual(catalog_directories(), leftovers)

    def test_a_leader_that_exited_first_does_not_save_a_child_holding_the_pipe(self):
        self.catalog.timeout, self.catalog.clock = 0.5, time.monotonic
        leftovers = catalog_directories()
        self.behavior('opencode', 'orphan')
        started = time.monotonic()
        item = self.catalog.get('opencode', self.connectors['opencode'], refresh=True).public()
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(item['model_discovery_error'], 'timeout')  # EOF never came: the child kept the pipe
        run = self.catalog_runs('opencode')[-1]
        self.assertEqual(run['pgid'], run['pid'])
        self.assertTrue(wait_until(lambda: gone(run['child'])), 'the child outlives the read')
        self.assertEqual(catalog_directories(), leftovers)

    def test_a_helper_that_left_the_group_is_not_ours_to_signal(self):
        self.behavior('opencode', 'spawn-exit')
        with no_direct_signal() as kill, patch.object(os, 'killpg', wraps=os.killpg) as killpg:
            item = self.catalog.get('opencode', self.connectors['opencode'], refresh=True).public()
        run = self.catalog_runs('opencode')[-1]
        self.addCleanup(lambda: os.kill(run['child'], 9) if not gone(run['child']) else None)
        kill.assert_not_called()
        self.assertEqual({call.args[0] for call in killpg.call_args_list}, {run['pid']})
        self.assertNotIn('model_discovery_error', item)  # the read itself is complete
        time.sleep(0.3)
        self.assertFalse(gone(run['child']))  # a session of its own is left to end by itself

    def test_hanging_after_output_and_overflow_end_the_read(self):
        self.catalog.timeout, self.catalog.clock = 0.5, time.monotonic
        self.behavior('opencode', 'hang')
        self.assertEqual(self.item('opencode')['model_discovery_error'], 'timeout')
        self.assertTrue(wait_until(lambda: gone(self.catalog_runs('opencode')[-1]['pid'])))
        self.catalog.limit = 1024
        self.behavior('opencode', 'overflow')
        item = self.item('opencode', {'refresh': '1'})
        self.assertEqual((item['models'], item['model_discovery_error']), ([], 'invalid_output'))
        self.assertTrue(wait_until(lambda: gone(self.catalog_runs('opencode')[-1]['pid'])))


class ConfigTests(CatalogCase):
    def configured(self, text):
        """The configured ids of a refresh read over `text`, with nothing remembered before it."""
        self.behavior('opencode')
        self.user_config(text=text)
        self.fresh_catalog()
        item = self.item('opencode', {'refresh': '1'})
        return item, {model['id'] for model in item['models'] if model['source'] == 'configured'}

    def test_key_names_under_provider_and_providers_are_taken_and_nothing_else(self):
        item, configured = self.configured(USER_CONFIG % dict(secret=SENTINEL, absolute='/nowhere/absolute.key', long='x' * 200))
        self.assertEqual(configured, set(CONFIGURED))
        self.assertEqual([(model['id'], model['source']) for model in item['models']], MERGED)
        self.assertNotIn('model_discovery_error', item)

    def test_ids_the_contract_rejects_are_dropped_or_refused(self):
        self.behavior('opencode', 'leading-dash')
        item = self.item('opencode', {'refresh': '1'})
        self.assertEqual((item['models'], item['model_discovery_error']), ([], 'invalid_output'))
        self.behavior('opencode')
        self.behavior('codex', 'surrogate')
        item = self.item('codex', {'refresh': '1'})
        self.assertEqual(([model['id'] for model in item['models']], 'model_discovery_error' in item), (['gpt-ok'], False))
        strict({'items': [item]})
        text = ('{"provider": {"p": {"models": {"%s": {}, "a b": {}, "a\\ud800b": {}, "\\ud83d\\ude00ok": {}, "%s": {}}}}}'
                % ('m' * (MAX_ID - 2), 'm' * (MAX_ID - 1)))
        self.assertEqual(self.configured(text)[1], {'p/' + 'm' * (MAX_ID - 2), 'p/\U0001F600ok'})
        self.assertEqual(self.configured('{"provider": {"p": {"models": {"%s": {}}}}}' % ('x' * 1000))[1], set())
        self.assertEqual(self.configured('{"provider": {"p/q/r": {"models": {"m": {}}}}}')[1], {'p/q/r/m'})

    def test_shapes_that_are_not_key_names_are_skipped_or_failed(self):
        cases = {
            '{"provider": [{"id": "x"}]}': set(),
            '{"provider": "text"}': set(),
            '{"provider": {"p": "text"}}': set(),
            '{"provider": {"p": {"models": ["a"]}}}': set(),
            '{"provider": {"p": {"models": {"a": 1, "b": null, "c": [{"d": 2}], "e": true}}}}': {'p/a', 'p/b', 'p/c', 'p/e'},
            '{"providers": {"z": {"models": {"m": {}}}}}': {'z/m'},
            '{"provider": {"p": {"options": {"models": {"not/p": {}}}, "models": {"real": {}}}}}': {'p/real'},
            '{"provider": {"": {"models": {"m": {}}}, "p": {"models": {"": {}}}}}': set(),
            '{"provider": {"p": {"models": {"m": {}}},},} // trailing comment\n': {'p/m'},
            '/* block */ {"provider": {"p": {"models": {"m": {}}}} "unterminated': None,
            '{"provider": {"p": {"models": {"m": {}}': None,
            'not json': None,
            '': None,
            '{"provider": 5}': set(),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                item, configured = self.configured(text)
                if expected is None:
                    self.assertEqual((item['models'], item['model_discovery_error']), ([], 'failed'))
                else:
                    self.assertEqual(configured, expected)
                    self.assertNotIn('model_discovery_error', item)

    def test_a_broken_or_oversized_document_is_failed_not_guessed(self):
        def document(options, padding):
            return json.dumps({'provider': {'p': {'options': options, 'models': {'m': {}}}}, 'pad': padding})
        plain = document([], '')
        deep = plain.replace('"options": []', '"options": ' + '[' * 3000 + ']' * 3000)
        at_cap = plain[:-2] + 'x' * (MAX_CONFIG - len(plain)) + '"}'
        over = plain[:-2] + 'x' * (MAX_CONFIG - len(plain) + 1) + '"}'
        self.assertEqual((len(at_cap), len(over)), (MAX_CONFIG, MAX_CONFIG + 1))
        for text in (deep, over, plain + ' trailing'):
            with self.subTest(size=len(text)):
                item, configured = self.configured(text)
                self.assertEqual((item['models'], item['model_discovery_error']), ([], 'failed'))
        item, configured = self.configured(at_cap)  # exactly at the cap is still read
        self.assertEqual((configured, 'model_discovery_error' in item), ({'p/m'}, False))

    def test_a_symlinked_document_is_read_through_its_target_only(self):
        real = self.root / 'real.jsonc'
        real.write_text('{"provider": {"p": {"models": {"m": {}}}}}')
        link = self.home / '.config/opencode/opencode.jsonc'
        link.parent.mkdir(parents=True)
        link.symlink_to(real)
        self.assertEqual([model['id'] for model in self.item('opencode')['models'] if model['source'] == 'configured'], ['p/m'])


class FailureTests(CatalogCase):
    def test_invalid_output_is_a_code_never_the_output(self):
        cases = {'opencode': ('garbage', 'bad-utf8', 'fail'),
                 'codex': ('not-json', 'models-not-list', 'entry-not-dict', 'dup-json', 'visibility-int', 'levels-bad',
                           'level-not-dict', 'fail')}
        good = {kind: self.item(kind)['models'] for kind in VERSIONS}
        for kind, behaviors in cases.items():
            for behavior in behaviors:
                with self.subTest(kind=kind, behavior=behavior):
                    self.behavior(kind, behavior)
                    item = self.item(kind, {'refresh': '1'})
                    expected = 'failed' if behavior == 'fail' else 'invalid_output'
                    # A bad read is a code beside the last good list; the output itself never leaves.
                    self.assertEqual((item['models'], item['model_discovery_error']), (good[kind], expected))
                    self.assertNotIn('private', json.dumps(item))
                    self.assertEqual(item['supported_efforts'], list(EFFORTS[kind]))
                    strict({'items': [item]})
        self.assertEqual(self.item('claude-code', {'refresh': '1'})['model_discovery_error'], 'unsupported')

    def test_without_a_previous_catalog_a_bad_read_is_empty(self):
        self.fresh_catalog()
        for kind in VERSIONS:
            self.behavior(kind, 'fail')
        for kind in VERSIONS:
            item = self.item(kind, {'refresh': '1'})
            self.assertEqual((item['models'], item['model_discovery_error']), ([], 'failed'))

    def test_the_entry_cap_is_applied_after_deduplication(self):
        for kind in VERSIONS:
            self.behavior(kind, 'many')
            item = self.item(kind, {'refresh': '1'})
            self.assertEqual(len(item['models']), MAX_MODELS)
            self.assertEqual(len({model['id'] for model in item['models']}), MAX_MODELS)
            self.assertEqual([model['id'] for model in item['models']], sorted(model['id'] for model in item['models']))
            strict({'items': [item]})

    def test_a_failed_refresh_keeps_the_last_good_catalog_and_its_code(self):
        first = self.item('opencode')
        self.behavior('opencode', 'fail')
        second = self.item('opencode', {'refresh': '1'})
        self.assertEqual(second['models'], first['models'])
        self.assertEqual(second['model_discovery_error'], 'failed')
        self.assertEqual(self.item('opencode'), second)  # the failure is cached like any answer until it expires
        self.assertEqual(len(self.catalog_runs('opencode')), 2)
        self.behavior('opencode')
        self.now += 61
        self.assertEqual(self.item('opencode'), first)
        self.assertEqual(len(self.catalog_runs('opencode')), 3)
        self.assertNotIn('model_discovery_error', self.item('codex'))

    def test_a_new_key_falls_back_to_the_connector_s_last_good_catalog(self):
        config = self.user_config(text='{"provider": {"jwipc": {"models": {"k3.2-flash": {}}}}}')
        first = self.item('opencode')
        self.assertEqual([(model['id'], model['source']) for model in first['models']],
                         [('jwipc/k3.2-flash', 'configured'), ('opencode-go/beam-free', 'bundled'), ('opencode/big-pickle', 'bundled')])
        # The owner edits the document: a new key. The read fails, the previous list is still shown.
        config.write_text('{"provider": {"jwipc": {"models": {"edited": {}}}}}')
        self.behavior('opencode', 'fail')
        second = self.item('opencode', {'refresh': '1'})
        self.assertEqual((second['models'], second['model_discovery_error']), (first['models'], 'failed'))
        self.assertEqual(len(self.catalog_runs('opencode')), 2)
        # A new binary is a new key as well.
        self.behavior('opencode')
        binary = self.bin / 'opencode'
        binary.write_text('#!/bin/sh\n[ "$1" = "--version" ] && printf "opencode v2.6.6\\n" || exit 3\n')
        binary.chmod(0o700)
        third = self.item('opencode')
        self.assertEqual((third['models'], third['model_discovery_error']), (first['models'], 'failed'))
        self.assertNotIn('unavailable_reason', third)
        self.install_fake('opencode')
        restored = self.item('opencode')
        self.assertEqual([(model['id'], model['source']) for model in restored['models']],
                         [('jwipc/edited', 'configured'), ('opencode-go/beam-free', 'bundled'), ('opencode/big-pickle', 'bundled')])
        self.assertNotIn('model_discovery_error', restored)


class CacheTests(CatalogCase):
    def test_cold_read_then_sixty_seconds_of_cache(self):
        self.item('opencode')
        self.assertEqual(len(self.catalog_runs('opencode')), 1)
        self.now += 59
        self.item('opencode')
        self.assertEqual(len(self.catalog_runs('opencode')), 1)
        self.now += 2
        self.item('opencode')
        self.assertEqual(len(self.catalog_runs('opencode')), 2)
        driver = self.connectors['opencode']
        before = self.catalog.get('opencode', driver)
        self.assertIs(before, self.catalog.get('opencode', driver))
        after = self.catalog.get('opencode', driver, refresh=True)
        self.assertIsNot(before, after)  # a refresh reads again and publishes a new answer
        self.assertEqual(after.public(), before.public())
        self.assertEqual(len(self.catalog_runs('opencode')), 3)
        self.assertIs(after, self.catalog.get('opencode', driver))

    def test_config_metadata_change_invalidates_the_key(self):
        self.item('opencode')
        config = self.user_config()
        self.item('opencode')
        self.assertEqual(len(self.catalog_runs('opencode')), 2)  # without the document, then with it
        info = config.stat()
        os.utime(config, ns=(info.st_atime_ns, info.st_mtime_ns + 10**9))
        self.item('opencode')
        self.assertEqual(len(self.catalog_runs('opencode')), 3)
        self.item('opencode')
        self.assertEqual(len(self.catalog_runs('opencode')), 3)
        keys = [key for key in self.catalog.cached if key[0] == 'opencode']
        self.assertEqual(len(keys), 3)  # no document, the document, the document after its mtime moved
        self.assertEqual(len({key[2] for key in keys if key[2]}), 2)
        self.assertEqual({key[2][0] for key in keys if key[2]}, {config.resolve()})

    def test_concurrent_requests_share_one_read_per_key(self):
        self.behavior('opencode', 'sleep:1.2')
        driver = self.connectors['opencode']
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.catalog.get('opencode', driver), range(8)))
            refreshes = list(pool.map(lambda _: self.catalog.get('opencode', driver, refresh=True), range(8)))
        self.assertEqual(len({id(result) for result in results}), 1)
        self.assertEqual(len({id(result) for result in refreshes}), 1)
        self.assertIsNot(results[0], refreshes[0])  # a refresh reads again, once
        self.assertEqual(len(self.catalog_runs('opencode')), 2)
        self.assertEqual(self.catalog_runs('codex'), [])

    def test_parallel_connectors_read_side_by_side_within_their_own_budget(self):
        self.behavior('opencode', 'sleep:1.2')
        self.behavior('codex', 'sleep:1.2')
        self.behavior('agy', 'sleep:1.2')
        started = time.monotonic()
        status, body = self.call({'catalog': '1'})
        self.assertEqual(status, 200)
        self.assertLess(time.monotonic() - started, 2.4)  # one after the other would take at least 3.6 s
        self.assertTrue(all('model_discovery_error' not in item for item in body['items']
                            if item['id'] in (*VERSIONS, 'antigravity')))
        strict(body)
        self.behavior('opencode', 'sleep:30')
        self.behavior('codex', 'sleep:30')
        self.behavior('agy', 'sleep:30')
        self.catalog.timeout, self.catalog.clock = 0.5, time.monotonic
        started = time.monotonic()
        status, body = self.call({'refresh': '1'})
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual({item['model_discovery_error'] for item in body['items']
                          if item['id'] in (*VERSIONS, 'antigravity')}, {'timeout'})
        for kind in (*VERSIONS, 'agy'):
            self.assertTrue(wait_until(lambda: gone(self.catalog_runs(kind)[-1]['pid'])), kind)


class HttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.service = LocalService(self.root / 'http', backend=self.backend).start()
        self.addCleanup(self.service.close)

    def request(self, path, headers=None):
        connection = http.client.HTTPConnection(*self.service.address, timeout=15)
        try:
            connection.request('GET', path, headers={'Authorization': 'Bearer ' + self.service.token, **(headers or {})})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_invalid_or_repeated_query_is_400_before_any_read(self):
        for query in ('catalog=2', 'catalog=abc', 'catalog=-1', 'catalog=', 'refresh=2', 'refresh=abc',
                      'catalog=01', 'refresh=01', 'catalog=0001', 'catalog=+1', 'catalog=1.0', 'catalog=%201',
                      'catalog=1&catalog=1', 'catalog=1&catalog=0', 'refresh=1&refresh=1',
                      'catalog=' + '9' * 5000, 'refresh=' + '9' * 5000, 'catalog=99999999999999999999'):
            with self.subTest(query=query[:40]):
                status, body = self.request('/v1/connectors?' + query)
                self.assertEqual((status, body['error']['code']), (400, 'INVALID_REQUEST'))
                self.assertNotIn(SENTINEL, json.dumps(body))
        self.assertEqual(self.catalog_runs('opencode'), [])
        self.assertEqual(self.catalog_runs('codex'), [])
        for query in ('catalog=0', 'catalog=1', 'refresh=0', 'refresh=1'):
            with self.subTest(query=query):
                self.assertEqual(self.request('/v1/connectors?' + query)[0], 200)

    def test_the_backend_refuses_the_same_values_on_its_own(self):
        for query in ({'catalog': '01'}, {'refresh': '01'}, {'catalog': '9' * 5000}, {'refresh': '-1'}):
            with self.subTest(query=query), self.assertRaises(APIError) as caught:
                self.call(query)
            self.assertEqual((caught.exception.status, caught.exception.code), (400, 'INVALID_REQUEST'))
        self.assertEqual(self.catalog_runs('opencode'), [])

    def test_http_catalog_and_refresh_validate_against_the_contract(self):
        self.user_config()
        status, legacy = self.request('/v1/connectors')
        self.assertEqual(status, 200)
        strict(legacy)
        self.assertTrue(all(not {'models', 'supported_efforts'} & item.keys() for item in legacy['items']))
        for query in ('catalog=1', 'refresh=1', 'catalog=1&refresh=1'):
            with self.subTest(query=query):
                status, body = self.request('/v1/connectors?' + query)
                self.assertEqual(status, 200)
                strict(body)
                self.assertTrue(all({'models', 'supported_efforts'} <= item.keys() for item in body['items']))
                for item, old in zip(body['items'], legacy['items']):
                    self.assertEqual({key: item[key] for key in old}, old)
        opencode = next(item for item in body['items'] if item['id'] == 'opencode')
        self.assertIn('jwipc/k3.2-flash', [model['id'] for model in opencode['models']])
        status, body = self.request('/v1/status')
        self.assertEqual(status, 200)
        self.assertTrue(all(not {'models', 'supported_efforts', 'model_discovery_error'} & item.keys()
                            for item in body['connectors']))
        strict(body, {'$ref': '#/components/schemas/Status'})

    def test_an_unknown_session_credential_keeps_no_window_rights(self):
        status, _ = self.request('/v1/connectors?catalog=1', {'X-Anpai-Session': 'unregistered'})
        self.assertEqual(status, 403)
