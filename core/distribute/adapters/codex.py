"""Codex: `.agents/skills`, servers as a managed table of `.codex/config.toml`, hooks in `.codex/hooks.json`."""
from core.distribute.adapters import RuleAdapter
from core.distribute.adapters._formats import Hooks, McpTable, Skill

ADAPTERS = {
    'skill': Skill('.agents/skills'),
    'mcp': McpTable('.codex/config.toml'),
    'rule': RuleAdapter('.codex/AGENTS.md'),
    'guard': Hooks('.codex/hooks.json'),
}
