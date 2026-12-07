import json
import os
from pathlib import Path
import select
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import uuid

from core.backend.registry import ROUTES
from core.testing.control import call


class M5ControlTests(unittest.TestCase):
    def service(self, *, test_mode):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='w1-', dir='/tmp'))).resolve()
        data = root / 'data'
        workspace = root / 'workspace'
        workspace.mkdir()
        args = [sys.executable, '-B', '-m', 'core.api', '--data-dir', str(data),
                '--workspace', str(workspace), '--port', '0']
        env = {'HOME': str(root), 'PATH': '/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE': '1'}
        if test_mode:
            config = root / 'config.json'
            config.write_text(json.dumps({'m5': {'fixture_root': str(root)}}), encoding='utf-8')
            args += ['--test-config', str(config)]
            env['ANPAI_TEST_MODE'] = '1'
        process = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def stop():
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)
                raise

        self.addCleanup(stop)
        self.assertTrue(select.select([process.stdout], [], [], 15)[0], 'service startup timed out')
        address = process.stdout.readline()
        if not address:
            self.fail(process.communicate(timeout=5)[1])
        address = json.loads(address)
        token = (data / 'run' / 'token').read_text().strip()
        return root, data / 'run/test/control.sock', f"http://{address['host']}:{address['port']}", token

    def http(self, base, path, token=None, *, session=None, payload=None):
        headers = {'Idempotency-Key': uuid.uuid4().hex, 'Content-Type': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        if session is not None:
            headers['X-Anpai-Session'] = session
        request = urllib.request.Request(base + path, data=None if payload is None else
                                         json.dumps(payload).encode(), headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as result:
                return result.status, json.load(result)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def test_production_has_no_test_control_socket_or_http_route(self):
        _, control, base, token = self.service(test_mode=False)
        self.assertFalse(control.exists())
        with self.assertRaises(FileNotFoundError):
            call(control, {'op': 'm5', 'cmd': 'configure'})
        self.assertEqual(self.http(base, '/v1/test/m5', token, payload={'cmd': 'configure'})[0], 404)

    def test_view_routes_share_the_contract_and_enforce_query_and_window_auth(self):
        _, _, base, token = self.service(test_mode=False)
        for operation, path in [('get_views_inbox', '/v1/views/inbox'),
                                ('get_views_handoff_export', '/v1/views/handoff/export')]:
            self.assertEqual(ROUTES.get(operation), ('GET', path))
            with self.subTest(path=path):
                status, body = self.http(base, path + '?project=fixture&bot=fixture', token)
                self.assertEqual(status, 200)
                self.assertTrue(body['markdown'].startswith('<!-- 由安排生成，勿手改 -->'))
                for query in ('', '?project=', '?project=a&project=b', '?project=a&bot=x&bot=y',
                              '?project=a&other=x', '?project=a&other=x&other=y'):
                    self.assertEqual(self.http(base, path + query, token)[0], 400, query)
                self.assertEqual(self.http(base, path + '?project=a')[0], 401)
                self.assertEqual(self.http(base, path + '?project=a', token, session='not-issued')[0], 403)

    def test_workspace_projects_observed_after_mount(self):
        root, control, base, token = self.service(test_mode=True)

        def command(cmd, **values):
            return call(control, {'op': 'm5', 'cmd': cmd, **values})

        self.assertEqual(command('observe', channel='workspace_projects')['records'], [])
        workspace = root / 'workspace'
        status, action = self.http(base, '/v1/plugins/workspace/actions/mount', token, payload={
            'target': {'kind': 'plugin', 'plugin_id': 'workspace'}, 'action': 'mount',
            'arguments': {'path': str(workspace)}})
        self.assertEqual((status, action['status']), (201, 'succeeded'), action)
        # No Graph project is configured, so the workspace's default project is named after it.
        records = command('observe', channel='workspace_projects')['records']
        self.assertEqual([(row['path'], row['project']) for row in records], [(str(workspace), 'workspace')])
        self.assertTrue(records[0]['assigned_at'].endswith('Z'))
        self.assertEqual(command('observe', channel='workspace_projects', path=str(workspace))['records'], records)
        self.assertEqual(command('observe', channel='workspace_projects', path='/elsewhere')['records'], [])
        self.assertFalse(command('observe', channel='workspace_projects', path=1)['ok'])

    def test_load_sources_reports_product_files(self):
        _, control, _, _ = self.service(test_mode=True)
        result = call(control, {'op': 'm5', 'cmd': 'observe', 'channel': 'load_sources'})
        self.assertTrue(result['ok'], result.get('error'))
        records = result['records']
        self.assertEqual({row['kind'] for row in records},
                         {'core', 'graph', 'schedule', 'workspace', 'controller'})
        source = Path(__file__).resolve().parents[3]
        for row in records:
            path = Path(row['path'])
            self.assertTrue(path.is_relative_to(source), row)
            self.assertTrue(path.is_file(), row)

    def test_control_seeds_projects_and_rejects_escape_and_unimplemented_domains(self):
        root, control, base, token = self.service(test_mode=True)
        self.assertEqual(stat.S_IMODE(control.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(control.parent.stat().st_mode), 0o700)

        def command(cmd, **values):
            return call(control, {'op': 'm5', 'cmd': cmd, **values})

        self.assertTrue(command('configure', exports=str(root / 'exports'))['enabled'])
        self.assertTrue(command('barrier')['idle'])
        with tempfile.TemporaryDirectory() as external:
            (root / 'outside').symlink_to(external)
            for target in (external, root / 'outside/subdir', root / 'data/exports'):
                self.assertFalse(command('configure', exports=str(target))['ok'])
        for cmd, args in (('observe', {'channel': 'fs'}),
                          ('tick', {'kind': 'fixture_missing'}), ('configure', {'cli_roots': {}, 'unknown': 1})):
            result = command(cmd, **args)
            self.assertFalse(result['ok'])
            self.assertIn('domain not implemented', result['error'])
        for trust in ('owner', 'external'):
            issued = command('session', cli='codex', trust=trust)
            self.assertTrue(issued['ok'])
            for path in ('/v1/views/inbox', '/v1/views/handoff/export'):
                self.assertEqual(self.http(base, path + '?project=fixture', token, session=issued['id'])[0], 403)
        self.assertFalse(command('session', cli='arbitrary', trust='owner')['ok'])
        facts = []
        for kind, state in [('task', 'running'), ('stop', 'paused'), ('handoff', 'done'), ('decision', 'open')]:
            status, ref = self.http(base, '/v1/content', token,
                                    payload={'media_type': 'text/plain', 'text': 'Synthetic ' + kind})
            self.assertEqual(status, 201)
            facts.append({'kind': kind, 'id': 'fixture-' + kind, 'state': state, 'ref': ref['path']})
        invalid = [facts[0], facts[-1] | {'id': 'bad', 'ref': 'missing.txt'}]
        self.assertFalse(command('seed', project='fixture', facts=invalid)['ok'])
        self.assertEqual(command('observe', channel='facts', project='fixture')['records']['items'], [])
        for _ in range(2):
            result = command('seed', project='fixture', facts=facts)
            self.assertTrue(result['ok'], result)
        status, other_handoff = self.http(base, '/v1/content', token,
                                           payload={'media_type': 'text/plain', 'text': 'Synthetic other handoff'})
        self.assertEqual(status, 201)
        self.assertNotEqual(other_handoff['path'], facts[2]['ref'])
        self.assertTrue(command('seed', project='other', facts=[
            fact | {'id': 'other-' + fact['id'],
                    'ref': other_handoff['path'] if fact['kind'] == 'handoff' else fact['ref']}
            for fact in facts])['ok'])
        before = command('observe', channel='facts', project='fixture')['records']
        self.assertEqual(before['items'], facts)
        self.assertTrue(before['version'])
        for suffix, kind in [('board', 'task'), ('stop', 'stop'), ('handoff', 'handoff'),
                             ('inbox', 'decision'), ('handoff/export', 'handoff')]:
            status, body = self.http(base, f'/v1/views/{suffix}?project=fixture', token)
            self.assertEqual(status, 200)
            if suffix == 'handoff/export':
                self.assertIn(facts[2]['ref'], body['markdown'])
                self.assertNotIn(other_handoff['path'], body['markdown'])
            else:
                self.assertIn(f'fixture-{kind}', body['markdown'])
            self.assertNotIn('other-fixture', body['markdown'])
        status, _ = self.http(base, '/v1/actions', token,
                              payload={'target': {'kind': 'core'}, 'action': 'rebuild_views',
                                       'arguments': {'project': 'fixture'}})
        self.assertEqual(status, 201)
        self.assertTrue((root / 'exports/inbox.md').exists())
        self.assertEqual(command('observe', channel='facts', project='fixture')['records'], before)
        issued = command('proof', decision_id='fixture-decision', answer='no')
        self.assertTrue(issued['ok'])
        answer = {'answer': 'no', 'proof': issued['proof']}
        self.assertEqual(self.http(base, '/v1/decisions/other-fixture-decision/answer', token, payload=answer)[0], 403)
        code, result = self.http(base, '/v1/decisions/fixture-decision/answer', token, payload=answer)
        self.assertEqual(code, 201)
        self.assertEqual(result['answered_via'], 'mac_signed')
