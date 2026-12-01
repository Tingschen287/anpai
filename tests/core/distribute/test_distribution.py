"""Distribution with synthetic adapters and temporary CLI homes; no real CLI directory is touched."""
import hashlib
import http.client as http_client
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
import uuid

from core.api import LocalService
from core.backend import Backend, distribution_routes
from core.backend.events import ledger
from core.distribute import Corrupt, Rejected, adapters, rules, sync
from core.distribute.paths import Target
from core.identity import ProofAuthority
from core.intake.content import ContentFiles

START = '<!-- >>> rules-sync-core-block 核心规范（rules-sync.py 生成，勿手改） -->'
END = '<!-- <<< rules-sync-core-block 核心规范（rules-sync.py 生成，勿手改） -->'
RULE = 'Synthetic managed rule.\n'
SKILL = '.claude/skills/fixture/SKILL.md'
BEFORE, AFTER = b'# outside first\r\n', b'# outside last\n'


def rule_block(rule):
    return (START + '\n' + rule + END + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Verbatim:
    """A synthetic skill format: the file holds the content and nothing else."""

    def __init__(self, path):
        self.path = path

    def relative_path(self, content):
        return self.path

    def render(self, existing, content):
        return content


ADAPTERS = {('claude', 'skill'): Verbatim(SKILL), ('claude', 'rule'): adapters.RuleAdapter('.claude/CLAUDE.md')}


def call(service, method, path, data=None, **headers):
    call = {'Authorization': 'Bearer ' + service.token, 'Idempotency-Key': 'key',
            'Content-Type': 'application/json', **headers}
    conn = http_client.HTTPConnection(*service.address, timeout=4)
    try:
        conn.request(method, path, None if data is None else json.dumps(data).encode(), call)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


class DistributionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home, self.outside = self.root / 'home', self.root / 'outside'
        (self.home / '.claude').mkdir(parents=True)
        self.outside.mkdir()
        self.sentinel = self.outside / 'sentinel'
        self.sentinel.write_bytes(b'unchanged')
        self.target = self.home / '.claude/CLAUDE.md'
        self.store = ledger(self.root / 'data')
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.files = ContentFiles(self.root / 'data')
        self.enterContext(adapters.override(ADAPTERS))
        self.backend = SimpleNamespace(store=self.store, data_dir=self.root / 'data',
                                       distribution_roots={'claude': self.home})

    def register(self, kind, clis, text=RULE, enabled=True):
        ref = self.files.save(text)
        self.store.put_content(ref['sha256'], ref['path'], 'local')
        return self.store.m5.create_distribution({'id': uuid.uuid4().hex, 'kind': kind, 'source': ref,
                                                  'targets': list(clis), 'enabled': enabled})

    def hashes(self):
        return [row['last_hash'] for row in self.store.m5.list_distributions()]

    def tree(self):
        """Mode and content (or link target) of everything under the fixture root."""
        return {path.relative_to(self.root).as_posix(): (stat.S_IMODE(path.lstat().st_mode), os.readlink(path)
                if path.is_symlink() else None if path.is_dir() else path.read_bytes())
                for path in self.root.rglob('*')}

    def test_rule_block_keeps_every_outside_byte_and_refuses_broken_markers(self):
        old, new = BEFORE + rule_block('old\n') + AFTER, BEFORE + rule_block(RULE) + AFTER
        self.assertEqual([rules.render(data, RULE.encode()) for data in (old, new, None, b'')],
                         [new, new, rule_block(RULE), rule_block(RULE)])
        self.assertEqual(rules.render(b'user text', RULE.encode()), b'user text\n\n' + rule_block(RULE))
        crlf = b'intro\r\n' + START.encode() + b'\r\nold\r\n' + END.encode() + b'\r\noutro'
        self.assertEqual(rules.render(crlf, RULE.encode()), b'intro\r\n' + rule_block(RULE) + b'outro')
        broken = (rule_block(RULE) * 2, (START + '\n').encode(), b'<!-- <<< rules-sync-core-block -->\n',
                  BEFORE + (END + '\n' + START + '\n').encode())
        for existing in broken:
            with self.subTest(existing=existing), self.assertRaises(Corrupt):
                rules.render(existing, RULE.encode())
        with self.assertRaises(Corrupt):
            rules.render(old, (RULE + START + '\n').encode())

    def test_targets_refuse_unsafe_destinations_before_writing(self):
        current = BEFORE + rule_block(RULE) + AFTER
        self.target.write_bytes(BEFORE + rule_block('old\n') + AFTER)
        self.target.chmod(0o640)
        with Target(self.home, '.claude/CLAUDE.md') as target:
            self.assertEqual([target.write(rules.render(target.existing, RULE.encode())) for _ in range(2)], [True, False])
        self.assertEqual((self.target.read_bytes(), stat.S_IMODE(self.target.stat().st_mode)), (current, 0o640))
        with Target(self.home, SKILL) as target:
            self.assertEqual((target.existing, target.write(b'new')), (None, True))
        self.assertEqual((self.home / SKILL).read_bytes(), b'new')
        self.target.unlink()
        self.target.symlink_to(self.sentinel)
        before = self.tree()
        with self.assertRaises(Rejected) as refused:
            Target(self.home, '.claude/CLAUDE.md')
        self.assertEqual((refused.exception.code, self.tree()), ('link_escape', before))
        self.target.unlink()
        self.target.write_bytes(b'old')
        self.target.chmod(0o400)
        self.target.parent.chmod(0o500)
        if not os.access(self.target, os.W_OK):
            before = self.tree()
            with Target(self.home, '.claude/CLAUDE.md') as target, self.assertRaises(Rejected) as refused:
                target.write(b'new')
            self.assertEqual((refused.exception.code, self.tree()), ('read_only', before))
        self.target.parent.chmod(0o700)
        for root, relative, code in ((self.root / 'missing', '.claude/CLAUDE.md', 'unregistered'),
                                     (self.home, '.claude', 'not_a_file')):
            with self.subTest(relative=relative), self.assertRaises(Rejected) as refused:
                Target(root, relative)
            self.assertEqual(refused.exception.code, code)
        for relative in ('../outside/sentinel', '/etc/passwd', '.claude//CLAUDE.md'):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                Target(self.home, relative)
        self.assertEqual(self.target.read_bytes(), b'old')

    def test_sync_writes_supported_cells_only_and_check_reports_drift_without_writing(self):
        self.enterContext(adapters.override({**ADAPTERS, ('codex', 'skill'): Verbatim('.agents/skills/fixture/SKILL.md'),
                                            ('grok', 'rule'): adapters.RuleAdapter('.grok/AGENTS.md')}))
        self.backend.distribution_roots['codex'] = self.outside
        self.target.write_bytes(BEFORE + rule_block('old\n') + AFTER)
        rule, skill = self.register('rule', ['claude']), self.register('skill', ['claude'], 'Synthetic skill.\n')
        both = self.register('skill', ['codex', 'kimi'], 'Partial skill.\n')
        other = [self.register('skill', ['kimi'], 'Unknown cell.\n'), self.register('rule', ['grok']),
                 self.register('rule', ['claude'], 'Disabled rule.\n', enabled=False)]
        pending = self.hashes()
        refused = ['unsupported:kimi:skill', 'unsupported:kimi:skill', 'unregistered:grok:rule']
        self.assertEqual(sync.run(self.backend, write=True), refused)
        current = BEFORE + rule_block(RULE) + AFTER
        hashes = self.hashes()
        self.assertEqual(hashes[:2], [digest(current), digest(b'Synthetic skill.\n')])
        self.assertEqual(hashes[2:], pending[2:])
        self.assertEqual((self.target.read_bytes(), (self.outside / '.agents/skills/fixture/SKILL.md').read_bytes()),
                         (current, b'Partial skill.\n'))
        self.assertEqual({path.name for path in (self.home / '.claude').iterdir()}, {'CLAUDE.md', 'skills'})
        self.assertEqual(sync.run(self.backend, write=False), [])
        (self.home / SKILL).write_bytes(b'Synthetic skill.\ndrift\n')
        self.target.write_bytes(rule_block(RULE) * 2)
        before = self.tree()
        self.assertEqual(sync.run(self.backend, write=False), ['corrupt:claude:rule:.claude/CLAUDE.md',
                                                               'hash_mismatch:claude:skill:' + SKILL])
        self.assertEqual(self.tree(), before)
        self.assertEqual(sync.run(self.backend, write=True), ['corrupt:claude:rule:.claude/CLAUDE.md', *refused])
        self.assertEqual(((self.home / SKILL).read_bytes(), self.target.read_bytes()),
                         (b'Synthetic skill.\n', rule_block(RULE) * 2))


class DistributionRouteTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = ledger(directory)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.backend = Backend(self.store, directory, proofs=ProofAuthority(self.store, 'local', b'k' * 32))
        self.service = LocalService(directory, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)
        self.enterContext(adapters.override(ADAPTERS))
        self.home = directory / 'home'
        self.home.mkdir()
        distribution_routes.configure(self.backend, {'claude': str(self.home)})

    def test_routes_register_sync_and_check_through_the_service(self):
        with self.assertRaises(ValueError):
            distribution_routes.configure(self.backend, {'claude': 'relative/path'})
        status, ref = call(self.service, 'POST', '/v1/content', {'text': RULE, 'media_type': 'text/plain'})
        self.assertEqual(status, 201)
        body = {'kind': 'rule', 'source': ref, 'targets': ['claude'], 'enabled': True}
        forged = call(self.service, 'POST', '/v1/distribution', {**body, 'source': {**ref, 'sha256': '0' * 64}})
        window = call(self.service, 'POST', '/v1/distribution', body, **{'X-Anpai-Session': 'fixture'})
        self.assertEqual((forged[0], window[0], call(self.service, 'POST', '/v1/distribution/sync', {})[0]), (400, 403, 400))
        status, item = call(self.service, 'POST', '/v1/distribution', body)
        self.assertEqual((status, item['last_hash'], item['targets'], item['source']), (201, 'pending', ['claude'], ref))
        status, receipt = call(self.service, 'POST', '/v1/distribution/sync')
        self.assertEqual((status, receipt['passed'], receipt['issues']), (201, True, []))
        self.assertEqual((self.home / '.claude/CLAUDE.md').read_bytes(), rule_block(RULE))
        self.assertEqual(call(self.service, 'POST', '/v1/distribution/sync')[1], receipt)
        (self.home / '.claude/CLAUDE.md').write_bytes(b'drift')
        checkup = call(self.service, 'GET', '/v1/distribution/check')
        self.assertEqual((checkup[0], checkup[1]['passed'], checkup[1]['issues']),
                         (200, False, ['hash_mismatch:claude:rule:.claude/CLAUDE.md']))
        status, page = call(self.service, 'GET', '/v1/distribution')
        self.assertEqual((status, page['next_after'], page['items'][0]['last_hash'], page['items'][0]['id']),
                         (200, None, digest(rule_block(RULE)), item['id']))
        action = {'target': {'kind': 'core'}, 'action': 'start_connector', 'arguments': {}}
        self.assertEqual(call(self.service, 'POST', '/v1/actions', action)[0], 400)


if __name__ == '__main__':
    unittest.main()
