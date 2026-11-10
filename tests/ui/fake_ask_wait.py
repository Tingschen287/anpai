"""Called by E1's fake child, with its real session identity and isolated service env."""
import json
import subprocess
import sys

ask = subprocess.run(['anpai', 'ask', '--context', 'UI签名问题：先做 A 还是 B', '--option', 'A',
                      '--option', 'B', '--recommend', 'A'], capture_output=True, text=True, check=True)
decision = json.loads(ask.stdout)
wait = subprocess.run(['anpai', 'wait', decision['id'], '--timeout', '45'],
                      capture_output=True, text=True, check=True)
answer = json.loads(wait.stdout).get('answer')
if answer != 'B':
    sys.exit('等待答复失败')
print('UI主管收到：B')
