"""Test point 12 setup reports the installed schedule declaration."""


def setup(testmode, request):
    if request.keys() != {'op', 'cmd', 'point', 'process_timezone'} or request['process_timezone'] != 'UTC':
        raise ValueError('M4 point 12 requires the UTC fixture')
    connection = testmode.backend.m3.host.connections.get('schedule')
    if connection is None or connection.load_error:
        raise ValueError('schedule plugin is unavailable')
    return {'plugin_id': connection.manifest['id']}
