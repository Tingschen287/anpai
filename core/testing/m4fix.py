"""Dispatch the M4 checks over the existing private test socket."""

from . import m4_schedule_due


POINTS = {'12': {'setup': m4_schedule_due.setup}}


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
            handlers = POINTS[point]
            fixture = handlers['setup'](self.testmode, request)
            self.handlers = handlers
            return {'fixture': fixture}
        if not isinstance(command, str) or command not in self.handlers:
            raise ValueError('unsupported M4 test command')
        return self.handlers[command](self.testmode, request)
