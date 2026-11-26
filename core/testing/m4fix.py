"""Dispatch the M4 checks over the existing private test socket."""

from .m4_graph_projection import GraphProjection
from .m4_graph_ready import GraphReady
from .m4_graph_dispatch import GraphDispatch
from .m4_graph_recovery import GraphRecovery
from .m4_graph_rerun import GraphRerun
from .m4_schedule_due import ScheduleDue, PersistentScheduleClock
from .m4_schedule_recovery import ScheduleRecovery
from .m4_schedule_retry import ScheduleRetry
from .m4_schedule_route import ScheduleRoute


CLOCK_COMMANDS = ('clock', 'settle', 'observe')
GRAPH_COMMANDS = ('step', 'settle', 'observe')


class SettingsClock(PersistentScheduleClock):
    """Point 19 keeps a controllable UTC clock across a service restart."""

    def __init__(self, testmode):
        super().__init__(testmode, '19')


POINTS = {
    '02': (GraphReady, GRAPH_COMMANDS),
    '03': (GraphDispatch, ('settle', 'observe')),
    '04': (__import__('core.testing.m4_graph_handoff', fromlist=['GraphHandoff']).GraphHandoff, GRAPH_COMMANDS),
    '05': (GraphRerun, GRAPH_COMMANDS),
    '06': (GraphRecovery, ('step', 'settle', 'observe', 'fault')),
    '07': (GraphProjection, GRAPH_COMMANDS),
    '12': (ScheduleDue, CLOCK_COMMANDS),
    '13': (ScheduleRecovery, CLOCK_COMMANDS),
    '14': (ScheduleRetry, (*CLOCK_COMMANDS, 'fault')),
    '15': (ScheduleRoute, (*CLOCK_COMMANDS, 'step')),
    '19': (SettingsClock, CLOCK_COMMANDS),
}


class M4:
    def __init__(self, testmode):
        self.testmode = testmode
        self.handlers = {}

    def bind(self, fixture, commands):
        self.handlers = {name: getattr(fixture, name) for name in commands}

    def restore(self):
        for point in ('06', '02', '13', '14', '19'):
            factory, commands = POINTS[point]
            fixture = factory(self.testmode)
            if fixture.restore():
                self.bind(fixture, commands)
                return

    def handle(self, request):
        command = request.get('cmd')
        if command == 'setup':
            point = request.get('point')
            if not isinstance(point, str) or point not in POINTS:
                raise ValueError('unsupported M4 test point')
            factory, commands = POINTS[point]
            fixture = factory(self.testmode)
            result = fixture.setup(request)
            self.bind(fixture, commands)
            return {'fixture': result}
        if not isinstance(command, str) or command not in self.handlers:
            raise ValueError('unsupported M4 test command')
        return self.handlers[command](request)
