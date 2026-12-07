"""Deterministic Markdown projections of the ledger; exported files are never inputs."""
import json
import os
from pathlib import Path
import tempfile

from core.backend.events import rows

HEADER = '<!-- 由安排生成，勿手改 -->\n'
VIEWS = {'board': 'task', 'stop': 'stop', 'handoff': 'handoff', 'inbox': 'decision'}
_FACTS = """
SELECT kind,id,state,ref,project FROM (
  SELECT 'task' AS kind,t.id AS id,t.state AS state,
         COALESCE(json_extract(t.evidence,'$[0].path'),'/v1/tasks/'||t.id) AS ref,
         json_extract(t.graph_ref,'$.project') AS project,t.owner_bot AS bot,t.rowid AS seq FROM tasks t
  UNION ALL
  SELECT 'stop',s.id,CASE s.state WHEN 'interrupted' THEN 'paused' ELSE s.state END,
         COALESCE(json_extract(e.evidence_ref,'$.path'),json_extract(t.evidence,'$[0].path'),'/v1/tasks/'||t.id),
         json_extract(t.graph_ref,'$.project'),t.owner_bot,s.rowid
    FROM session_turns s JOIN runs r ON r.id=s.id JOIN tasks t ON t.id=r.task_id
    LEFT JOIN turn_stop_evidence e ON e.turn_id=s.id
   WHERE s.state IN ('cancel_pending','interrupted','unknown')
  UNION ALL
  SELECT 'handoff',m.mid,COALESCE(r.status,'done'),json_extract(m.body_ref,'$.path'),
         json_extract(t.graph_ref,'$.project'),t.owner_bot,m.rowid
    FROM messages m JOIN tasks t ON t.id=m.thread
    LEFT JOIN idempotency i ON i.principal='@anpai-turns' AND i.method='INTERNAL'
         AND i.path='/messages/turn' AND i.key=m.mid
    LEFT JOIN runs r ON r.id=json_extract(i.response,'$.turn_id')
   WHERE m.kind='handoff'
  UNION ALL
  -- A Decision proposed for an action carries its project in the action; a workspace-level one in m5_decision_projects.
  SELECT 'decision',d.id,d.state,
         COALESCE(json_extract(d.action,'$.arguments.ref.path'),json_extract(d.action,'$.arguments.ref'),
                  '/v1/decisions#'||d.id),
         COALESCE(json_extract(d.action,'$.arguments.project'),p.project),
         json_extract(d.action,'$.arguments.bot'),d.rowid
    FROM decisions d LEFT JOIN m5_decision_projects p ON p.decision_id=d.id
    WHERE d.state='open'
) AS facts
 WHERE kind=? AND (? IS NULL OR project=?) AND (? IS NULL OR bot=?) ORDER BY seq
"""


def read_view(store, view, *, project=None, bot=None):
    if view not in VIEWS:
        raise ValueError('unknown ledger view')
    return rows(store, _FACTS, VIEWS[view], project, project, bot, bot)


def _cell(value):
    return str(value).replace('\\', '\\\\').replace('|', '\\|').replace('\r', ' ').replace('\n', ' ')


def _table(records):
    lines = ['| ID | state | 引用 |', '|---|---|---|']
    lines += [f"| {_cell(row['id'])} | {_cell(row['state'])} | "
              f"[{_cell(row['id'])}]({_cell(row['ref'])}) |" for row in records]
    return '\n'.join(lines) + '\n'


def render_view(view, records):
    if view not in VIEWS:
        raise ValueError('unknown ledger view')
    return HEADER + _table(records)


_HANDOFF_INDEX = """
SELECT sm.session_id AS session, COALESCE(NULLIF(owner.name,''),t.owner_bot,'未记录归属') AS recipient,
       json_extract(m.body_ref,'$.path') AS ref,
       COALESCE((SELECT s.state FROM session_turns s
                   JOIN runs r ON r.id=s.id JOIN tasks stopped_task ON stopped_task.id=r.task_id
                  WHERE s.session_id=sm.session_id
                    AND json_extract(stopped_task.graph_ref,'$.project') = json_extract(t.graph_ref,'$.project')
                    AND s.state IN ('cancel_pending','interrupted','unknown')
                  ORDER BY s.rowid DESC LIMIT 1), '暂无停点') AS stop
  FROM messages m JOIN session_messages sm ON sm.mid=m.mid
  LEFT JOIN idempotency msg_turn ON msg_turn.principal='@anpai-turns' AND msg_turn.method='INTERNAL'
       AND msg_turn.path='/messages/turn' AND msg_turn.key=m.mid
  LEFT JOIN runs handoff_run ON handoff_run.id=json_extract(msg_turn.response,'$.turn_id')
  LEFT JOIN tasks t ON t.id=COALESCE(handoff_run.task_id,m.thread)
  LEFT JOIN bots owner ON owner.id=t.owner_bot
 WHERE m.kind='handoff' AND (? IS NULL OR json_extract(t.graph_ref,'$.project')=?)
   AND (? IS NULL OR t.owner_bot=?)
 ORDER BY sm.seq
"""


_LINE_BREAKS = dict.fromkeys(map(ord, '\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029'), ' ')


def _legacy_cell(value):
    # The old reader splits all of these line boundaries and only unescapes pipes.
    return str(value).translate(_LINE_BREAKS).replace('|', r'\|')


def render_legacy(store, *, project=None, bot=None):
    records = rows(store, _HANDOFF_INDEX, project, project, bot, bot)
    lines = ['| 会话 | 归哪个主会话 | 交接 | 停点 |', '|---|---|---|---|']
    for row in records:
        ref = row['ref']
        lines.append('| ' + ' | '.join(_legacy_cell(value) for value in
            (row['session'], row['recipient'], ref, row['stop'])) + ' |')
    return HEADER + '\n'.join(lines) + '\n'


def rebuild(store, destination, *, project=None, bot=None):
    root = Path(destination)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    rendered = {view: render_view(view, read_view(store, view, project=project, bot=bot)).encode()
                for view in VIEWS}
    for view, content in rendered.items():
        fd, temporary = tempfile.mkstemp(dir=root)
        try:
            with os.fdopen(fd, 'wb') as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, root / (view + '.md'))
        finally:
            Path(temporary).unlink(missing_ok=True)
    return {view: root / (view + '.md') for view in VIEWS}
