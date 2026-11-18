"""Run explicitly: python3.12 tests/ui/checks.py. Never starts an App."""
import ast
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import core.testing
import evidence
import fixture
import harness
import run
import runtime
from fake_work import ARTIFACT, HANDOFFS, TITLES


class GateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir='/private/tmp')
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.local, self.shared = root / 'local', root / 'shared'

    def test_cooldown_uses_completion_time_and_boundary(self):
        with harness.Gate(self.local, self.shared) as gate:
            gate.check(now=1000)
            gate.record('active', now=1000)
            with self.assertRaisesRegex(RuntimeError, '未确认正常退出'):
                gate.check(now=2000)
            gate.record('complete', now=2000)
            with self.assertRaisesRegex(RuntimeError, '10 分钟'):
                gate.check(now=2599)
            gate.check(now=2600)
            with self.assertRaisesRegex(RuntimeError, '10 分钟'):
                gate.check(now=1999)  # clock moved backwards

    def test_shared_gate_applies_across_checkouts(self):
        with harness.Gate(self.local, self.shared) as gate:
            gate.record('complete', now=1000)
        with harness.Gate(self.local.parent / 'other', self.shared) as gate:
            with self.assertRaisesRegex(RuntimeError, '10 分钟'):
                gate.check(now=1200)

    def test_lock_and_corrupt_records_fail_closed(self):
        with harness.Gate(self.local, self.shared) as gate:
            with self.assertRaisesRegex(RuntimeError, '已有一轮'):
                with harness.Gate(self.local.parent / 'other', self.shared):
                    pass
            (self.local / 'last-run.json').write_text('bad')
            with self.assertRaisesRegex(RuntimeError, '损坏'):
                gate.check(now=3000)

    def test_partial_write_stays_active(self):
        with harness.Gate(self.local, self.shared) as gate:
            gate.record('active', now=1000)
            (self.shared / 'last-run.json').unlink()
            with self.assertRaisesRegex(RuntimeError, '未确认正常退出'):
                gate.check(now=5000)


@unittest.skipUnless(harness.HELPER.is_file(), '先用 run.py --check 准备 AnpaiAX')
class AXTests(unittest.TestCase):
    def assert_trusted_reply(self, ax):
        self.addCleanup(ax.close)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            reply = ax.call('trusted')
        self.assertIs(reply.get('ok'), True)
        self.assertIsInstance(reply.get('trusted'), bool)
        return output.getvalue()

    def test_trusted_with_own_identity(self):
        ax = harness.AX()
        output = self.assert_trusted_reply(ax)
        if not ax.uses_own_identity:
            self.skipTest('本机没有独立授权的启动接口')
        self.assertIn('辅助功能授权按这个固定文件检查', output)

    def test_trusted_with_fallback(self):
        with patch.object(harness.ctypes, 'CDLL', return_value=object()):
            ax = harness.AX()
        output = self.assert_trusted_reply(ax)
        self.assertFalse(ax.uses_own_identity)
        self.assertIn('按启动它的终端', output)


class PreflightTests(unittest.TestCase):
    def test_no_permission_exits_before_service_or_app(self):
        class DeniedAX:
            def call(self, command, **_):
                self_command = command
                if self_command != 'trusted':
                    raise AssertionError('unexpected AX call')
                return {'ok': True, 'trusted': False}
            def close(self):
                pass
        out = io.StringIO()
        with patch.object(run, 'prepare_helper'), patch.object(run, 'AX', DeniedAX), \
             patch.object(run, 'Gate', side_effect=AssertionError('gate used')), \
             patch.object(run.Service, 'start', side_effect=AssertionError('service started')), \
             patch.object(sys, 'argv', ['run.py']), contextlib.redirect_stdout(out):
            self.assertEqual(run.main(), 2)
        self.assertIn(str(harness.HELPER), out.getvalue())
        self.assertIn('未启动 App', out.getvalue())

    def test_ci_cannot_start_even_with_permission(self):
        class AllowedAX:
            def call(self, command, **_): return {'ok': True, 'trusted': True}
            def close(self): pass
        with patch.object(run, 'prepare_helper'), patch.object(run, 'AX', AllowedAX), \
             patch.object(run, 'Gate', side_effect=AssertionError('gate used')), \
             patch.dict(os.environ, {'CI': 'true'}), patch.object(sys, 'argv', ['run.py', '--milestone']):
            with self.assertRaisesRegex(RuntimeError, 'CI 中禁止'):
                run.main()

    def test_environment_strips_ambient_configuration(self):
        with patch.dict(os.environ, {'ANPAI_DATA_DIR': '/sensitive', 'ANPAI_SIGNER_TEAM_ID': 'bad',
                                     'PYTHONPATH': '/bad', 'SAFE_KEY': 'ok'}, clear=True):
            env = harness.clean_env()
        self.assertEqual(env, {'SAFE_KEY': 'ok'})

    def test_fixture_is_accepted_by_e1(self):
        with tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
            config = Path(tmp) / 'config.json'
            config.write_text(json.dumps(fixture.configuration(), ensure_ascii=False))
            parsed = core.testing.load(config)
        self.assertEqual(len(parsed['scripts']), 7)
        self.assertEqual(fixture.supervisor()['executors'][0]['cli'], 'fake')

