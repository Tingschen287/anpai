"""Launch the loopback service with the ledger-backed business backend."""
import argparse
import json
import signal
import sys
from pathlib import Path

from core.backend import Backend, ledger

from .service import LocalService

parser = argparse.ArgumentParser()
parser.add_argument('--data-dir', type=Path, default=Path.home() / '.anpai')
parser.add_argument('--port', type=int, default=18761)
args = parser.parse_args()
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
# The data-directory lock is taken first, so a second instance never touches the ledger.
service = LocalService(args.data_dir, port=args.port).start()
store = None
try:
    store = ledger(service.data_dir)
    backend = Backend(store, service.data_dir)
    service.backend, service.events = backend, backend.events
    backend.start()  # restart recovery runs before the address is announced
    print(json.dumps({'host': service.address[0], 'port': service.address[1]}), flush=True)
    service._thread.join()
except KeyboardInterrupt:
    pass
finally:
    service.close()
    if store is not None:
        store.close()
