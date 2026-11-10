"""python3.12 -m core.testing <data-dir>/run/test/control.sock '<request JSON>'; see README.md."""
import json
import sys

from .control import call

response = call(sys.argv[1], json.loads(sys.argv[2]))
print(json.dumps(response, ensure_ascii=False))
sys.exit(0 if response.get('ok') else 1)
