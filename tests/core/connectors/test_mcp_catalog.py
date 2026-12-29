"""Read-only, zero-secret-leak tests for local MCP server discovery."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.connectors.mcp_catalog import MAX_FILE_BYTES, discover_local_mcps, is_valid_mcp_name


class McpCatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_discovers_and_merges_all_four_sources_without_leaking_secrets(self):
        secrets = (
            'SYNTHETIC_BEARER_TOKEN_111',
            'SYNTHETIC_API_KEY_222',
            'SYNTHETIC_ENV_PASS_333',
            'SYNTHETIC_URL_SECRET_444',
            'SYNTHETIC_OAUTH_BLOB_555',
            'SYNTHETIC_CODEX_KEY_666',
        )
        # 1. OpenCode JSONC (both top-level mcp.<name> and mcp.servers.<name>, comments, trailing commas)
        opencode_path = self.home / '.config/opencode/opencode.jsonc'
        opencode_path.parent.mkdir(parents=True)
        opencode_path.write_text(
            '{\n'
            '  // comment with secret: SYNTHETIC_API_KEY_222\n'
            '  "provider": {"p": {"options": {"apiKey": "SYNTHETIC_API_KEY_222"}}},\n'
            '  "mcp": {\n'
            '    /* block comment */\n'
            '    "mail": {"type": "local", "command": ["mail-mcp", "--token", "SYNTHETIC_BEARER_TOKEN_111"],\n'
            '             "environment": {"PASSWORD": "SYNTHETIC_ENV_PASS_333"}},\n'
            '    "remote-docs": {"type": "remote", "url": "https://example.invalid/mcp?key=SYNTHETIC_URL_SECRET_444",\n'
            '                    "headers": {"Authorization": "Bearer SYNTHETIC_BEARER_TOKEN_111"}},\n'
            '    "anpai": {"type": "local", "command": ["should-be-filtered"]},\n'
            '    "bad name": {"type": "local"},\n'
            '    "servers": {\n'
            '      "nested_tool": {"type": "local", "command": ["nested"]},\n'
            '      "anpai": {"type": "local"},\n'
            '    },\n'
            '  },\n'
            '}\n',
            encoding='utf-8',
        )

        # 2. Claude ~/.claude.json
        claude_path = self.home / '.claude.json'
        claude_path.write_text(
            json.dumps({
                'oauthAccount': {'token': 'SYNTHETIC_OAUTH_BLOB_555'},
                'mcpServers': {
                    'mail': {'command': 'mail-cli', 'args': ['--secret', 'SYNTHETIC_BEARER_TOKEN_111'],
                             'env': {'TOKEN': 'SYNTHETIC_ENV_PASS_333'}},
                    'onepage': {'type': 'sse', 'url': 'https://onepage.invalid/sse?token=SYNTHETIC_URL_SECRET_444',
                                'headers': {'X-Api-Key': 'SYNTHETIC_API_KEY_222'}},
                    'http-by-url': {'url': 'https://api.invalid/?k=SYNTHETIC_URL_SECRET_444'},
                    'http-by-type': {'type': 'http'},
                    'anpai': {'command': 'anpai'},
                    'invalid/slash': {'command': 'x'},
                    'a' * 65: {'command': 'too-long'},
                },
            }),
            encoding='utf-8',
        )

        # 3. Antigravity ~/.gemini/antigravity-cli/mcp/
        ag_dir = self.home / '.gemini/antigravity-cli/mcp'
        ag_dir.mkdir(parents=True)
        (ag_dir / 'onepage').mkdir()
        (ag_dir / 'playwright').mkdir()
        (ag_dir / 'anpai').mkdir()
        (ag_dir / 'bad dir').mkdir()
        oauth_file = ag_dir / 'mcp_oauth_tokens.json'
        oauth_file.write_text(json.dumps({'token': 'SYNTHETIC_OAUTH_BLOB_555'}), encoding='utf-8')
        # Even if unreadable, discovery never opens files in the antigravity directory.
        oauth_file.chmod(0o000)
        self.addCleanup(lambda: oauth_file.chmod(0o600))

        # 4. Codex ~/.codex/config.toml
        codex_path = self.home / '.codex/config.toml'
        codex_path.parent.mkdir(parents=True)
        codex_path.write_text(
            '[mcp_servers.mail]\n'
            'command = "mail-bin"\n'
            '[mcp_servers.mail.env]\n'
            'SECRET = "SYNTHETIC_CODEX_KEY_666"\n'
            '[mcp_servers.mail.tools]\n'
            'allow = ["all"]\n'
            '[mcp_servers.ssh-mcp-server]\n'
            'command = "ssh-mcp"\n'
            '[mcp_servers."dotted.srv"]\n'
            'command = "dot"\n'
            '[mcp_servers."dotted.srv".env]\n'
            'API_KEY = "SYNTHETIC_CODEX_KEY_666"\n'
            '[mcp_servers.anpai]\n'
            'command = "reserved"\n'
            '[mcp_servers.bad/name]\n'
            'command = "bad"\n',
            encoding='utf-8',
        )

        claude_before = claude_path.read_bytes()
        opencode_before = opencode_path.read_bytes()
        codex_before = codex_path.read_bytes()

        items = discover_local_mcps(home=self.home)
        self.assertEqual(items, [
            {'name': 'dotted.srv', 'sources': ['codex'], 'transport': 'unknown'},
            {'name': 'http-by-type', 'sources': ['claude'], 'transport': 'http'},
            {'name': 'http-by-url', 'sources': ['claude'], 'transport': 'http'},
            {'name': 'mail', 'sources': ['claude', 'codex', 'opencode'], 'transport': 'stdio'},
            {'name': 'nested_tool', 'sources': ['opencode'], 'transport': 'stdio'},
            {'name': 'onepage', 'sources': ['antigravity', 'claude'], 'transport': 'http'},
            {'name': 'playwright', 'sources': ['antigravity'], 'transport': 'unknown'},
            {'name': 'remote-docs', 'sources': ['opencode'], 'transport': 'http'},
            {'name': 'ssh-mcp-server', 'sources': ['codex'], 'transport': 'unknown'},
        ])

        serialized = json.dumps(items)
        for secret in secrets:
            self.assertNotIn(secret, serialized)
        self.assertNotIn('anpai', {item['name'] for item in items})
        self.assertNotIn('servers', {item['name'] for item in items})
        self.assertNotIn('mcp_oauth_tokens.json', {item['name'] for item in items})

        # Strictly read-only: no source file was touched.
        self.assertEqual(claude_path.read_bytes(), claude_before)
        self.assertEqual(opencode_path.read_bytes(), opencode_before)
        self.assertEqual(codex_path.read_bytes(), codex_before)

    def test_opencode_falls_back_to_json_when_jsonc_missing(self):
        opencode_json = self.home / '.config/opencode/opencode.json'
        opencode_json.parent.mkdir(parents=True)
        opencode_json.write_text(json.dumps({
            'mcp': {'servers': {'alpha': {'type': 'remote'}}}
        }), encoding='utf-8')
        self.assertEqual(discover_local_mcps(home=self.home), [
            {'name': 'alpha', 'sources': ['opencode'], 'transport': 'http'},
        ])

    def test_antigravity_config_discovers_and_upgrades_transports_without_decoding_values(self):
        config = self.home / '.gemini/config/mcp_config.json'
        config.parent.mkdir(parents=True)
        command = 'fixture-command'
        env_value = 'fixture-env-value'
        url = 'https://example.invalid/fixture'
        header = 'fixture-header-value'
        contents = json.dumps({'mcpServers': {
            'qiaoshou': {'command': command, 'env': {'EXAMPLE': env_value}},
            'remote': {'url': url, 'headers': {'Authorization': header}},
        }})
        config.write_text(contents, encoding='utf-8')
        expected = [
            {'name': 'qiaoshou', 'sources': ['antigravity'], 'transport': 'stdio'},
            {'name': 'remote', 'sources': ['antigravity'], 'transport': 'http'},
        ]
        with patch('core.connectors.mcp_catalog.json.loads', wraps=json.loads) as decode:
            self.assertEqual(discover_local_mcps(home=self.home), expected)
            for item in expected:
                (self.home / '.gemini/antigravity-cli/mcp' / item['name']).mkdir(parents=True)
            items = discover_local_mcps(home=self.home)
            self.assertEqual(items, expected)
        for value in (command, env_value, url, header):
            self.assertNotIn(value, json.dumps(items))
            for call in decode.call_args_list:
                self.assertNotIn(value.encode(), call.args[0])
        self.assertEqual(config.read_text(encoding='utf-8'), contents)

    def test_antigravity_rejects_symlinked_config_and_keeps_directory_results(self):
        (self.home / '.gemini/antigravity-cli/mcp/qiaoshou').mkdir(parents=True)
        config = self.home / '.gemini/config/mcp_config.json'
        config.parent.mkdir(parents=True)
        target = self.home / 'linked-config.json'
        target.write_text('{"mcpServers":{"qiaoshou":{"command":"fixture"}}}', encoding='utf-8')
        config.symlink_to(target)
        self.assertEqual(discover_local_mcps(home=self.home), [
            {'name': 'qiaoshou', 'sources': ['antigravity'], 'transport': 'unknown'},
        ])

    def test_antigravity_keeps_directory_results_on_invalid_config(self):
        (self.home / '.gemini/antigravity-cli/mcp/qiaoshou').mkdir(parents=True)
        config = self.home / '.gemini/config/mcp_config.json'
        config.parent.mkdir(parents=True)
        config.write_text('{"mcpServers":{"qiaoshou":{"command":"fixture"}}', encoding='utf-8')
        self.assertEqual(discover_local_mcps(home=self.home), [
            {'name': 'qiaoshou', 'sources': ['antigravity'], 'transport': 'unknown'},
        ])

    def test_skips_symlinks_and_oversized_files_safely(self):
        outside = self.home / 'outside'
        outside.mkdir()
        real_claude = outside / 'real.json'
        real_claude.write_text(json.dumps({'mcpServers': {'leaked': {'command': 'x'}}}), encoding='utf-8')
        (self.home / '.claude.json').symlink_to(real_claude)

        real_opencode = outside / 'real.jsonc'
        real_opencode.write_text('{"mcp": {"leaked_oc": {"type": "local"}}}', encoding='utf-8')
        opencode_dir = self.home / '.config/opencode'
        opencode_dir.mkdir(parents=True)
        (opencode_dir / 'opencode.jsonc').symlink_to(real_opencode)

        real_codex = outside / 'real.toml'
        real_codex.write_text('[mcp_servers.leaked_codex]\n', encoding='utf-8')
        codex_dir = self.home / '.codex'
        codex_dir.mkdir(parents=True)
        (codex_dir / 'config.toml').symlink_to(real_codex)

        ag_dir = self.home / '.gemini/antigravity-cli/mcp'
        ag_dir.mkdir(parents=True)
        real_subdir = outside / 'linked_srv'
        real_subdir.mkdir()
        (ag_dir / 'linked_srv').symlink_to(real_subdir)
        (ag_dir / 'real_srv').mkdir()

        self.assertEqual(discover_local_mcps(home=self.home), [
            {'name': 'real_srv', 'sources': ['antigravity'], 'transport': 'unknown'},
        ])

        # Oversized files (> 2 MiB) are skipped without raising.
        (self.home / '.claude.json').unlink()
        oversize = '{"mcpServers":{"big":{"command":"x"}},"pad":"' + ('a' * (MAX_FILE_BYTES + 1024)) + '"}'
        (self.home / '.claude.json').write_text(oversize, encoding='utf-8')
        (codex_dir / 'config.toml').unlink()
        (codex_dir / 'config.toml').write_text('[mcp_servers.huge]\n' + ('# ' + 'x' * 1000 + '\n') * 2200,
                                              encoding='utf-8')
        self.assertEqual(discover_local_mcps(home=self.home), [
            {'name': 'real_srv', 'sources': ['antigravity'], 'transport': 'unknown'},
        ])

    def test_empty_home_and_corrupt_files_do_not_crash(self):
        self.assertEqual(discover_local_mcps(home=self.home), [])
        (self.home / '.claude.json').write_text('{not valid json', encoding='utf-8')
        opencode_dir = self.home / '.config/opencode'
        opencode_dir.mkdir(parents=True)
        (opencode_dir / 'opencode.jsonc').write_text('/* unterminated comment', encoding='utf-8')
        self.assertEqual(discover_local_mcps(home=self.home), [])

    def test_is_valid_mcp_name(self):
        for good in ('mail', 'ssh-mcp-server', 'tool.v1_2', 'A' * 64):
            self.assertTrue(is_valid_mcp_name(good), good)
        for bad in ('', 'anpai', 'bad name', 'a/b', 'a\x00b', 'A' * 65, None, 123):
            self.assertFalse(is_valid_mcp_name(bad), bad)


if __name__ == '__main__':
    unittest.main()
