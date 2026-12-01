"""Transactional persistence for standing-line event tasks."""
import uuid


class LineTasks:
    def __init__(self, store):
        self.store = store
        self.db = store._conn

    def page(self, *, after=0, limit=50, bot=None):
        with self.store._lock:
            rows = self.db.execute(
                'SELECT rowid AS cursor,id FROM lines WHERE rowid>? '
                'AND (? IS NULL OR lead_bot=?) ORDER BY rowid LIMIT ?',
                (after, bot, bot, limit + 1)).fetchall()
            items = [self.store.m5.get_line(row['id']) for row in rows[:limit]]
        return {'items': items, 'next_after': rows[limit - 1]['cursor'] if len(rows) > limit else None}

    def create_for_event(self, line, event):
        """Create the task and its unique event link in the surrounding transaction."""
        with self.store._write():
            self.db.execute('''CREATE TABLE IF NOT EXISTS line_event_tasks (
                line_id TEXT NOT NULL REFERENCES lines(id),
                event_id TEXT NOT NULL REFERENCES events(id),
                task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
                PRIMARY KEY (line_id,event_id))''')
            existing = self.db.execute('SELECT task_id FROM line_event_tasks WHERE line_id=? AND event_id=?',
                                       (line['id'], event['id'])).fetchone()
            if existing:
                return self.store.get_task(existing['task_id'])
            task = self.store.create_task(uuid.uuid4().hex, {
                'title': '日常事件：' + line['name'], 'owner_bot': line['lead_bot'],
                'change': False, 'line_id': line['id'], 'graph_ref': None,
            }, 'event:' + event['id'])
            self.db.execute('INSERT INTO line_event_tasks VALUES(?,?,?)',
                            (line['id'], event['id'], task['id']))
            return task
