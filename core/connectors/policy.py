"""Fixed executable lookup and account home for external CLI policy."""
import os
from pathlib import Path
import pwd


def account_home():
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def claude_executable():
    home = account_home()
    candidates = (home / '.local/bin/claude', Path('/usr/local/bin/claude'),
                  Path('/opt/homebrew/bin/claude'), Path('/usr/bin/claude'), Path('/bin/claude'))
    return str(next((path for path in candidates if path.is_file() and os.access(path, os.X_OK)), candidates[0]))
