"""Synthetic external CLI with a provisional result and a controllable exit."""
import json
import os
from pathlib import Path
import signal
import sys
import time


native, release, outcome = sys.argv[1:]
message = json.loads(sys.stdin.readline())
assert message['type'] == 'user' and message['message']['role'] == 'user'


def emit(event):
    print(json.dumps(event), flush=True)


def result(error=False, input_tokens=2, output_tokens=3):
    emit({'type': 'result', 'session_id': native, 'is_error': error,
          'subtype': 'error_during_execution' if error else 'success',
          'usage': {'input_tokens': input_tokens, 'output_tokens': output_tokens}})


def interrupted(_signum, _frame):
    result(error=True)
    sys.exit(0)


signal.signal(signal.SIGINT, interrupted)
draft = {'draft': 'synthetic draft', 'action': {'target': {'kind': 'core'},
         'action': 'notify', 'arguments': {'text': 'synthetic draft'}}}
emit({'type': 'system', 'subtype': 'init', 'session_id': native})
emit({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': json.dumps(draft)}]}})
result()
while not Path(release).exists():
    time.sleep(.01)
if outcome == 'kill':
    os.kill(os.getpid(), signal.SIGKILL)
if outcome == 'exit1':
    sys.exit(1)
result(input_tokens=4, output_tokens=6)
