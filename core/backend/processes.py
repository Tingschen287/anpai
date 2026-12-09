"""Operating-system process identity used by restart recovery."""
import os
import subprocess


def observe(pid):
    """Return pid, process group and birth time, or None for a gone/zombie process."""
    if type(pid) is not int or pid < 1:
        raise ValueError('invalid pid')
    result = subprocess.run(
        ['ps', '-p', str(pid), '-o', 'pgid=', '-o', 'lstart=', '-o', 'stat='],
        capture_output=True, text=True, check=False, timeout=2, env={**os.environ, 'LC_ALL': 'C'},
    )
    if result.returncode:
        return None
    fields = result.stdout.strip().split()
    if len(fields) != 7:
        raise ValueError('unrecognised ps output')
    if fields[6].startswith('Z'):
        return None
    return {'pid': pid, 'pgid': int(fields[0]), 'started_at': ' '.join(fields[1:6])}


def running(identity):
    """True only for the same live process; a reused pid has a different birth or group."""
    if (not isinstance(identity, dict) or type(identity.get('pid')) is not int
            or type(identity.get('pgid')) is not int or not identity.get('started_at')):
        return None
    try:
        current = observe(identity['pid'])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if current is None:
        return False
    return all(current.get(key) == identity.get(key) for key in ('pid', 'pgid', 'started_at'))
