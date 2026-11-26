"""Scripted stand-in for `claude -p --input-format stream-json --output-format stream-json`.

core.testing registers it as the `fake` connector behind the product's own Claude adapter, so
streaming, interrupt receipts, late events and exit codes cross the real parsing and process
handling. It calls no model and reads no credentials. As the connector's child it holds the
session's ANPAI_SESSION: it exports that value for the test driver and passes it on to every
`run` step (bin/anpai). Usage: fake_claude.py --state <dir> <Claude print-mode flags>."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import subprocess
import sys
import time


def write_private(path, text):
    """Atomic 0600 file: a reader sees the old or the new content, never part of it."""
    path = Path(path)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as out:
        out.write(text)
    os.replace(tmp, path)


class Fake:
    def __init__(self, state, native, turn_id=None):
        self.state, self.native, self.inbox = state, native, state / f'inject-{native}.json'
        self.on_interrupt, self.interrupted, self.stopping = [{'result': 'error'}], False, False
        self.parent, self.taken, self.waited = os.getppid(), 0, 0
        self.ms_child_attempted = False
        try:
            context = json.loads((state / f'ms-context-{native}.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            context = {}
        if not isinstance(context, dict):
            context = {}
        self.turn_id = turn_id if turn_id is not None else context.get('turn_id')
        self.observation_id = context.get('observation_id') if context.get('turn_id') == self.turn_id else None

    def audit(self, event, **fields):
        record = {'event': event, 'native_id': self.native, 'pid': os.getpid(), 'time': time.time(), **fields}
        for name in ('turn_id', 'observation_id'):
            if getattr(self, name):
                record[name] = getattr(self, name)
        fd = os.open(self.state / 'audit.jsonl', os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(record, ensure_ascii=False) + '\n').encode())
        finally:
            os.close(fd)

    def emit(self, value):
        data = memoryview((json.dumps(value, ensure_ascii=False) + '\n').encode())
        try:
            while data:
                data = data[os.write(1, data):]
        except BrokenPipeError:  # the service is gone
            self.finish(141)

    def finish(self, code):
        if self.observation_id and not self.ms_child_attempted:
            try:
                self.audit('ms_no_child_process_attempt')
            except OSError:
                pass  # missing test evidence must not change fake process behavior
        self.audit('exit', code=code)
        os._exit(code)

    def check(self):
        """Safe point. After SIGINT the interrupt steps run, then exit 0 like Claude; otherwise an
        injected payload runs here."""
        if os.getppid() != self.parent:  # the service died: nobody reads us any more
            self.finish(1)
        if self.interrupted and not self.stopping:
            self.stopping = True
            self.audit('signal', signal='SIGINT')
            for step in self.on_interrupt:
                self.step(step)
            self.finish(0)
        if self.stopping or not self.inbox.exists():
            return
        payload = json.loads(self.inbox.read_text(encoding='utf-8'))
        self.inbox.unlink()
        self.taken += 1
        self.on_interrupt = payload.get('on_interrupt', self.on_interrupt)
        audit = {'steps': len(payload.get('steps', []))}
        if 'inject_id' in payload:
            audit['inject_id'] = payload['inject_id']
        self.audit('inject', **audit)
        for step in payload.get('steps', []):
            self.step(step)

    def pause(self, seconds):
        end = time.monotonic() + seconds
        while True:
            self.check()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, .02))

    def step(self, step):
        if 'text' in step:
            value = step['text']
            size = step.get('split') or len(value) or 1
            for i in range(0, len(value), size):
                self.emit({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'index': 0,
                                                             'delta': {'type': 'text_delta', 'text': value[i:i + size]}}})
        elif 'stream' in step:  # numbered lines until count, or until interrupted
            n = 0
            while not step.get('count') or n < step['count']:
                n += 1
                self.step({'text': step['stream'].replace('{n}', str(n))})
                self.pause(step.get('interval', .02))
        elif 'tool_result' in step:
            self.tool_result('toolu_fake', step['tool_result'], bool(step.get('is_error')))
        elif 'run' in step:
            self.run(step)
        elif 'sleep' in step:
            self.pause(step['sleep'])
        elif 'wait' in step:  # each wait takes one injection, also one that came before it (or SIGINT)
            while self.taken <= self.waited:
                self.check()
                time.sleep(.02)
            self.waited += 1
        elif 'result' in step:
            error = step['result'] == 'error'
            self.emit({'type': 'result', 'subtype': 'error_during_execution' if error else 'success',
                       'is_error': error, 'session_id': self.native, 'result': step.get('message', ''),
                       'usage': step.get('usage', {'input_tokens': 1, 'output_tokens': 1}),
                       'permission_denials': []})
        elif 'exit' in step:
            self.finish(step['exit'])
        elif 'die' in step:
            os.kill(os.getpid(), signal.SIGKILL)

    def tool_result(self, tool, content, error):
        self.emit({'type': 'user', 'message': {'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': tool, 'content': content, 'is_error': error}]}})

    def run(self, step):
        """A real child with this process's environment, reported as Claude reports a Bash call."""
        argv, env = step['run'], dict(os.environ)
        if step.get('unreachable'):
            with socket.socket() as probe:  # a loopback port nobody listens on
                probe.bind(('127.0.0.1', 0))
                env['ANPAI_BASE_URL'] = 'http://127.0.0.1:%d' % probe.getsockname()[1]
        command, tool = shlex.join(argv), 'toolu_' + os.urandom(6).hex()
        self.emit({'type': 'assistant', 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': tool, 'name': 'Bash', 'input': {'command': command}}]}})
        try:
            done = subprocess.run(argv, input=step.get('stdin', ''), capture_output=True, text=True, env=env,
                                  timeout=60)
            output, code = done.stdout[-65536:], done.returncode
        except (OSError, subprocess.SubprocessError) as exc:
            output, code = type(exc).__name__, 127
        self.audit('run', command=command, returncode=code)
        self.tool_result(tool, output, code != 0)


def main(argv):
    state = Path(argv[argv.index('--state') + 1])
    flag = next((f for f in ('--session-id', '--resume') if f in argv), None)
    turn_id = argv[argv.index('--anpai-test-turn-id') + 1] if '--anpai-test-turn-id' in argv else None
    fake = Fake(state, argv[argv.index(flag) + 1] if flag else 'fake-native', turn_id)
    def observe_child(event, _args):
        if event in ('subprocess.Popen', 'os.system', 'os.fork', 'os.forkpty', 'os.posix_spawn', 'os.spawn', 'os.exec'):
            fake.ms_child_attempted = True
            try:
                fake.audit('ms_child_process_attempt')
            except OSError:
                pass  # do not suppress a real child on an observation failure
    if fake.observation_id:
        sys.addaudithook(observe_child)
    signal.signal(signal.SIGINT, lambda *_: setattr(fake, 'interrupted', True))
    text = json.loads(sys.stdin.buffer.readline())['message']['content']
    config = json.loads((state / 'fake.json').read_text(encoding='utf-8'))
    try:  # an armed connector fault replaces every script
        script = json.loads((state / 'faults.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        script = next((s for s in config['scripts'] if re.search(s['match'], text)), config['default'])
    fake.on_interrupt = script['on_interrupt']
    audit = {'pgid': os.getpgid(0), 'script': script['name'], 'identity': bool(os.environ.get('ANPAI_SESSION')),
             'prompt_sha256': hashlib.sha256(text.encode()).hexdigest(), 'flags': [a for a in argv if a.startswith('--')]}
    if fake.turn_id:
        audit['turn_id'] = fake.turn_id
    fake.audit('start', **audit)
    write_private(state / f'identity-{fake.native}.json',
                  json.dumps({'anpai_session': os.environ.get('ANPAI_SESSION'), 'native_id': fake.native}))
    fake.emit({'type': 'system', 'subtype': 'init', 'session_id': fake.native, 'model': 'fake'})
    for step in script['steps']:
        fake.check()
        fake.step(step)
    fake.check()
    fake.finish(0)


if __name__ == '__main__':
    main(sys.argv[1:])
