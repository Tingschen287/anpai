"""First-start seeding: a fresh ledger gets one default supervisor (issue I2).

The App's bot list starts empty and M2 builds the editor; `anpai` has only ask/wait/status. So
without this, a new install can talk to nobody until someone hand-writes POST /v1/bots.

Wiring lives in core/api/__main__.py: after restart recovery, before the address is announced,
and never in test mode. The rule is one ledger-wide fact — no bot at all — so a restart, a bot
made by hand, or an acceptance fixture with its own bots is never touched. Writes go through
core/store only; the bot starts at version 1, like POST /v1/bots does.
"""
import uuid

from .events import atomic, rows

# claude-code with the connector's own defaults: Sonnet, low effort. studio '.' is the
# workspace itself, which every start has; brief is a placeholder until M2 edits bots.
DEFAULT = {
    'name': '主管',
    'avatar': '主',
    'type': 'supervisor',
    'mode': 'resident',
    'executors': [{'cli': 'claude-code', 'model': 'sonnet', 'effort': 'low'}],
    'studio': '.',
    'brief': 'brief.md',
    'listen': {'version': 1, 'rules': []},
    'trust': 'owner',
}


def ensure(store):
    """Create the default supervisor only while the ledger holds no bot.

    Returns the new bot's {id, version, ...} view, or None when seeding was skipped. The check
    and the insert share one transaction, so a restart never adds a second supervisor and an
    existing bot (hand-made or from an earlier start) is left exactly as it is.
    """
    with atomic(store):
        if rows(store, 'SELECT 1 FROM bots LIMIT 1'):
            return None
        bot_id = uuid.uuid4().hex
        store.create_bot(bot_id, DEFAULT['name'], DEFAULT)
        bot = store.get_bot(bot_id)
    return {**bot['definition'], 'id': bot['id'], 'version': bot['version']}
