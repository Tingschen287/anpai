"""Claude Code, Codex and Grok Build cells with the real adapters over fake HOMEs; no real CLI directory is touched."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
import uuid

from core.backend.events import ledger
from core.distribute import Corrupt, adapters, rules, sync
from core.distribute.adapters import _formats
from core.intake.content import ContentFiles

SKILL = '---\nname: m5-fixture\ndescription: Synthetic skill.\n---\nSynthetic skill body.\n'
RULE = 'Synthetic managed rule.\n'
MCP = {"id": "m5-fixture", "command": "/usr/bin/false", "args": ["--synthetic"]}
GUARD = {"id": "m5-fixture", "event": "PreToolUse", "matcher": "M5FixtureNeverMatches", "command": "/usr/bin/false"}
SOURCES = {'skill': SKILL, 'rule': RULE, 'mcp': json.dumps(MCP), 'guard': json.dumps(GUARD)}
MINE = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}
# The frozen expectations table (drafts/cli-distribution-expectations.md), rows of these three CLIs.
# Grok Build uses each guard's stable ID as its hook file name.
CELLS = {
    ('claude', 'skill'): '.claude/skills/m5-fixture/SKILL.md', ('claude', 'mcp'): '.claude.json',
    ('claude', 'rule'): '.claude/CLAUDE.md', ('claude', 'guard'): '.claude/settings.json',
    ('codex', 'skill'): '.agents/skills/m5-fixture/SKILL.md', ('codex', 'mcp'): '.codex/config.toml',
    ('codex', 'rule'): '.codex/AGENTS.md', ('codex', 'guard'): '.codex/hooks.json',
    ('grok', 'skill'): '.grok/skills/m5-fixture/SKILL.md', ('grok', 'mcp'): '.grok/config.toml',
    ('grok', 'rule'): '.grok/AGENTS.md',
    ('grok', 'guard'): '.grok/hooks/m5-fixture.json',
}
DIRECTORIES = {'claude', 'claude/.claude', 'claude/.claude/skills', 'claude/.claude/skills/m5-fixture',
               'codex', 'codex/.agents', 'codex/.agents/skills', 'codex/.agents/skills/m5-fixture', 'codex/.codex',
               'grok', 'grok/.grok', 'grok/.grok/skills', 'grok/.grok/skills/m5-fixture', 'grok/.grok/hooks'}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def single(values):
    if len(values) != 1:
        raise AssertionError(f'expected one entry, got {len(values)}')
    return values[0]


def validate(cli, kind, path):
    """The expectations the acceptance driver holds for a distributed file."""
    if kind == 'skill':
        return path.read_text() == SKILL
    if kind == 'rule':
        return path.read_bytes() == rules.block(RULE.encode())
    data = tomllib.loads(path.read_text()) if path.suffix == '.toml' else json.loads(path.read_text())
    if kind == 'mcp':
        server = data['mcp_servers' if cli in ('codex', 'grok') else 'mcpServers'][MCP['id']]
        return (server['command'], server['args']) == (MCP['command'], MCP['args'])
    group = single(data['hooks']['PreToolUse'])
    handler = single(group['hooks'])
    return (handler['type'], group['matcher'], handler['command']) == ('command', GUARD['matcher'], GUARD['command'])


class FakeHomes(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.homes = {cli: self.root / 'cli' / cli for cli in ('claude', 'codex', 'grok')}
        for home in self.homes.values():
            home.mkdir(parents=True)
        self.store = ledger(self.root / 'data')
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.files = ContentFiles(self.root / 'data')
        self.backend = SimpleNamespace(store=self.store, data_dir=self.root / 'data', distribution_roots=dict(self.homes))

    def register(self, kind, cli, text, enabled=True):
        ref = self.files.save(text)
        self.store.put_content(ref['sha256'], ref['path'], 'local')
        return self.store.m5.create_distribution({'id': uuid.uuid4().hex, 'kind': kind, 'source': ref,
                                                  'targets': [cli], 'enabled': enabled})

    def hash_of(self, row):
        return self.store.m5.get_distribution(row['id'])['last_hash']

    def empty_homes(self):
        for home in self.homes.values():
            shutil.rmtree(home)
            home.mkdir()

    def tree(self):
        """Mode and content (or link target) of everything under the fake HOMEs."""
        return {path.relative_to(self.root / 'cli').as_posix(): (stat.S_IMODE(path.lstat().st_mode), os.readlink(path)
                if path.is_symlink() else None if path.is_dir() else path.read_bytes())
                for path in (self.root / 'cli').rglob('*')}


class CliAdapterTests(FakeHomes):
    def test_every_supported_cell_lands_on_the_frozen_path_in_the_cli_format(self):
        disabled = self.register('skill', 'claude', SKILL.replace('m5-fixture', 'm5-disabled'), enabled=False)
        rows = {(cli, kind): self.register(kind, cli, SOURCES[kind]) for cli, kind in CELLS}
        self.assertEqual(sync.run(self.backend, write=True), [])
        for (cli, kind), row in rows.items():
            path = self.homes[cli] / CELLS[cli, kind]
            self.assertTrue(path.is_file() and not path.is_symlink(), f'{cli}/{kind} has no target')
            self.assertTrue(validate(cli, kind, path), f'{cli}/{kind} is not in the CLI format')
            self.assertEqual(self.hash_of(row), digest(path.read_bytes()), f'{cli}/{kind} last_hash')
        tree = self.tree()
        files = {name for name, entry in tree.items() if entry[1] is not None}
        self.assertEqual(files, {f'{cli}/{relative}' for (cli, _), relative in CELLS.items()})
        self.assertEqual({name for name, entry in tree.items() if entry[1] is None}, DIRECTORIES)
        self.assertEqual({name: entry[0] for name, entry in tree.items() if name in files}, {name: 0o644 for name in files})
        self.assertIsNone(self.hash_of(disabled))
        self.assertEqual((sync.run(self.backend, write=True), sync.run(self.backend, write=False)), ([], []))
        self.assertEqual(self.tree(), tree)

    def test_grok_guards_need_ids_and_same_matcher_keeps_separate_targets(self):
        no_id = {key: value for key, value in GUARD.items() if key != 'id'}
        missing = self.register('guard', 'grok', json.dumps(no_id))
        first = self.register('guard', 'grok', json.dumps(GUARD))
        second = self.register('guard', 'grok', json.dumps({**GUARD, 'id': 'other-guard', 'command': '/bin/true'}))
        self.assertEqual(sync.run(self.backend, write=True), ['corrupt:grok:guard'])
        hooks = self.homes['grok'] / '.grok/hooks'
        self.assertEqual({path.name for path in hooks.iterdir()}, {'m5-fixture.json', 'other-guard.json'})
        self.assertIsNone(self.hash_of(missing))
        for row, name in ((first, 'm5-fixture.json'), (second, 'other-guard.json')):
            self.assertEqual(self.hash_of(row), digest((hooks / name).read_bytes()))
        self.assertEqual(sync.run(self.backend, write=False), ['corrupt:grok:guard'])

    def test_same_id_guard_update_replaces_the_command_and_keeps_other_guards(self):
        hooks = self.homes['grok'] / '.grok/hooks'
        hooks.mkdir(parents=True)
        user_file = hooks / 'user-guard.json'
        user_bytes = json.dumps({'hooks': {'PreToolUse': [MINE]}}, indent=2).encode() + b'\n'
        user_file.write_bytes(user_bytes)
        first = self.register('guard', 'grok', json.dumps(GUARD))
        other = self.register('guard', 'grok', json.dumps({**GUARD, 'id': 'other-guard'}))
        self.assertEqual(sync.run(self.backend, write=True), [])
        other_bytes = (hooks / 'other-guard.json').read_bytes()
        self.store.m5.set_distribution_enabled(first['id'], False)
        updated = self.register('guard', 'grok', json.dumps({**GUARD, 'command': '/bin/true'}))
        self.assertEqual(sync.run(self.backend, write=True), [])
        written = (hooks / 'm5-fixture.json').read_bytes()
        self.assertEqual(json.loads(written)['hooks']['PreToolUse'], [group({**GUARD, 'command': '/bin/true'})])
        self.assertEqual(self.hash_of(updated), digest(written))
        self.assertEqual(((hooks / 'other-guard.json').read_bytes(), self.hash_of(other)), (other_bytes, digest(other_bytes)))
        self.assertEqual(user_file.read_bytes(), user_bytes)
        self.assertEqual(sync.run(self.backend, write=False), [])

    def test_grok_refuses_ambiguous_update_without_touching_destination(self):
        first = self.register('guard', 'grok', json.dumps(GUARD))
        self.assertEqual(sync.run(self.backend, write=True), [])
        path = self.homes['grok'] / CELLS['grok', 'guard']
        document = json.loads(path.read_bytes())
        user = {"matcher": GUARD['matcher'], "hooks": [{"type": "command", "command": "echo user"}]}
        document['hooks']['PreToolUse'].insert(0, user)
        original = json.dumps(document).encode()
        path.write_bytes(original)
        self.store.m5.set_distribution_enabled(first['id'], False)
        updated = self.register('guard', 'grok', json.dumps({**GUARD, 'command': '/bin/true'}))
        self.assertEqual(sync.run(self.backend, write=True),
                         ['corrupt:grok:guard:.grok/hooks/m5-fixture.json'])
        self.assertEqual(path.read_bytes(), original)
        self.assertIsNone(self.hash_of(updated))

    def test_check_reports_drift_of_managed_content_only_and_never_writes(self):
        for cli, kind in CELLS:
            self.register(kind, cli, SOURCES[kind])
        self.assertEqual(sync.run(self.backend, write=True), [])
        settings = self.homes['claude'] / '.claude/settings.json'
        data = json.loads(settings.read_text())
        data['hooks']['PreToolUse'].insert(0, MINE)
        data['model'] = 'opus'
        settings.write_text(json.dumps(data, indent=2) + '\n')
        self.assertEqual(sync.run(self.backend, write=False), [])
        (self.homes['claude'] / CELLS['claude', 'skill']).write_bytes(SKILL.encode() + b'\nsynthetic drift\n')
        config = self.homes['codex'] / '.codex/config.toml'
        config.write_bytes(config.read_bytes().replace(b"'--synthetic'", b"'--tampered'"))
        settings.write_text(json.dumps({**data, 'hooks': {'PreToolUse': data['hooks']['PreToolUse'][:1]}}, indent=2) + '\n')
        before = self.tree()
        self.assertEqual(sync.run(self.backend, write=False), [
            'hash_mismatch:claude:skill:.claude/skills/m5-fixture/SKILL.md', 'hash_mismatch:claude:guard:.claude/settings.json',
            'hash_mismatch:codex:mcp:.codex/config.toml'])
        self.assertEqual(self.tree(), before)
        self.assertEqual((sync.run(self.backend, write=True), sync.run(self.backend, write=False)), ([], []))
        self.assertTrue(validate('codex', 'mcp', config))
        repaired = json.loads(settings.read_text())
        self.assertEqual((repaired['model'], repaired['hooks']['PreToolUse']), ('opus', [MINE, group(GUARD)]))

    def test_merged_targets_keep_the_users_bytes_and_layout(self):
        home = self.homes['claude'] / '.claude.json'
        user = {"numStartups": 7, "mcpServers": {"other": {"command": "other", "args": []}}}
        home.write_text(json.dumps(user, indent=4, ensure_ascii=True) + '\n')
        settings = self.homes['claude'] / '.claude/settings.json'
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [group(GUARD)]}}, indent=2) + '\n')
        unchanged = settings.read_bytes()
        hooks = self.homes['codex'] / '.codex/hooks.json'
        hooks.parent.mkdir(parents=True)
        hooks.write_text('{"hooks":{"SessionStart":[{"hooks":[{"type":"command","command":"echo hi"}]}]}}')
        config = self.homes['codex'] / '.codex/config.toml'
        mine = 'model = "fixture"\r\n\r\n[mcp_servers.other]\r\ncommand = "other"\r\n\r\n'.encode()
        config.write_bytes(mine)
        guard, codex_guard = self.register('guard', 'claude', SOURCES['guard']), self.register('guard', 'codex', SOURCES['guard'])
        server = self.register('mcp', 'claude', SOURCES['mcp'])
        first = self.register('mcp', 'codex', SOURCES['mcp'])
        self.assertEqual(sync.run(self.backend, write=True), [])
        merged = json.loads(home.read_text())
        self.assertEqual((merged['numStartups'], merged['mcpServers']['other'],
                          merged['mcpServers']['m5-fixture'], 'id' in merged['mcpServers']['m5-fixture']),
                         (7, user['mcpServers']['other'], {"command": "/usr/bin/false", "args": ["--synthetic"]}, False))
        self.assertEqual(home.read_text(), json.dumps(merged, indent=4, ensure_ascii=True) + '\n')
        self.assertEqual((settings.read_bytes(), self.hash_of(guard)), (unchanged, digest(unchanged)))
        codex_hooks = json.loads(hooks.read_text())
        self.assertEqual((list(codex_hooks['hooks']), single(codex_hooks['hooks']['PreToolUse'])['matcher'], '\n' in hooks.read_text()),
                         (['SessionStart', 'PreToolUse'], GUARD['matcher'], False))
        self.assertEqual(self.hash_of(codex_guard), digest(hooks.read_bytes()))
        written = config.read_bytes()
        self.assertTrue(written.startswith(mine))
        self.assertEqual({name: entry['command'] for name, entry in tomllib.loads(written.decode())['mcp_servers'].items()},
                         {'other': 'other', 'm5-fixture': '/usr/bin/false'})
        self.assertEqual(self.hash_of(first), digest(written))
        # A changed source replaces the managed entry in place; the user's bytes stay.
        self.store.m5.set_distribution_enabled(first['id'], False)
        second = self.register('mcp', 'codex', json.dumps({**MCP, 'args': ['--changed']}))
        self.assertEqual(sync.run(self.backend, write=True), [])
        replaced = config.read_bytes()
        self.assertTrue(replaced.startswith(mine))
        self.assertEqual((b"--synthetic" in replaced, b"args = ['--changed']" in replaced, replaced.count(b'anpai-managed')),
                         (False, True, 2))
        self.assertEqual(self.hash_of(second), digest(replaced))
        self.assertEqual(self.hash_of(server), digest(home.read_bytes()))

    def test_unparsable_or_forged_targets_are_corrupt_and_left_alone(self):
        block = adapters.find('codex', 'mcp').render(None, SOURCES['mcp'].encode())
        lines = block.splitlines(keepends=True)
        broken = [
            ('claude', 'mcp', b'{not json'), ('claude', 'mcp', b'[]'), ('claude', 'mcp', b'{"mcpServers": []}'),
            ('claude', 'guard', b'{"hooks": {"PreToolUse": "none"}}'), ('claude', 'guard', b'{"hooks": []}'),
            ('codex', 'mcp', b'model = '), ('codex', 'mcp', b'[mcp_servers.m5-fixture]\ncommand = "user"\n'),
            ('codex', 'mcp', b'[mcp_servers]\nm5-fixture = { command = "user" }\n'),
            ('codex', 'mcp', block * 2), ('codex', 'mcp', lines[0] * 2 + b''.join(lines[1:])),
            ('codex', 'mcp', b''.join(lines[1:])), ('codex', 'mcp', b''.join(lines[:-1])),
            ('codex', 'mcp', block[:-1] + b'x'), ('codex', 'mcp', b'[mcp_servers.m5-fixture]\n' + block),
        ]
        for cli, kind, content in broken:
            with self.subTest(cli=cli, kind=kind, content=content):
                self.empty_homes()
                row = self.register(kind, cli, SOURCES[kind])
                relative = CELLS[cli, kind]
                (self.homes[cli] / relative).parent.mkdir(parents=True, exist_ok=True)
                (self.homes[cli] / relative).write_bytes(content)
                before = self.tree()
                self.assertEqual(sync.run(self.backend, write=True), [f'corrupt:{cli}:{kind}:{relative}'])
                self.assertEqual((self.tree(), self.hash_of(row)), (before, None))
                self.assertEqual(sync.run(self.backend, write=False), [f'corrupt:{cli}:{kind}:{relative}'])
                self.store.m5.set_distribution_enabled(row['id'], False)


def group(guard):
    return {"matcher": guard['matcher'], "hooks": [{"type": "command", "command": guard['command']}]}


class SourceTests(unittest.TestCase):
    """A source names its own target; one that cannot is refused before any path exists."""

    def corrupt(self, cli, kind, content):
        with self.assertRaises(Corrupt):
            adapters.find(cli, kind).relative_path(content.encode() if isinstance(content, str) else content)

    def test_sources_that_cannot_name_a_target_are_refused(self):
        for text in ('no frontmatter\n', '---\nname: ../x\n---\n', '---\nname: a/b\n---\n', '---\nname: .hidden\n---\n',
                     '---\ndescription: x\n', '---\nname: "unterminated\n---\n', '---\n  name: nested\n---\n'):
            self.corrupt('claude', 'skill', text)
        for item in ({'command': 'x'}, {'id': 5, 'command': 'x'}, {'id': '', 'command': 'x'}, {'id': 'x'},
                     {'id': 'a\tb', 'command': 'x'}, {'id': 'x', 'command': ' '}, {'id': 'x', 'command': 5}):
            self.corrupt('claude', 'mcp', json.dumps(item))
        for item in ({'event': 'PreToolUse'}, {'event': 'PreToolUse', 'command': ' '}, {'command': 'x'},
                     {'event': 'PreToolUse', 'type': 'http', 'url': 'https://example.invalid'},
                     {'event': 'PreToolUse', 'matcher': 'Bash|Write', 'command': 'x', 'type': 'prompt'}):
            self.corrupt('claude', 'guard', json.dumps(item))
        for content in (b'[]', b'"text"', b'NaN', b'{', b'\xff\xfe', b'', b'{"id": "m5-fixture", "command": "x", "args": [NaN]}'):
            self.corrupt('codex', 'mcp', content)
        self.assertEqual(adapters.find('kimi', 'skill').relative_path(SKILL.encode()),
                         '.kimi-code/skills/m5-fixture/SKILL.md')

    def test_hook_files_require_safe_ids_and_use_them_as_names(self):
        grok = adapters.find('grok', 'guard')
        self.assertEqual(grok.relative_path(SOURCES['guard'].encode()), CELLS['grok', 'guard'])
        self.assertEqual(grok.relative_path(json.dumps({**GUARD, 'timeout': 3}).encode()),
                         '.grok/hooks/m5-fixture.json')
        self.assertEqual(grok.relative_path(json.dumps({**GUARD, 'id': 'another-guard'}).encode()),
                         '.grok/hooks/another-guard.json')
        self.assertEqual(single(json.loads(grok.render(None, SOURCES['guard'].encode()).decode())
                               ['hooks']['PreToolUse'])['hooks'],
                         [{"type": "command", "command": GUARD['command']}])
        for item in ({'event': 'PreToolUse', 'matcher': GUARD['matcher'], 'command': GUARD['command']},
                     {'event': 'PreToolUse', 'command': 'x'},
                     {'event': 'Stop', 'matcher': 'Bash|Write', 'command': 'x'},
                     {**GUARD, 'id': '../x'}, {**GUARD, 'id': None}, {**GUARD, 'id': '.hidden'},
                     {**GUARD, 'id': 'a/b'}, {**GUARD, 'id': ''}, {**GUARD, 'id': 'x' * 65}):
            self.corrupt('grok', 'guard', json.dumps(item))
            with self.assertRaises(Corrupt):
                grok.render(None, json.dumps(item).encode())

    def test_hook_file_update_replaces_its_guard_group_and_keeps_user_groups(self):
        adapter = adapters.find('grok', 'guard')
        old = json.dumps(GUARD).encode()
        updated = json.dumps({**GUARD, 'command': '/bin/true'}).encode()
        first = adapter.render(None, old)
        self.assertEqual(adapter.render(first, old), first)
        second = adapter.render(first, updated)
        self.assertEqual(adapter.render(second, updated), second)
        commands = [item['hooks'][0]['command'] for item in json.loads(second)['hooks']['PreToolUse']]
        self.assertEqual(commands, ['/bin/true'])
        duplicated = {"hooks": {"PreToolUse": [group(GUARD), group({**GUARD, 'command': '/bin/true'})]}}
        with self.assertRaises(Corrupt):
            adapter.render(json.dumps(duplicated).encode(), updated)
        mine = {"matcher": "UserTool", "hooks": [{"type": "command", "command": "echo user"}]}
        user = {"model": "fixture", "hooks": {"PreToolUse": [mine, group(GUARD)],
                                              "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}]}}
        kept = json.loads(adapter.render(json.dumps(user, indent=2).encode(), updated))
        self.assertEqual((kept['model'], kept['hooks']['Stop'], kept['hooks']['PreToolUse']),
                         ('fixture', user['hooks']['Stop'], [mine, group({**GUARD, 'command': '/bin/true'})]))
        user_single = {"model": "fixture", "hooks": {"PreToolUse": [mine],
                                                     "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}]}}
        kept_single = json.loads(adapter.render(json.dumps(user_single).encode(), old))
        self.assertEqual((kept_single['model'], kept_single['hooks']['Stop'], kept_single['hooks']['PreToolUse']),
                         ('fixture', user_single['hooks']['Stop'], [mine, group(GUARD)]))
        foreign = {"hooks": {"PreToolUse": [mine, {"matcher": "Other", "hooks": [{"type": "command", "command": "echo other"}]}]}}
        added = json.loads(adapter.render(json.dumps(foreign).encode(), old))['hooks']['PreToolUse']
        self.assertEqual(added[:2], foreign['hooks']['PreToolUse'])
        self.assertEqual(added[2], group(GUARD))
        for bad in (b'{"hooks": {"PreToolUse": {}}}', b'{"hooks": {"PreToolUse": [123]}}'):
            with self.assertRaises(Corrupt):
                adapter.render(bad, old)

    def test_grok_refuses_ambiguous_same_matcher_or_multi_handler_groups(self):
        adapter = adapters.find('grok', 'guard')
        updated = json.dumps({**GUARD, 'command': '/bin/true'}).encode()
        user = {"matcher": GUARD['matcher'], "hooks": [{"type": "command", "command": "echo user"}]}
        managed = group(GUARD)
        multi = {**managed, "hooks": [*managed['hooks'], *user['hooks']]}
        for groups in ([user, managed], [managed, user], [multi]):
            with self.subTest(groups=groups):
                original = json.dumps({"hooks": {"PreToolUse": groups}}).encode()
                with self.assertRaises(Corrupt):
                    adapter.render(original, updated)
        for handler in ({"type": "http", "url": "https://example.invalid"}, "invalid"):
            with self.subTest(handler=handler):
                original = json.dumps({"hooks": {"PreToolUse": [{**managed, "hooks": [handler]}]}}).encode()
                with self.assertRaises(Corrupt):
                    adapter.render(original, updated)

    def test_grok_adds_guard_without_taking_over_a_lone_user_group(self):
        adapter = adapters.find('grok', 'guard')
        for event, matcher in (('Stop', GUARD['matcher']), ('PreToolUse', 'UserTool')):
            with self.subTest(event=event, matcher=matcher):
                user = {"matcher": matcher, "hooks": [{"type": "command", "command": "echo user"}]}
                original = {"hooks": {event: [user]}}
                expected = json.loads(json.dumps(original))
                expected['hooks'].setdefault(GUARD['event'], []).append(group(GUARD))
                self.assertEqual(json.loads(adapter.render(json.dumps(original).encode(), SOURCES['guard'].encode())),
                                 expected)

    def test_grok_update_keeps_existing_group_fields(self):
        adapter = adapters.find('grok', 'guard')
        managed = {**group(GUARD), "user_field": True}
        original = {"hooks": {"PreToolUse": [managed]}}
        updated = {**GUARD, 'command': '/bin/true'}
        expected = {"hooks": {"PreToolUse": [{**group(updated), "user_field": True}]}}
        self.assertEqual(json.loads(adapter.render(json.dumps(original).encode(), json.dumps(updated).encode())),
                         expected)

    def test_values_render_into_json_and_toml_and_read_back(self):
        entry = {"command": "x", "args": ["a b", "it's", 'say "hi"', 'line\nbreak', 'tab\t'], "env": {"A": "1", "B": ""},
                 "enabled": True, "timeout": 3, "ratio": 1.5, "negative": -2, "nested": {"list": [{"url": "https://éxample.invalid/"}]},
                 "empty": {}, "none": []}
        source = json.dumps({"id": "fixture.server", **entry}).encode()
        for cli, relative in (('codex', '.codex/config.toml'), ('claude', '.claude.json')):
            adapter = adapters.find(cli, 'mcp')
            self.assertEqual(adapter.relative_path(source), relative)
            written = adapter.render(None, source)
            self.assertEqual(adapter.render(written, source), written)
            text = written.decode()
            data = tomllib.loads(text) if relative.endswith('.toml') else json.loads(text)
            table = data['mcp_servers' if cli == 'codex' else 'mcpServers']['fixture.server']
            self.assertEqual(table, entry)
        for bad in ({'id': 'x', 'command': 'x', 'env': None}, {'id': 'x', 'command': 'x', 'n': float('inf')},
                    {'id': 'x', 'command': 'x', 'n': 2 ** 64}, {'id': 'x', 'command': 'x', 'n': float('nan')}):
            with self.subTest(bad=bad), self.assertRaises(Corrupt):
                adapters.find('codex', 'mcp').render(None, json.dumps(bad).encode())
        with self.assertRaises(Corrupt):
            adapters.find('claude', 'mcp').render(None, json.dumps({'id': 'x', 'command': 'x', 'n': float('nan')}).encode())

    def test_json_layouts_are_kept_and_empty_files_get_ours(self):
        mcp = adapters.find('claude', 'mcp')
        source = SOURCES['mcp'].encode()
        user = {"a": [1, {"b": "é"}], "z": {"k": None}}
        merged = {**user, "mcpServers": {"m5-fixture": {"command": "/usr/bin/false", "args": ["--synthetic"]}}}
        for layer in _formats._LAYOUTS:
            for tail in ('', '\n'):
                existing = (json.dumps(user, **layer) + tail).encode()
                with self.subTest(layer=layer, tail=tail):
                    written = mcp.render(existing, source)
                    self.assertEqual(written, (json.dumps(merged, **layer) + tail).encode())
                    self.assertEqual(mcp.render(written, source), written)
        self.assertEqual(mcp.render(b'', source), mcp.render(None, source))
        self.assertEqual(mcp.render(b'  \n', source), mcp.render(None, source))
        self.assertEqual(mcp.render(b'{ "a" : 1 }', source),
                         b'{\n  "a": 1,\n  "mcpServers": {\n    "m5-fixture": {\n      "command": "/usr/bin/false",\n'
                         b'      "args": [\n        "--synthetic"\n      ]\n    }\n  }\n}\n')
        self.assertEqual(mcp.render(b'{"mcpServers": {"m5-fixture": {"command": "/usr/bin/false", "args": ["--synthetic"]}}}', source),
                         b'{"mcpServers": {"m5-fixture": {"command": "/usr/bin/false", "args": ["--synthetic"]}}}')


if __name__ == '__main__':
    unittest.main()
