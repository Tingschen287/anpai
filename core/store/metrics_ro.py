"""Read the collector's five-second samples without loading collector code."""
from contextlib import closing
from pathlib import Path
import sqlite3
import time


def read_host_metrics(path, avg_window_s=30, *, now=None, timeout=0.2):
    empty = dict(metrics_available=False, mac=None, laptop=None)
    if not path:
        return empty
    try:
        now = time.time() if now is None else now
        uri = Path(path).absolute().as_uri() + '?mode=ro'
        result = empty.copy()
        with closing(sqlite3.connect(uri, uri=True, timeout=min(timeout, 0.2))) as db:
            db.execute('PRAGMA query_only = ON')
            deadline = time.monotonic() + min(timeout, 0.2)
            db.set_progress_handler(lambda: time.monotonic() >= deadline, 500)
            db.execute('BEGIN')
            fields = {row[1] for row in db.execute('PRAGMA table_info(host_metrics)')}
            used = 'slots_used' if 'slots_used' in fields else 'active_runs'
            maximum = 'slots_max' if 'slots_max' in fields else '3'
            raw = 'AND res_s=5' if 'res_s' in fields else ''
            for host in ('mac', 'laptop'):
                samples = db.execute(f"""SELECT ts,cpu_pct,mem_pct,net_ok,{used},{maximum}
                    FROM host_metrics WHERE host=? {raw} AND ts BETWEEN ? AND ? ORDER BY ts DESC""",
                    (host, now - avg_window_s, now)).fetchall()
                if not samples:
                    continue
                ts, _, _, net, busy, limit = samples[0]
                valid = [r for r in samples if r[3] == 1 and r[1] is not None and r[2] is not None]
                if not valid:
                    continue
                busy = 0 if busy is None else busy
                if (net not in (0, 1) or type(busy) is not int or type(limit) is not int
                        or min(busy, limit) < 0 or any(not (0 <= r[1] <= 100 and 0 <= r[2] <= 100)
                                                      for r in valid)):
                    return empty
                result[host] = dict(cpu_pct=sum(r[1] for r in valid) / len(valid),
                                    mem_pct=sum(r[2] for r in valid) / len(valid),
                                    samples=len(valid), age_s=now - ts, net_ok=bool(net),
                                    slots_used=busy, slots_max=limit)
                result['metrics_available'] = True
        return result
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        return empty
