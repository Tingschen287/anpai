"""Synthetic Claude process used only to observe an event launch, without a model."""
import json
from pathlib import Path
import sys

native, capture = sys.argv[1:]
message = json.loads(sys.stdin.readline())
Path(capture).write_text(json.dumps(message), encoding='utf-8')
result = {'draft': 'synthetic draft', 'action': {'target': {'kind': 'core'},
          'action': 'notify', 'arguments': {'text': 'synthetic draft'}}}
for event in (
    {'type': 'system', 'subtype': 'init', 'session_id': native},
    {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': json.dumps(result)}]}},
    {'type': 'result', 'session_id': native, 'is_error': False, 'subtype': 'success',
     'usage': {'input_tokens': 2, 'output_tokens': 3}},
):
    print(json.dumps(event), flush=True)
