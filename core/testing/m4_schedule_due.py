"""Drive the production schedule scanner from the private test socket."""

import asyncio
from pathlib import Path

from core.store.schedule_rules import parse_utc


class ScheduleDue:
    def __init__(self, testmode):
        self.backend = testmode.backend
        self.runtime = self.backend.m3
        self.pending = None

    def setup(self, request):
        if request.keys() != {'op', 'cmd', 'point', 'process_timezone'} or request['process_timezone'] != 'UTC':
            raise ValueError('M4 point 12 requires the UTC fixture')
        if not self.runtime.is_schedule_builtin():
            raise ValueError('schedule plugin is unavailable')
        self.process_timezone = self.runtime.schedule_builtin.manifest['run'][1].removeprefix('TZ=')
        if self.process_timezone != request['process_timezone']:
            raise ValueError('schedule process is not configured for the UTC fixture')
        self.runtime.schedule_override = self.runtime.schedule_now()
        self.installations = self.system_schedule_files()
        _, plugin = self.backend.handle('get_v1_plugins_id', {'id': 'schedule'}, {}, None, {})
        if not plugin['enabled'] or 'events.emit' not in plugin['grants']:
            self.backend.handle('patch_v1_plugins_id', {'id': 'schedule'}, {},
                {'enabled': True, 'grants': ['events.emit']},
                {'If-Match': '"%d"' % plugin['revision'], 'Idempotency-Key': 'm4-12-enable-schedule'})
        return {'plugin_id': 'schedule'}

    def clock(self, request):
        if request.keys() != {'op', 'cmd', 'utc', 'wake'} or request['wake'] is not False:
            raise ValueError('expected a UTC clock advance for M4 point 12')
        if self.pending is not None and not self.pending.done():
            raise ValueError('settle the pending schedule scan first')
        through = parse_utc(request['utc'])
        self.runtime.schedule_override = through
        self.runtime._ensure_loop()
        self.pending = asyncio.run_coroutine_threadsafe(
            self.runtime.scan_schedules(through, manual=True), self.runtime.loop)
        return {'process_timezone': self.process_timezone}

    def settle(self, request):
        if request.keys() != {'op', 'cmd'}:
            raise ValueError('unexpected settle parameters')
        idle = self.pending is None or self.pending.result(timeout=35)
        return {'idle': idle}

    def system_schedule_files(self):
        # The headless driver uses an isolated HOME adjacent to data_dir.
        home = self.backend.data_dir.parent / 'home'
        files = {}
        for relative in ('Library/LaunchAgents', '.config/systemd/user', '.config/cron', '.crontab'):
            root = home / Path(relative)
            for path in (root, *root.rglob('*')):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                files[path] = (info.st_mode, info.st_mtime_ns, info.st_size)
        return files

    def observe(self, request):
        if request.keys() != {'op', 'cmd', 'name'} or request['name'] != 'end':
            raise ValueError('unsupported schedule observation')
        current = self.system_schedule_files()
        changes = sum(current.get(path) != self.installations.get(path)
                      for path in current.keys() | self.installations.keys())
        return {'observation': {'system_schedule_changes': changes}}
