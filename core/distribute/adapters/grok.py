"""Grok Build: `.grok/skills`, servers as a managed table of `.grok/config.toml`, one hook file per guard."""
from core.distribute import Corrupt
from core.distribute.adapters import RuleAdapter
from core.distribute.adapters._formats import HookFile, McpTable, Skill, source


class Guard(HookFile):
    """Require a stable source ID so different guards cannot share a fallback name."""

    def relative_path(self, content):
        if 'id' not in source(content):
            raise Corrupt('Grok guard needs a stable id')
        return super().relative_path(content)

    def render(self, existing, content):
        self.relative_path(content)
        return super().render(existing, content)

ADAPTERS = {
    'skill': Skill('.grok/skills'),
    'mcp': McpTable('.grok/config.toml'),
    'rule': RuleAdapter('.grok/AGENTS.md'),
    'guard': Guard('.grok/hooks'),
}
