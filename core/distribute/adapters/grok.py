"""Grok Build: `.grok/skills`, servers as a managed table of `.grok/config.toml`, one hook file per guard."""
from core.distribute.adapters import RuleAdapter
from core.distribute.adapters._formats import HookFile, McpTable, Skill

ADAPTERS = {
    'skill': Skill('.grok/skills'),
    'mcp': McpTable('.grok/config.toml'),
    'rule': RuleAdapter('.grok/AGENTS.md'),
    'guard': HookFile('.grok/hooks'),
}
