"""Drive the production schedule scanner from the private test socket."""

import asyncio
from concurrent.futures import Future
from pathlib import Path

from core.identity.bridge import runtime_directory
from core.store.schedule_rules import parse_utc

from .fake_claude import write_private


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
        self.submit(request['utc'])
        return {'process_timezone': self.process_timezone}

    def submit(self, utc):
        if self.pending is not None and not self.pending.done():
            raise ValueError('settle the pending schedule scan first')
        through = parse_utc(utc)
        self.runtime.schedule_override = through
        self.runtime._ensure_loop()
        self.pending = asyncio.run_coroutine_threadsafe(
            self.scan(through), self.runtime.loop)

    async def scan(self, through):
        return await self.runtime.scan_schedules(through, manual=True)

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


class PersistentScheduleClock(ScheduleDue):
    def __init__(self, testmode, point):
        super().__init__(testmode)
        self.point = point
        self.root = self.backend.data_dir / 'run' / 'test'
        self.clock_file = self.root / f'm4-schedule-{point}-clock'
        self.started = Future()

    def restore(self):
        try:
            utc = self.clock_file.read_text(encoding='utf-8')
        except FileNotFoundError:
            return False
        # Restore before backend.start() so the production poll never sees wall time.
        self.runtime.schedule_override = parse_utc(utc)
        self.process_timezone = 'UTC'
        self.watch_start()
        return True

    def enable(self, utc):
        runtime_directory(self.root)
        self.runtime.schedule_override = parse_utc(utc)
        self.watch_start()
        result = super().setup({'op': 'm4', 'cmd': 'setup', 'point': '12', 'process_timezone': 'UTC'})
        write_private(self.clock_file, utc)
        return result

    def watch_start(self):
        host = self.runtime.host
        start = host.start

        async def observe_start(plugin_id):
            try:
                return await start(plugin_id)
            finally:
                if (plugin_id == 'schedule' and self.runtime.schedule_builtin.state != 'initializing'
                        and not self.started.done()):
                    self.started.set_result(None)

        host.start = observe_start

    def create(self, plan):
        self.backend.handle('post_schedule_plans', {}, {}, plan,
                            {'Idempotency-Key': f"m4-{self.point}-plan-{plan['id']}"})

    async def scan(self, through):
        if self.runtime.schedule_builtin.state == 'initializing':
            await asyncio.wait_for(asyncio.wrap_future(self.started), timeout=30)
        return await super().scan(through)

    def clock(self, request):
        if request.keys() != {'op', 'cmd', 'utc', 'wake'} or type(request['wake']) is not bool:
            raise ValueError('expected a UTC schedule clock tick')
        self.submit(request['utc'])
        write_private(self.clock_file, request['utc'])
        return {'process_timezone': self.process_timezone}
