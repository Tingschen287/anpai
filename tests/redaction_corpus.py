"""Fixed redaction corpus for sanitize_read_text.

每条正例是一行或一段「键 = 值」写法，打码后必须不泄漏合成秘密、保留键名；
反例是敏感词不在键名结尾的写法，必须逐字原样返回。全部秘密均为合成值。
"""

from __future__ import annotations


class RedactionCase(tuple):
    """(case_id, source, expected, secret)。expected 为精确输出。"""

    __slots__ = ()

    def __new__(cls, case_id: str, source: str, expected: str, secret: str) -> "RedactionCase":
        return super().__new__(cls, (case_id, source, expected, secret))

    @property
    def case_id(self) -> str:
        return self[0]

    @property
    def source(self) -> str:
        return self[1]

    @property
    def expected(self) -> str:
        return self[2]

    @property
    def secret(self) -> str:
        return self[3]


POSITIVE_CASES: list[RedactionCase] = [
    # --- .env 风格（KEY=VALUE、带前缀） ---
    RedactionCase(
        "env-openai-api-key",
        "OPENAI_API_KEY=SYNTHETIC-SK-001\n",
        "OPENAI_API_KEY=[REDACTED]\n",
        "SYNTHETIC-SK-001",
    ),
    RedactionCase(
        "env-db-password",
        "DB_PASSWORD=SYNTHETIC-PW-002\n",
        "DB_PASSWORD=[REDACTED]\n",
        "SYNTHETIC-PW-002",
    ),
    RedactionCase(
        "env-aws-secret-access-key",
        "AWS_SECRET_ACCESS_KEY=SYNTHETIC-AWS-003\n",
        "AWS_SECRET_ACCESS_KEY=[REDACTED]\n",
        "SYNTHETIC-AWS-003",
    ),
    RedactionCase(
        "env-github-token",
        "GITHUB_TOKEN=SYNTHETIC-GH-004\n",
        "GITHUB_TOKEN=[REDACTED]\n",
        "SYNTHETIC-GH-004",
    ),
    RedactionCase(
        "env-single-quotes",
        "STRIPE_API_KEY='SYNTHETIC-STRIPE-005'\n",
        "STRIPE_API_KEY=[REDACTED]\n",
        "SYNTHETIC-STRIPE-005",
    ),
    RedactionCase(
        "env-value-with-spaces",
        'MAIL_PASSWORD="SYNTHETIC PASS WORD 006"\n',
        "MAIL_PASSWORD=[REDACTED]\n",
        "SYNTHETIC PASS WORD 006",
    ),
    RedactionCase(
        "env-comment-after-value",
        # 无引号的值遮到行尾：尾部注释一起遮掉，宁多勿漏。
        "REDIS_PASSWORD=SYNTHETIC-REDIS-007 # keep out of logs\n",
        "REDIS_PASSWORD=[REDACTED]\n",
        "SYNTHETIC-REDIS-007",
    ),
    # --- shell export / set 前缀 ---
    RedactionCase(
        "shell-export-token",
        "export ANSIBLE_VAULT_PASSWORD=SYNTHETIC-VAULT-008\n",
        "export ANSIBLE_VAULT_PASSWORD=[REDACTED]\n",
        "SYNTHETIC-VAULT-008",
    ),
    RedactionCase(
        "shell-export-quoted",
        'export SERVICE_API_KEY="SYNTHETIC-SVC-009"\n',
        "export SERVICE_API_KEY=[REDACTED]\n",
        "SYNTHETIC-SVC-009",
    ),
    RedactionCase(
        "shell-set-token",
        "set -x; FOO_TOKEN=SYNTHETIC-TOK-010\n",
        "set -x; FOO_TOKEN=[REDACTED]\n",
        "SYNTHETIC-TOK-010",
    ),
    # --- JSON（带引号键，单/双引号、紧凑与带空格） ---
    RedactionCase(
        "json-client-secret",
        '{"client_secret":"SYNTHETIC-CS-011"}\n',
        '{"client_secret":[REDACTED]}\n',
        "SYNTHETIC-CS-011",
    ),
    RedactionCase(
        "json-access-token",
        '{"access_token": "SYNTHETIC-AT-012"}\n',
        '{"access_token": [REDACTED]}\n',
        "SYNTHETIC-AT-012",
    ),
    RedactionCase(
        "json-mixed-keys",
        '{"safe":"SYNTHETIC-PUBLIC-A","api_key":"SYNTHETIC-JK-013","also_safe":1}\n',
        '{"safe":"SYNTHETIC-PUBLIC-A","api_key":[REDACTED],"also_safe":1}\n',
        "SYNTHETIC-JK-013",
    ),
    RedactionCase(
        "json-single-quoted-key",
        "{'refresh_token': 'SYNTHETIC-RT-014'}\n",
        "{'refresh_token': [REDACTED]}\n",
        "SYNTHETIC-RT-014",
    ),
    RedactionCase(
        "json-camel-key",
        '{"awsSecretKey":"SYNTHETIC-AWSK-015","ok":true}\n',
        '{"awsSecretKey":[REDACTED],"ok":true}\n',
        "SYNTHETIC-AWSK-015",
    ),
    # --- YAML（key: value、带引号、缩进嵌套） ---
    RedactionCase(
        "yaml-password",
        "database:\n  password: SYNTHETIC-YML-PW-016\n",
        "database:\n  password: [REDACTED]\n",
        "SYNTHETIC-YML-PW-016",
    ),
    RedactionCase(
        "yaml-quoted-value",
        'stripe:\n  secret_key: "SYNTHETIC-YML-SK-017"\n',
        "stripe:\n  secret_key: [REDACTED]\n",
        "SYNTHETIC-YML-SK-017",
    ),
    RedactionCase(
        "yaml-api-key-inline",
        # 无引号值遮到行尾，收尾的 `}` 一起遮掉（宁多勿漏）。
        "secrets: {api_key: SYNTHETIC-INLINE-018}\n",
        "secrets: {api_key: [REDACTED]\n",
        "SYNTHETIC-INLINE-018",
    ),
    RedactionCase(
        "yaml-single-quoted-value",
        "oauth:\n  client_secret: 'SYNTHETIC-OAUTH-019'\n",
        "oauth:\n  client_secret: [REDACTED]\n",
        "SYNTHETIC-OAUTH-019",
    ),
    # --- INI ---
    RedactionCase(
        "ini-password",
        "[database]\npassword = SYNTHETIC-INI-PW-020\nhost = localhost\n",
        "[database]\npassword = [REDACTED]\nhost = localhost\n",
        "SYNTHETIC-INI-PW-020",
    ),
    RedactionCase(
        "ini-session",
        "[web]\nsession_key=SYNTHETIC-SESSION-021\n",
        "[web]\nsession_key=[REDACTED]\n",
        "SYNTHETIC-SESSION-021",
    ),
    # --- 驼峰键名 ---
    RedactionCase(
        "camel-client-secret",
        "clientSecret: SYNTHETIC-CAMEL-022\n",
        "clientSecret: [REDACTED]\n",
        "SYNTHETIC-CAMEL-022",
    ),
    RedactionCase(
        "camel-db-password",
        "dbPassword=SYNTHETIC-DBPW-023\n",
        "dbPassword=[REDACTED]\n",
        "SYNTHETIC-DBPW-023",
    ),
    RedactionCase(
        "camel-refresh-token",
        "  refreshToken = SYNTHETIC-RTOK-024\n",
        "  refreshToken = [REDACTED]\n",
        "SYNTHETIC-RTOK-024",
    ),
    # --- 点号 / 连字符前缀 ---
    RedactionCase(
        "dotted-key",
        "my.db.password: SYNTHETIC-DOTTED-025\n",
        "my.db.password: [REDACTED]\n",
        "SYNTHETIC-DOTTED-025",
    ),
    RedactionCase(
        "hyphen-key",
        "x-api-key: SYNTHETIC-HYPHEN-026\n",
        "x-api-key: [REDACTED]\n",
        "SYNTHETIC-HYPHEN-026",
    ),
    # --- 带空格值 / 到行尾 ---
    RedactionCase(
        "value-with-spaces-colon",
        "password: SYNTHETIC PASS WORD 027 OK\n",
        "password: [REDACTED]\n",
        "SYNTHETIC PASS WORD 027",
    ),
    RedactionCase(
        "cookie-whole-line",
        "cookie: session=SYNTHETIC-SESS-028; theme=dark\n",
        "cookie: [REDACTED]\n",
        "SYNTHETIC-SESS-028",
    ),
    # --- PEM（整块与未闭合）。PEM 头尾在运行时拼接，避免静态扫描误报。 ---
    RedactionCase(
        "pem-block",
        "-----BEGIN RSA " + "PRIVATE KEY-----\nSYNTHETIC-PEM-BODY-029\n-----END RSA " + "PRIVATE KEY-----\n",
        "[REDACTED PRIVATE KEY]\n",
        "SYNTHETIC-PEM-BODY-029",
    ),
    RedactionCase(
        "pem-truncated-no-end",
        "-----BEGIN " + "PRIVATE KEY-----\nSYNTHETIC-PEM-TAIL-030",
        "[REDACTED PRIVATE KEY]",
        "SYNTHETIC-PEM-TAIL-030",
    ),
    # --- Bearer / Authorization 头 ---
    RedactionCase(
        "bearer-header",
        "Authorization: Bearer SYNTHETICBEARER031XYZ\n",
        "Authorization: [REDACTED]\n",
        "SYNTHETICBEARER031XYZ",
    ),
    RedactionCase(
        "bearer-inline",
        # 键值判定先把 Authorization 的值（含引号后半段）遮到行尾，Bearer 递归无残留。
        'curl -H "Authorization: Bearer SYNTHETICBEARER032QQ" https://example.test\n',
        "curl -H \"Authorization: [REDACTED]\n",
        "SYNTHETICBEARER032QQ",
    ),
]

# 反例：敏感词出现在键名里但不在结尾，或词形只是长词的一部分，不得打码。
# sanitize_read_text 对这些输入必须逐字原样返回。
NEGATIVE_CASES: list[tuple[str, str]] = [
    ("soft-token-budget", "soft_token_budget: 10000\n"),
    ("input-tokens", "input_tokens=4096\n"),
    ("token-count", "token_count: 3\n"),
    ("max-tokens", "maxTokens=8192\n"),
    ("token-limit", "token_limit: 128000\n"),
    ("tokenizer", "tokenizer: bert-base\n"),
    ("api-key-note", "api_keynote=SYNTHETIC-NOT-A-KEY\n"),
    ("key-note", "key_note: see docs\n"),
    ("secret-notes", "secret_notes: public summary\n"),
    ("cookies-enabled", "cookies_enabled: true\n"),
    ("session-notes", "session_notes_url: https://example.test\n"),
    ("authored-by", "authored_by: demo-user\n"),
    ("auth-endpoint", "auth_endpoint: /oauth/authorize\n"),
    ("public-safe-value", 'safe=yes\npublic_key="SYNTHETIC-PUBLIC-KEY-VALUE"\n'),
]
