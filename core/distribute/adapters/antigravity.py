"""Antigravity CLI skills, MCP servers, managed rules and PreToolUse hooks."""

from core.distribute import Corrupt

from . import RuleAdapter
from .kimi import McpJson, Skill, guard_source, json_bytes, json_object


class Guard:
    def relative_path(self, content):
        return '.gemini/config/hooks.json'

    def render(self, existing, content):
        source = guard_source(content)
        document = {} if existing is None else json_object(existing)
        groups = document.setdefault('PreToolUse', [])
        if not isinstance(groups, list) or any(
            not isinstance(group, dict) or not isinstance(group.get('hooks'), list)
            for group in groups
        ):
            raise Corrupt('PreToolUse must contain hook groups')
        managed = {
            'matcher': source['matcher'],
            'hooks': [{'type': 'command', 'command': source['command']}],
        }
        if managed not in groups:
            groups.append(managed)
        return json_bytes(document)


ADAPTERS = {
    'skill': Skill('.gemini/antigravity-cli/skills'),
    'mcp': McpJson('.gemini/config/mcp_config.json'),
    'rule': RuleAdapter('.gemini/config/rules/m5-fixture.md'),
    'guard': Guard(),
}
