"""Launch the unmodified offline plugin with an audit hook active before its imports."""
import json
import os
from pathlib import Path
import runpy
import sys

log_path, script, *arguments = sys.argv[1:]
log = open(log_path, 'a', encoding='utf-8')


def record(kind):
    log.write(json.dumps({'kind': kind, 'pid': os.getpid()}) + '\n')
    log.flush()


def audit(event, args):
    if event == 'sqlite3.connect':
        record(event)
    if event == 'open' and isinstance(args[0], (str, bytes)):
        path, mode, flags = args
        if 'ledger.sqlite3' in os.fsdecode(path) and (
                (mode and any(c in mode for c in 'wax+')) or (flags and flags & (os.O_WRONLY | os.O_RDWR))):
            record('ledger_write')


sys.addaudithook(audit)
record('active')
sys.argv = [script, *arguments]
sys.path.insert(0, str(Path(script).resolve().parent))
runpy.run_path(script, run_name='__main__')
