"""Launch a managed stdio MCP server with an environment private to that child."""
import os
from pathlib import Path
import subprocess
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.connectors._environment import mcp_environment, read_keychain
from core.distribute.references import parse


def launch(item, *, resolve=read_keychain, fixture=None, distribution_id=None):
    """Headless start action: exercise the stdio launch and reap the child."""
    refs = item.get('environment_refs')
    if not refs:
        return False
    argv = [item['command'], *item.get('args', [])] if fixture is None else fixture.argv
    try:
        env = mcp_environment(refs, resolve)
        with subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
            try:
                code = child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                code = child.wait()
            if fixture is not None:
                fixture.record(distribution_id, code)
            return code == 0
    except (OSError, ValueError):
        return False


def main(args):
    try:
        item = parse(args[0])
        argv = [item['command'], *item.get('args', [])]
        env = mcp_environment(item['environment_refs'], read_keychain)
        os.execvpe(argv[0], argv, env)
    except (IndexError, KeyError, OSError, ValueError):
        print('MCP connector startup failed', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
