"""Credential masking: labeled values, bare tokens, private-key blocks, and stream splices."""
import unittest

from core.backend.redact import redact, split_stream
from core.backend.sessions import redact as session_redact
from core.backend.sessions import scrub

SK = 'sk-' + 'a' * 24
SK_ANT = 'sk-ant-' + 'b' * 24
GHP = 'ghp_' + 'A' * 36
GITHUB_PAT = 'github_pat_' + 'c' * 22 + '_' + 'd' * 59
SLACK = 'xoxb-123456789012-123456789012-' + 'e' * 24
SLACK_P = 'xoxp-1234567890-' + 'f' * 20
SLACK_A = 'xoxa-1234567890123-' + 'g' * 16
AWS = 'AKIA1234567890ABCDEF'
JWT = 'eyJhbGciOiJub25lIn0.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlMTIzNDU2'
PEM_BODY = 'MIIEowIBAAKCAQEAsecretline'
PEM = ('-----BEGIN RSA PRIVATE KEY-----\n' + PEM_BODY + '\n'
       '-----END RSA PRIVATE KEY-----\n')
OPENSSH = ('-----BEGIN OPENSSH PRIVATE KEY-----\r\n'
           'b3BlbnNzaC1rZXktdjEAAAAAB3NzaC1l\r\n'
           '-----END OPENSSH PRIVATE KEY-----\r\n')


def streamed(text, size=3):
    """Publish the way a turn does, then flush the tail. Secrets must stay out of every prefix."""
    pending, published, prefixes = '', '', []
    for index in range(0, len(text), size):
        pending += text[index:index + size]
        ready, pending = split_stream(pending)
        published += redact(ready)
        prefixes.append(published)
    published += redact(pending)
    prefixes.append(published)
    return published, prefixes


class RedactTests(unittest.TestCase):
    def test_sessions_uses_the_same_redactor(self):
        self.assertIs(session_redact, redact)

    def test_labeled_values_keep_their_prefix(self):
        self.assertEqual(redact('password=sample-secret; hello <script>alert(1)</script>'),
                         'password=[REDACTED]; hello <script>alert(1)</script>')
        self.assertEqual(redact('api_key: abc123, token=zzz'), 'api_key: [REDACTED], token=[REDACTED]')
        self.assertEqual(redact('API-KEY=xyz'), 'API-KEY=[REDACTED]')
        self.assertEqual(redact('Bearer abc.def~_+/='), 'Bearer [REDACTED]')
        self.assertEqual(redact('passwd = hunter2'), 'passwd = [REDACTED]')

    def test_bare_tokens_are_replaced_whole(self):
        samples = (SK, SK_ANT, GHP, GITHUB_PAT, SLACK, SLACK_P, SLACK_A, AWS, JWT)
        for sample in samples:
            with self.subTest(sample=sample[:12]):
                self.assertEqual(redact('see ' + sample + ' now'), 'see [REDACTED] now')
                self.assertNotIn(sample, redact(sample))

    def test_private_key_blocks_including_unclosed_and_crlf(self):
        self.assertEqual(redact('before\n' + PEM + 'after'), 'before\n[REDACTED]\nafter')
        self.assertEqual(redact(OPENSSH), '[REDACTED]\r\n')
        plain = '-----BEGIN PRIVATE KEY-----\n' + PEM_BODY + '\n-----END PRIVATE KEY-----\n'
        self.assertNotIn(PEM_BODY, redact(plain))
        open_block = '-----BEGIN EC PRIVATE KEY-----\n' + PEM_BODY + '\n'
        self.assertNotIn(PEM_BODY, redact(open_block))
        self.assertEqual(redact('pre\n' + open_block), 'pre\n[REDACTED]')

    def test_several_secrets_in_one_blob(self):
        blob = f'password=hunter2 {SK} {AWS}\n{PEM}bearer {JWT}'
        masked = redact(blob)
        for secret in ('hunter2', SK, AWS, PEM_BODY, JWT):
            self.assertNotIn(secret, masked)
        self.assertIn('password=[REDACTED]', masked)

    def test_ordinary_text_is_left_alone(self):
        samples = (
            'ask-for a review of notes.txt',
            'sk-team meets at noon',
            'sk-short',
            'AKIA is four letters',
            'ghp_short is not a token',
            'github_pat_example',
            'xoxb-hello',
            'xoxc-123456789012-abcdefghijklmnop',
            'eyJhbGciOiJub25lIn0',
            'version 1.2.3 and file.name.txt',
            'token 这个词本身不是密钥',
            'the secret plan is public',
            'user@example.com',
            '-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A\n-----END PUBLIC KEY-----\n',
            '-----BEGIN CERTIFICATE-----\nMIIDazCCAlOgAwIBAgIU\n-----END CERTIFICATE-----\n',
        )
        for sample in samples:
            with self.subTest(sample=sample[:24]):
                self.assertEqual(redact(sample), sample)

    def test_chunks_and_lines_do_not_publish_a_partial_secret(self):
        blob = ('ask-for notes.txt\n'
                f'note {SK} mid {SK_ANT}\n'
                f'{PEM}'
                f'aws {AWS} jwt {JWT}\n'
                f'{GHP} {GITHUB_PAT} {SLACK}\n'
                'done\n')
        secrets = (SK, SK_ANT, PEM_BODY, AWS, JWT, GHP, GITHUB_PAT, SLACK)
        for size in (1, 3, 7, 40):
            masked, prefixes = streamed(blob, size)
            with self.subTest(size=size):
                self.assertEqual(masked, redact(blob))
                for secret in secrets:
                    self.assertNotIn(secret, masked)
                    for prefix in prefixes:
                        self.assertNotIn(secret, prefix)
                self.assertIn('ask-for notes.txt', masked)
                self.assertIn('done', masked)

    def test_unfinished_line_stays_held_until_flush(self):
        ready, hold = split_stream('中文\n第二行 password=abc')
        self.assertEqual(ready, '中文\n')
        self.assertEqual(redact(hold), '第二行 password=[REDACTED]')
        ready, hold = split_stream('safe\n-----BEGIN PRIVATE KEY-----\n' + PEM_BODY)
        self.assertEqual(ready, 'safe\n')
        self.assertNotIn(PEM_BODY, ready)
        self.assertIn(PEM_BODY, hold)
        # END is complete but still on the unfinished line: the block stays held,
        # otherwise the body would be masked alone and the END line would leak.
        almost = '-----BEGIN RSA PRIVATE KEY-----\n' + PEM_BODY + '\n-----END RSA PRIVATE KEY-----'
        ready, hold = split_stream(almost)
        self.assertEqual(ready, '')
        self.assertIn(PEM_BODY, hold)
        ready, hold = split_stream(almost + '\n')
        self.assertNotIn(PEM_BODY, redact(ready))
        self.assertNotIn('END RSA', redact(ready))

    def test_scrub_walks_nested_strings(self):
        self.assertEqual(scrub({'a': [SK], 'n': 1, 'b': None}), {'a': ['[REDACTED]'], 'n': 1, 'b': None})
