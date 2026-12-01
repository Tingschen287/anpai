"""Run workspace actions over the existing plugin protocol."""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

# The runtime starts the shipped entry with -I against the staged plugin cwd.
# Domain modules and their resources come from the same release as this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

MAX_LINE = 1024 * 1024


def run_action(action, arguments):
    """P05 supplies initialize(**arguments); P06 supplies the read-only check(path)."""
    try:
        if action == 'initialize':
            from initialize import initialize
            return initialize(**arguments)
        from health import check
        return check(**arguments)
    except ModuleNotFoundError as exc:
        if exc.name != ('initialize' if action == 'initialize' else 'health'):
            raise
        return {'error': {'code': 'not_implemented'}}
    except PermissionError:
        return {'error': {'code': 'permission_denied'}}
    except (FileExistsError, IsADirectoryError, NotADirectoryError):
        return {'error': {'code': 'path_conflict'}}
    except FileNotFoundError:
        return {'error': {'code': 'path_not_found'}}


def invoke(params):
    invocation = params['invocation_id']
    action = params['action']
    if not re.fullmatch('[a-f0-9]{32}', invocation) or action not in ('initialize', 'mount', 'check'):
        raise ValueError('invalid invocation')
    # The working directory is the service's private plugin directory.
    # Opening the receipt before the action also fences a second use of its ID.
    dir_fd = os.open('action-receipts', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    name = invocation + '.json'
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        with os.fdopen(fd, 'wb') as stream:
            result = run_action(action, params['arguments'])
            data = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
            if len(data) > MAX_LINE:
                raise ValueError('receipt too large')
            stream.write(data)
    finally:
        os.close(dir_fd)
    return {'output_ref': {'path': 'action-receipts/' + name, 'sha256': hashlib.sha256(data).hexdigest()}}


def main():
    initialized = False
    while line := sys.stdin.buffer.readline(MAX_LINE + 2):
        if len(line) > MAX_LINE + 1 or not line.endswith(b'\n'):
            return
        packet = json.loads(line)
        method, params = packet['method'], packet['params']
        response = {'jsonrpc': '2.0', 'id': packet['id']}
        if not initialized and method == 'initialize' and params == {'protocol_version': 1, 'plugin_id': 'workspace'}:
            response['result'] = {'protocol_version': 1, 'capabilities': ['actions']}
            initialized = True
        elif initialized and method == 'shutdown':
            response['result'] = {'accepted': True}
        elif initialized and method == 'action.invoke':
            try:
                response['result'] = invoke(params)
            except (KeyError, TypeError, ValueError, OSError):
                response['error'] = {'code': -32603, 'message': 'workspace invocation failed'}
        else:
            response['error'] = {'code': -32601, 'message': 'unknown method'}
        print(json.dumps(response), flush=True)
        if method == 'shutdown' and 'result' in response:
            return


if __name__ == '__main__':
    main()
