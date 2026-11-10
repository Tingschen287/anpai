"""Private F1 operations against the real host; no production import path."""
import subprocess
import os
import resource
import sys


def control(fixture, request):
    host = fixture.runtime().host
    pid, action = request.get('id'), request['action']
    if action == 'observe':
        c = host.connections[pid]
        process = c.process
        stats = subprocess.run(['ps', '-o', 'rss=', '-p', str(process.pid)],
                               capture_output=True, text=True) if process else None
        service = subprocess.run(['ps', '-o', 'rss=', '-p', str(os.getpid())], capture_output=True, text=True)
        return dict(queue=c.queue.qsize() if c.queue else 0, pending=len(c.pending),
                    ids=len(c.used), logs=host.logs(pid), reaped=c.reaped,
                    service_rss_kib=int(service.stdout.strip() or 0),
                    service_peak_kib=int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 if sys.platform == 'darwin' else 1)),
                    child_peak_kib=int(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / (1024 if sys.platform == 'darwin' else 1)),
                    rss_kib=int(stats.stdout.strip() or 0) if stats else 0,
                    timeout=host.timeout)
    try:
        if action == 'activate':
            fixture.submit(lambda: host.activate(request['activation']))
        else:
            fixture.submit(lambda: host.request(pid, request['method'], request['params']))
        return {'completed': True}
    except Exception as exc:
        return {'completed': False, 'error_type': type(exc).__name__, 'status': host.status(pid)}
