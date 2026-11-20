import os


_RUNTIME = frozenset({
    'HOME', 'PATH', 'USER', 'LOGNAME', 'SHELL', 'TMPDIR', 'LANG', 'TERM',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
    'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
    'SSL_CERT_FILE', 'SSL_CERT_DIR', 'NODE_EXTRA_CA_CERTS',
})
_LOCALE = frozenset({
    'LC_ALL', 'LC_ADDRESS', 'LC_COLLATE', 'LC_CTYPE', 'LC_IDENTIFICATION',
    'LC_MEASUREMENT', 'LC_MESSAGES', 'LC_MONETARY', 'LC_NAME', 'LC_NUMERIC',
    'LC_PAPER', 'LC_TELEPHONE', 'LC_TIME',
})
_CLI = {
    'acp': frozenset({'KIMI_CODE_HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME'}),
    'claude': frozenset(),
    'codex': frozenset({'CODEX_HOME'}),
    'grok': frozenset({'GROK_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME'}),
}
_CALLBACK = frozenset({'PATH', 'ANPAI_BASE_URL', 'ANPAI_TOKEN_FILE', 'ANPAI_PYTHON',
                       'ANPAI_SESSION', 'ANPAI_SESSION_AUTH'})


def child_environment(cli, callback=None):
    """Inherit only named runtime variables; callback values come from this turn."""
    env = {name: os.environ[name] for name in _RUNTIME | _LOCALE | _CLI[cli] if name in os.environ}
    if callback is not None:
        env.update({name: callback[name] for name in _CALLBACK if name in callback})
    return env
