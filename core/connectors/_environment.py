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
    'antigravity': frozenset({'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME'}),
    'claude': frozenset(),
    'codex': frozenset({'CODEX_HOME'}),
    'grok': frozenset({'GROK_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME'}),
    'opencode': frozenset({'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME'}),
}
_CALLBACK = frozenset({'PATH', 'ANPAI_BASE_URL', 'ANPAI_PYTHON',
                       'ANPAI_SESSION', 'ANPAI_SESSION_AUTH'})
_CLAUDE_NON_DEFAULT_LOGIN = frozenset({
    'CLAUDE_CONFIG_DIR', 'ANTHROPIC_CONFIG_DIR', 'CI',
    'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_SKIP_AUTH_LOGIN',
    'CLAUDE_CODE_SIMPLE', 'CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST',
    'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY',
    'CLAUDE_CODE_USE_ANTHROPIC_AWS', 'CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD',
    'CLAUDE_CODE_USE_MANTLE', 'CLAUDE_CODE_SKIP_BEDROCK_AUTH',
    'CLAUDE_CODE_SKIP_VERTEX_AUTH', 'CLAUDE_CODE_SKIP_FOUNDRY_AUTH',
    'CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH', 'CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH',
    'CLAUDE_CODE_SKIP_MANTLE_AUTH', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN',
    'ANTHROPIC_BASE_URL', 'ANTHROPIC_CUSTOM_HEADERS', 'ANTHROPIC_PROFILE',
    'ANTHROPIC_FEDERATION_RULE_ID', 'ANTHROPIC_ORGANIZATION_ID', 'ANTHROPIC_WORKSPACE_ID',
    'ANTHROPIC_AWS_API_KEY', 'ANTHROPIC_AWS_BASE_URL', 'ANTHROPIC_AWS_WORKSPACE_ID',
    'ANTHROPIC_GOOGLE_CLOUD_BASE_URL', 'ANTHROPIC_GOOGLE_CLOUD_PROJECT',
    'ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID', 'ANTHROPIC_FOUNDRY_API_KEY',
    'ANTHROPIC_FOUNDRY_AUTH_TOKEN', 'ANTHROPIC_FOUNDRY_BASE_URL', 'ANTHROPIC_FOUNDRY_RESOURCE',
    'ANTHROPIC_BEDROCK_BASE_URL', 'ANTHROPIC_BEDROCK_MANTLE_BASE_URL',
    'ANTHROPIC_VERTEX_BASE_URL', 'ANTHROPIC_VERTEX_PROJECT_ID', 'AWS_BEARER_TOKEN_BEDROCK',
})
_CLAUDE_LOGIN_ERROR = '检测到 {}，Claude 连接器只支持默认登录'


class ClaudeLoginError(ValueError):
    code = 'CLAUDE_NON_DEFAULT_LOGIN'

    def __init__(self, name):
        self.reason = _CLAUDE_LOGIN_ERROR.format(name)
        super().__init__(self.reason)


def child_environment(cli, callback=None):
    """Inherit only named runtime variables; callback values come from this turn."""
    if cli == 'claude':
        name = next((name for name in sorted(_CLAUDE_NON_DEFAULT_LOGIN) if name in os.environ), None)
        if name is not None:
            raise ClaudeLoginError(name)
    env = {name: os.environ[name] for name in _RUNTIME | _LOCALE | _CLI[cli] if name in os.environ}
    if callback is not None:
        env.update({name: callback[name] for name in _CALLBACK if name in callback})
    return env


def read_keychain(reference):
    """Read one macOS generic password, with diagnostics confined to the helper."""
    import subprocess
    from core.distribute.references import keychain_item

    service, account = keychain_item(reference)
    try:
        value = subprocess.run(['/usr/bin/security', 'find-generic-password',
                                '-s', service, '-a', account, '-w'],
                               stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, check=True, timeout=5).stdout
        return value.removesuffix(b'\n').decode('utf-8')
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError('MCP keychain item unavailable') from None


def mcp_environment(refs, resolve):
    env = {name: os.environ[name] for name in (_RUNTIME | _LOCALE) - refs.keys()
           if name in os.environ}
    for name, reference in refs.items():
        try:
            value = resolve(reference)
            if not isinstance(value, str) or not value or '\0' in value:
                raise ValueError()
            value.encode()
        except (OSError, ValueError):
            raise ValueError('MCP keychain item unavailable') from None
        env[name] = value
    return env
