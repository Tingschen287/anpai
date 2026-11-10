"""Launch the skeleton; business routes remain disabled without an injected backend."""
import argparse
import json
from pathlib import Path

from .service import LocalService

parser = argparse.ArgumentParser()
parser.add_argument('--data-dir', type=Path, default=Path.home() / '.anpai')
parser.add_argument('--port', type=int, default=18761)
args = parser.parse_args()
service = LocalService(args.data_dir, port=args.port).start()
print(json.dumps({'host': service.address[0], 'port': service.address[1]}), flush=True)
try:
    service._thread.join()
except KeyboardInterrupt:
    pass
finally:
    service.close()
