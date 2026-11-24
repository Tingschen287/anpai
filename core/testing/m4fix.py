"""Dispatch the M4 checks over the existing private test socket."""

from .m4_graph_ready import GraphReady
from .m4_schedule_due import ScheduleDue
from .m4_schedule_recovery import ScheduleRecovery


CLOCK_COMMANDS = ('clock', 'settle', 'observe')
GRAPH_COMMANDS = ('step', 'settle', 'observe')
POINTS = {
    '02': (GraphReady, GRAPH_COMMANDS),
    '12': (ScheduleDue, CLOCK_COMMANDS),
    '13': (ScheduleRecovery, CLOCK_COMMANDS),
}


class M4:
    def __init__(self, testmode):
        self.testmode = testmode
        self.handlers = {}

    def bind(self, fixture, commands):
        self.handlers = {name: getattr(fixture, name) for name in commands}

    def restore(self):
        for factory, commands in ((GraphReady, GRAPH_COMMANDS), (ScheduleRecovery, CLOCK_COMMANDS)):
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