class ResultTests(unittest.TestCase):
    def test_step_table_covers_runner_in_order_and_only_depends_on_earlier_steps(self):
        tree = ast.parse(Path(run.__file__).read_text())
        scenarios = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'scenarios')
        steps = [node.args[0].value for node in sorted(ast.walk(scenarios), key=lambda node: getattr(node, 'lineno', 0))
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'run']
        self.assertEqual(steps, list(runtime.STEPS))
        seen = set()
        for name, (_, dependencies) in runtime.STEPS.items():
            self.assertEqual(len(dependencies), len(set(dependencies)))
            self.assertTrue(set(dependencies) <= seen)
            seen.add(name)

    def test_selectors_match_product_identifiers(self):
        swift = '\n'.join(path.read_text() for path in (harness.ROOT / 'mac/Sources').rglob('*.swift'))
        product = set(re.findall(r'\.accessibilityIdentifier\("([^"]+)"\)', swift))
        product = {re.sub(r'\\\([^)]*\)', '*', selector) for selector in product}
        prefixes = ('bot-', 'conversation-', 'decision-', 'lead-', 'section-', 'work-')
        selectors = {'decisions'}
        for filename in ('runtime.py', 'milestones.py', 'run.py'):
            tree = ast.parse((harness.HERE / filename).read_text())
            parts = {piece for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for piece in node.values}
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr):
                    selector = ''.join(piece.value if isinstance(piece, ast.Constant) else '*' for piece in node.values)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in parts:
                    selector = node.value
                else:
                    continue
                if selector.startswith(prefixes) and re.fullmatch(r'[a-z0-9*-]+', selector):
                    selectors.add(selector + '*' if selector.endswith('-') else selector)
        for selector in sorted(selectors):
            actual = re.sub(r'(?<=-)\d+(?=-|$)', '*', selector)
            if actual == 'bot-executor-*-*':
                for field in ('cli', 'effort', 'model'):
                    self.assertIn('bot-executor-*-' + field, product)
            else:
                self.assertIn(actual, product, selector)

    def test_failure_saves_redacted_artifacts_before_recovery_and_runs_independent_steps(self):
        class App:
            run_id, pid = 'safe', 1

            def __init__(self):
                self.ax = self
                self.recovered = False

            def call(self, command, **_):
                assert not self.recovered
                row = {'role': 'AXTextField', 'id': 'conversation-input', 'title': 'SECRET TITLE',
                       'description': 'SECRET DESCRIPTION', 'value': 'SECRET BODY', 'enabled': True}
                return {'ok': True, 'nodes': [row], 'node': row}

            def screenshot(self, _):
                return '未授权屏幕录制'

            def recover(self):
                self.recovered = True

        with tempfile.TemporaryDirectory(dir='/private/tmp') as tmp:
            root = Path(tmp)
            (root / 'service.log').write_text('{"host": "127.0.0.1", "port": 12345}\nRuntimeError: SECRET LOG\n')
            app = App()
            service = type('Service', (), {'root': root})()
            with patch.object(runtime, 'RESULTS', root), patch.dict(runtime.STEPS, {
                    'next': ('依赖样例', ('m1-4',)),
            }):
                suite = runtime.Suite(app, service)
                suite.run('m1-4', lambda: runtime.require(False, '固定失败提示'))
                suite.run('next', lambda: self.fail('blocked step ran'))
                suite.run('m1-5', lambda: '独立执行' if app.recovered else self.fail('not recovered'))
                suite.report(True)
            report = (root / 'LAST-RUN.md').read_text()
            self.assertIn('| 编号 | 内容 | 结果 | 证据与限制 | 截图 | 失败现场 |', report)
            self.assertIn('safe-m1-4-ax.json，safe-m1-4-service.log', report)
            self.assertTrue(all(len(line.split('|')) == 8 for line in report.splitlines() if line.startswith('|')))
            self.assertEqual([row[2] for row in suite.rows], ['失败', '未执行', '通过'])
            tree = json.loads((root / 'safe-m1-4-ax.json').read_text())
            self.assertEqual(tree['nodes'][0]['value_length'], len('SECRET BODY'))
            self.assertEqual(tree['focus']['role'], 'AXTextField')
            log = (root / 'safe-m1-4-service.log').read_text()
            self.assertIn('loopback 端口 12345', log)
            self.assertNotIn('SECRET', report + log + json.dumps(tree))


class BundleSigningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='anpai-ui-signing-', dir='/private/tmp')
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.app = root / 'Anpai.app'
        contents = self.app / 'Contents'
        self.resources = contents / 'Resources'
        self.resources.mkdir(parents=True)
        (contents / 'MacOS').mkdir()
        shutil.copyfile(harness.ROOT / 'mac/Resources/Info.plist', contents / 'Info.plist')
        shutil.copyfile(harness.ROOT / 'mac/Resources/service-launch.py', self.resources / 'service-launch.py')
        shutil.copy('/usr/bin/true', contents / 'MacOS/Anpai')
        subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', str(self.app)],
                       check=True, capture_output=True)
        self.service = harness.Service(root, self.app)
        self.addCleanup(self.service.close)

    def test_signing_does_not_write_bytecode_to_bundle(self):
        # The documented checks command disables bytecode; a manual milestone need not.
        with patch.object(sys, 'dont_write_bytecode', False):
            args = self.service.signing()
        self.assertEqual(args[:3], ['--signer-bundle-id', 'app.anpai.mac', '--signer-test-anchor'])
        self.assertRegex(args[3], r'^adhoc:[0-9a-fA-F]{40}$')
        self.assertFalse((self.resources / '__pycache__').exists())
        subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(self.app)], check=True)

    def test_signing_failure_reports_invalid_resource(self):
        unsealed = self.resources / 'added-after-signing.txt'
        unsealed.touch()
        with self.assertRaises(RuntimeError) as failure:
            self.service.signing()
        self.assertIn(str(unsealed), str(failure.exception))


