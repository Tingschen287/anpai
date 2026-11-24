"""Dispatch the M4 checks over the existing private test socket."""

from .m4_schedule_due import ScheduleDue


POINTS = {'12': (ScheduleDue, ('clock', 'settle', 'observe'))}


class M4:
    def __init__(self, testmode):
        self.testmode = testmode
        self.handlers = {}

    def handle(self, request):
        command = request.get('cmd')
        if command == 'setup':
            point = request.get('point')
            if not isinstance(point, str) or point not in POINTS:
                raise ValueError('unsupported M4 test point')
            factory, commands = POINTS[point]
            fixture = factory(self.testmode)
            result = fixture.setup(request)
            self.handlers = {name: getattr(fixture, name) for name in commands}
            return {'fixture': result}
        if not isinstance(command, str) or command not in self.handlers:
            raise ValueError('unsupported M4 test command')
        return self.handlers[command](request)
