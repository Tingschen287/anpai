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
_CLAUDE_NON_DEFAULT_LOGIN = frozenset({
    'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_SKIP_AUTH_LOGIN',
    'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY',
    'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'ANTHROPIC_CUSTOM_HEADERS',
})
_CLAUDE_LOGIN_ERROR = 'Claude 仅支持默认登录：启动环境不得设置自定义配置目录、网关或环境认证变量'


def child_environment(cli, callback=None):
    """Inherit only named runtime variables; callback values come from this turn."""
    if cli == 'claude' and any(name in os.environ for name in _CLAUDE_NON_DEFAULT_LOGIN):
        raise ValueError(_CLAUDE_LOGIN_ERROR)
    env = {name: os.environ[name] for name in _RUNTIME | _LOCALE | _CLI[cli] if name in os.environ}
    if callback is not None:
        env.update({name: callback[name] for name in _CALLBACK if name in callback})
    return env
