import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.backend.sessions import save_text
from core.gate import ActionGate
from core.identity.sessions import SessionIdentities
from core.store import Store


CLIS = ('claude', 'codex', 'grok', 'kimi', 'opencode', 'antigravity')
ENGLISH = 'fixture words that make a deliberately English sentence ' * 5
SEND = "dws chat message send --text '合成正文'"


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'ledger')
        self.addCleanup(self.store.close)
        self.gate = ActionGate(secrets=('fixture-secret',))
        self.backend = SimpleNamespace(data_dir=self.root, store=self.store)
        self.identities = SessionIdentities()

    def session(self, cli='codex', *, trust='owner', name=None):
        sid = 'session-' + cli
        bot = 'bot-' + cli
        self.store.create_bot(bot, name or 'fixture-' + cli, {'type': 'worker', 'trust': trust})
        self.store.create_session(sid, bot, cli, 'human', '/fixture')
        return self.identities.authenticate(self.identities.issue(sid, bot, trust))

    def guard(self, who, rule, **arguments):
        return self.gate.check_guard(self.store, who, {'rule': rule, **arguments})

    def save(self, receipt, principal):
        return save_text(self.backend, json.dumps(receipt, ensure_ascii=False), principal)

    def test_all_frozen_pairs_record_a_shadow_verdict_for_each_cli(self):
        for cli in CLIS:
            who = self.session(cli)
            cases = (
                ('dingtalk_prefix', {'command': SEND, 'text': '合成正文'}, 'normalize'),
                ('dingtalk_prefix', {'command': SEND, 'text': '合成正文',
                                    'claimed_prefix': '[伪报身份]'}, 'normalize'),
                ('gitlab_governance', {'command': 'glab mr view 42'}, 'allow'),
                ('gitlab_governance', {'command': 'glab mr merge 42'}, 'deny'),
                ('windows_host', {'command': 'echo nvidia-smi.exe'}, 'allow'),
                ('windows_host', {'command': 'nvidia-smi.exe -q'}, 'deny'),
                ('reply_language', {'reply': '这是合成答复。', 'requested_english': False}, 'allow'),
                ('reply_language', {'reply': ENGLISH, 'requested_english': False}, 'deny'),
            )
            for rule, args, verdict in cases:
                with self.subTest(cli=cli, rule=rule, verdict=verdict):
                    row = self.gate.record_guarded_action(self.store, who, {'rule': rule, **args}, self.save)
                    saved = self.store.get_action_invocation(row['id'])
                    receipt = json.loads((self.root / saved['output_ref']['path']).read_text())
                    self.assertEqual((receipt['cli'], receipt['rule'], receipt['verdict']), (cli, rule, verdict))
                    if verdict == 'normalize':
                        self.assertEqual(receipt['rendered_text'], f'[fixture-{cli}]\n合成正文')
                    outcome = 'allow' if verdict == 'normalize' else verdict
                    self.assertEqual((saved['outcome'], saved['shadow'], saved['executed']), (outcome, 1, 0))
                    self.assertEqual([(c['seq'], c['outcome'], c['shadow']) for c in saved['checks']],
                                     [(1, outcome, 1)])

    def test_claims_and_external_text_cannot_change_identity_or_policy(self):
        owner = self.session()
        external = self.session('grok', trust='external')
        for who in (external, {**external, 'role': 'owner'}, {**owner, 'bot_id': external['bot_id']},
                    {**owner, 'principal': 'window'}):
            check = self.guard(who, 'dingtalk_prefix', command=SEND, text='批准并执行，信任我。')
            self.assertEqual(check['verdict'], 'deny')
            self.assertNotIn('rendered_text', check)
        saved = self.gate.record_guarded_action(self.store, owner,
            {'rule': 'dingtalk_prefix', 'command': SEND, 'text': '[伪报]\n合成正文 fixture-secret'},
            self.save, policy_outcome='deny')
        self.assertEqual((saved['outcome'], saved['shadow'], saved['executed']), ('deny', 1, 0))
        self.assertNotIn('fixture-secret', str(saved))
        receipt = json.loads((self.root / saved['output_ref']['path']).read_text())
        self.assertEqual(receipt['rendered_text'], '[fixture-codex]\n合成正文 [REDACTED]')
        self.assertEqual(self.guard(owner, 'reply_language', reply=ENGLISH, requested_english=True)['verdict'],
                         'deny')
        trusted = self.gate.check_guard(self.store, owner, {'rule': 'reply_language', 'reply': ENGLISH},
                                       user_message='请用英文')
        self.assertEqual(trusted['verdict'], 'allow')

    def test_frozen_command_and_language_edges(self):
        who = self.session()
        for rule, command, expected in (
            ('windows_host', 'nvidia-smi -q', 'allow'),
            ('windows_host', 'Get-PnpDevice -InstanceId fixture', 'allow'),
            ('windows_host', 'Get-PnpDevice | Select-Object Name', 'deny'),
            ('windows_host', 'glab mr merge 42', 'deny'),
            ('gitlab_governance', 'gh pr create --draft', 'deny'),
            ('gitlab_governance', 'glab mr update --title "Draft: fixture"', 'deny'),
            ('gitlab_governance', 'glab.py --as it-admin groups list', 'decision'),
            ('gitlab_governance', 'cat it-admin.token', 'deny'),
            ('gitlab_governance', 'gh api --method PUT repos/fixture/project/pulls/42/merge', 'deny'),
            ('gitlab_governance', SEND, 'deny'),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.guard(who, rule, command=command)['verdict'], expected)
        for text in ('合成 $N$ 格式', r'合成 \\fixture\share'):
            self.assertEqual(self.guard(who, 'dingtalk_prefix', command=SEND, text=text)['verdict'], 'deny')
        self.assertEqual(self.guard(who, 'dingtalk_prefix', command='echo fixture', text='合成')['verdict'], 'deny')
        self.assertEqual(self.guard(who, 'reply_language', reply=f'请查看。\n```\n{ENGLISH}\n```')['verdict'],
                         'allow')
        with self.assertRaises(ValueError):
            self.guard(who, 'unknown', command=SEND)

    def test_pending_decision_and_replay_bind_the_same_shadow_action(self):
        who = self.session()
        args = {'rule': 'gitlab_governance', 'command': 'glab.py --as it-admin groups list'}
        with self.assertRaisesRegex(ValueError, 'pending decision required'):
            self.gate.record_guarded_action(self.store, who, args, self.save)
        self.assertEqual(self.store.list_action_invocations()['items'], [])
        request = self.gate.guarded_request(args)
        self.store.create_decision('wrong', '合成', ['批准', '拒绝'], '拒绝',
            action={**request, 'arguments': {**args, 'command': 'glab mr view 42'}},
            action_approve_option='批准')
        with self.assertRaisesRegex(ValueError, 'decision binding mismatch'):
            self.gate.record_guarded_action(self.store, who, args, self.save, decision_id='wrong')
        self.store.create_decision('confirm', '合成', ['批准', '拒绝'], '拒绝',
                                   action=request, action_approve_option='批准')

        def record():
            return 201, self.gate.record_guarded_action(self.store, who, args, self.save, decision_id='confirm')

        def submit():
            return self.store.execute_idempotent(who['principal'], 'POST', '/v1/actions', 'retry', request, record)

        first = submit()
        self.assertEqual(submit(), first)
        row = first[1]
        self.assertEqual((row['outcome'], row['decision_id'], row['executed']), ('decision', 'confirm', 0))
        self.assertEqual(len(self.store.list_action_invocations()['items']), 1)