class E1Tests(unittest.TestCase):
    def test_real_isolated_service_uses_fake_and_survives_restart(self):
        with tempfile.TemporaryDirectory(prefix='aui-', dir='/private/tmp') as tmp:
            service = harness.Service(tmp, '/unused/Anpai.app')
            self.addCleanup(service.close)
            with patch.object(service, 'signing', return_value=[]):
                service.start()
                self.assertTrue(service.test_status()['test_mode'])
                app_env = service.app_env()
                self.assertEqual(app_env['ANPAI_TEST_MODE'], '1')
                self.assertEqual(app_env['ANPAI_DATA_DIR'], str(service.data))
                self.assertEqual(app_env['ANPAI_PACKAGE_TEST_MODE'], '1')
                bot = service.seed()
                self.assertEqual(bot['executors'][0]['cli'], 'fake')
                status, session = service.request('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': 'ui'})
                self.assertEqual(status, 201)
                sid = session['id']
                status, lease = service.request('POST', f'/v1/sessions/{sid}/lease/acquire', {'holder': 'window'})
                self.assertEqual(status, 201)
                status, content = service.request('POST', '/v1/content', {'text': 'UI首轮', 'media_type': 'text/plain'})
                self.assertEqual(status, 201)
                body = {'mid': 'ui-check-message', 'thread': sid, 'to': bot['id'], 'kind': 'question', 'body_ref': content}
                headers = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
                status, receipt = service.request('POST', f'/v1/sessions/{sid}/messages', body, headers)
                self.assertEqual(status, 201)
                turn = receipt['turn']['id']
                result = run.wait_for(lambda: (s if (s := service.get(f'/v1/sessions/{sid}/turns/{turn}'))['state']
                                               not in ('running', 'cancel_pending') else None), 'fake 完成', 20)
                self.assertEqual(result['state'], 'succeeded')
                audit = (service.data / 'run/test/audit.jsonl').read_text()
                self.assertIn('"event": "start"', audit)
                status, content = service.request('POST', '/v1/content', {'text': 'UI未知', 'media_type': 'text/plain'})
                self.assertEqual(status, 201)
                body.update(mid='ui-check-running', body_ref=content)
                status, receipt = service.request('POST', f'/v1/sessions/{sid}/messages', body, headers)
                self.assertEqual(status, 201)
                run.wait_for(lambda: (service.data / 'run/test/audit.jsonl').read_text().count('"event": "start"') >= 2,
                             '持续 fake 已启动', 10)
                service.stop()
                service.start()
                self.assertEqual(service.get('/v1/bots')['items'][0]['id'], bot['id'])
                self.assertTrue(service.test_status()['test_mode'])
                recovered = next(s for s in service.get('/v1/sessions')['items'] if s['id'] == sid)
                self.assertEqual(recovered['state'], 'unknown')

    def test_m2_fake_tools_dispatch_switch_handoff_and_review_without_window(self):
        with tempfile.TemporaryDirectory(prefix='aui-m2-', dir='/private/tmp') as tmp:
            service = harness.Service(tmp, '/unused/Anpai.app')
            with patch.object(service, 'signing', return_value=[]):
                try:
                    service.start()
                    lead = service.seed()
                    crew = service.seed_crew(lead)

                    def open_session(bot):
                        code, session = service.request('POST', '/v1/sessions',
                                                        {'bot_id': bot['id'], 'workdir': bot['studio']})
                        self.assertEqual(code, 201)
                        return session

                    leases = {}

                    def send(session, prompt):
                        sid = session['id']
                        if sid not in leases:
                            code, lease = service.request('POST', f'/v1/sessions/{sid}/lease/acquire', {'holder': 'window'})
                            self.assertEqual(code, 201)
                            leases[sid] = lease
                        lease = leases[sid]
                        code, ref = service.request('POST', '/v1/content', {'text': prompt, 'media_type': 'text/plain'})
                        self.assertEqual(code, 201)
                        code, receipt = service.request('POST', f'/v1/sessions/{sid}/messages',
                            {'mid': prompt, 'thread': sid, 'to': session['bot_id'], 'kind': 'question', 'body_ref': ref},
                            {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])})
                        self.assertEqual(code, 201)
                        turn = receipt['turn']['id']
                        wait_for_turn = lambda: service.get(f'/v1/sessions/{sid}/turns/{turn}')['state'] == 'succeeded'
                        run.wait_for(wait_for_turn, 'fake 主管或验收者工具返回', 15)

                    first = open_session(lead)
                    send(first, 'UI派活')
                    tasks = service.get('/v1/tasks')['items']
                    self.assertEqual([t['title'] for t in tasks], list(TITLES.values()))
                    changed, checked = tasks

                    def runs(task):
                        return service.get(f"/v1/tasks/{task['id']}/runs")['items']

                    run.wait_for(lambda: len(runs(changed)) == 2 and runs(changed)[-1]['status'] == 'running'
                                 and runs(checked)[-1]['status'] == 'running', '额度耗尽后两位执行者并行', 15)
                    (service.root / 'release').touch()
                    run.wait_for(lambda: all(runs(t)[-1]['status'] == 'done' for t in tasks), '两次 fake 交回', 15)
                    self.assertIn(HANDOFFS[True], (service.workspace / 'change' / ARTIFACT).read_text())
                    send(first, 'UI整理交回')
                    tool_log = service.root / 'fake-tools.log'
                    self.assertEqual(service.get(f"/v1/tasks/{changed['id']}")['state'], 'waiting',
                                     tool_log.read_text() if tool_log.exists() else '')
                    self.assertEqual(service.get(f"/v1/tasks/{checked['id']}")['state'], 'done')
                    reviewer = open_session(crew['reviewer'])
                    for title in ('UI验收返工', 'UI验收通过'):
                        send(reviewer, title)
                    self.assertEqual([r['verdict'] for r in service.get(f"/v1/tasks/{changed['id']}/reviews")['items']],
                                     ['rework', 'pass'])
                    send(first, 'UI收尾')
                    self.assertEqual(service.get(f"/v1/tasks/{changed['id']}")['state'], 'done')
                finally:
                    service.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
