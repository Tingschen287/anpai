"""OpenCode skills, local MCP servers and managed rules."""

from . import RuleAdapter
from .kimi import McpJson, Skill


class LocalMcp(McpJson):
    def server_entry(self, source):
        command = source.pop('command')
        args = source.pop('args', [])
        return {**source, 'type': 'local', 'command': [command, *args]}


ADAPTERS = {
    'skill': Skill('.config/opencode/skills'),
    'mcp': LocalMcp('.config/opencode/opencode.json', 'mcp'),
    'rule': RuleAdapter('.config/opencode/AGENTS.md'),
}
