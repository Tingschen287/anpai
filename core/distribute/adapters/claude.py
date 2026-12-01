"""Claude Code: `.claude/skills`, servers merged into `.claude.json`, hooks into `.claude/settings.json`."""
from core.distribute.adapters import RuleAdapter
from core.distribute.adapters._formats import Hooks, McpJson, Skill

ADAPTERS = {
    'skill': Skill('.claude/skills'),
    'mcp': McpJson('.claude.json'),
    'rule': RuleAdapter('.claude/CLAUDE.md'),
    'guard': Hooks('.claude/settings.json'),
}
