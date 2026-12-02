"""workspace_requests reads receipts stored by the real workspace action entry."""
import json
import os
from pathlib import Path
import shutil
import select
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import uuid

from core.testing.control import call


class WorkspaceRequestTests(unittest.TestCase):
    def start_service(self, *, test_mode=True, data_name='data'):
        data = self.root / data_name
        (self.root / 'workspace').mkdir(exist_ok=True)
        args = [sys.executable, '-B', '-m', 'core.api', '--data-dir', str(data),
                '--workspace', str(self.root / 'workspace'), '--port', '0']
        env = {'HOME': str(self.root), 'PATH': '/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE': '1'}
        if test_mode:
            config = self.root / 'config.json'
            config.write_text(json.dumps({'m5': {'fixture_root': str(self.root)}}), encoding='utf-8')
            args += ['--test-config', str(config)]
            env['ANPAI_TEST_MODE'] = '1'
        self.process = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertTrue(select.select([self.process.stdout], [], [], 30)[0], 'service startup timed out')
        address = json.loads(self.process.stdout.readline())
        self.base = f"http://{address['host']}:{address['port']}"
        self.token = (data / 'run' / 'token').read_text().strip()
        self.control = data / 'run/test/control.sock'

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='w3-', dir='/tmp'))).resolve()
        self.process = None
        self.addCleanup(self.stop)
        self.start_service(test_mode=True)

    def stop(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate(timeout=5)
        self.process = None

    def http(self, method, path, body=None, key=None):
        headers = {'Authorization': 'Bearer ' + self.token}
        data = None if body is None else json.dumps(body).encode()
        if data is not None:
            headers['Content-Type'] = 'application/json'
            headers['Idempotency-Key'] = key or uuid.uuid4().hex
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as result:
                return result.status, json.load(result)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def action(self, name, path, key, **arguments):
        body = {'target': {'kind': 'plugin', 'plugin_id': 'workspace'}, 'action': name,
                'arguments': {'path': str(path), **arguments}}
        status, saved = self.http('POST', '/v1/plugins/workspace/actions/' + name, body, key)
        self.assertEqual(status, 201, saved)
        return saved

    def observe(self):
        result = call(self.control, {'op': 'm5', 'cmd': 'observe', 'channel': 'workspace_requests'})
        self.assertTrue(result['ok'], result)
        return result['records']

    def test_entry_receipts_distinguish_denial_conflict_and_reload(self):
        self.assertEqual(self.observe(), [])
        denied = self.root / 'denied'
        denied.mkdir(mode=0o500)
        self.addCleanup(denied.chmod, 0o700)
        conflict = self.root / 'conflict'
        conflict.write_text('synthetic conflict', encoding='utf-8')
        good = self.root / 'good'
        good.mkdir()
        fields = dict(studio='studio-fixture', brief='studio-fixture/brief.md', enabled=True)
        denied_action = self.action('initialize', denied, 'denied', **fields)
        conflict_action = self.action('initialize', conflict, 'conflict', **fields)
        good_action = self.action('initialize', good, 'good', **fields)
        replay = self.action('initialize', good, 'good', **fields)
        self.assertEqual(replay['id'], good_action['id'])
        disabled = self.root / 'disabled'
        disabled.mkdir()
        disabled_action = self.action('initialize', disabled, 'disabled',
                                      studio='studio-fixture', brief='studio-fixture/brief.md', enabled=False)
        mounted = self.root / 'mounted'
        shutil.copytree(good, mounted)
        (mounted / 'extra.tmp').write_text('unique synthetic issue', encoding='utf-8')
        mount_action = self.action('mount', mounted, 'mount')
        missing = self.root / 'missing'
        missing_mount = self.action('mount', missing, 'mount-missing')
        check_action = self.action('check', mounted, 'check-explicit')
        self.assertEqual(check_action['status'], 'succeeded')
        status, _health = self.http('GET', '/v1/workspace/check')
        self.assertEqual(status, 200)

        records = self.observe()
        self.assertEqual([(row['action'], row['path'], row['status']) for row in records], [
            ('initialize', str(denied), 'permission_denied'),
            ('initialize', str(conflict), 'path_conflict'),
            ('initialize', str(good), 'succeeded'),
            ('initialize', str(disabled), 'succeeded'),
            ('mount', str(mounted), 'succeeded'),
            ('mount', str(missing), 'path_not_found')])
        self.assertEqual(self.observe(), records)
        self.assertFalse(call(self.control, {'op': 'm5', 'cmd': 'observe', 'channel': 'workspace_requests',
                                             'unknown': '1'})['ok'])
        saved = {str(denied): denied_action, str(conflict): conflict_action, str(good): good_action,
                 str(disabled): disabled_action, str(mounted): mount_action, str(missing): missing_mount}
        for row in records:
            action = saved[row['path']]
            content_status, content = self.http('GET', '/v1/content/' + action['output_ref']['sha256'])
            self.assertEqual(content_status, 200)
            self.assertEqual(row['result'], json.loads(content['text']))
        self.assertEqual(records[-2]['result']['issues'], [{'code': 'root_extra', 'path': 'extra.tmp'}])
        self.assertFalse(os.access(denied, os.W_OK))
        self.assertTrue(conflict.is_file())

        self.stop()
        self.start_service(test_mode=True)
        self.assertEqual(self.observe(), records)

    def test_production_mode_exposes_no_control_socket(self):
        self.stop()
        self.start_service(test_mode=False, data_name='data-prod')
        self.assertFalse(self.control.exists())
        self.assertFalse((self.root / 'data-prod/run/test').exists())
        with self.assertRaises(FileNotFoundError):
            call(self.control, {'op': 'm5', 'cmd': 'observe', 'channel': 'workspace_requests'})

    def test_health_tick_uses_schedule_receipt_and_survives_replay(self):
        good = self.root / 'healthy'
        good.mkdir()
        self.action('initialize', good, 'setup-healthy', studio='studio-fixture',
                    brief='studio-fixture/brief.md', enabled=True)
        bad = self.root / 'unhealthy'
        shutil.copytree(good, bad)
        (bad / 'extra.tmp').write_text('synthetic issue', encoding='utf-8')
        self.action('mount', bad, 'setup-unhealthy')
        stamp = '2026-11-30T00:05:00Z'

        def command(cmd, **values):
            return call(self.control, {'op': 'm5', 'cmd': cmd, **values})

        def tick(key, path, utc=stamp):
            return command('tick', kind='workspace_health', event_key=key, utc=utc, path=str(path))

        def checks(**values):
            reply = command('observe', channel='workspace_checks', **values)
            self.assertTrue(reply['ok'], reply)
            return reply['records']

        self.assertTrue(tick('healthy-event', good)['ok'])
        healthy, = checks(path=str(good), event_key='healthy-event')
        self.assertTrue(healthy['passed'])
        self.assertIsNone(healthy['decision_id'])
        self.assertEqual(self.http('GET', '/v1/decisions')[1]['items'], [])
        self.assertTrue(tick('unhealthy-event', bad)['ok'])
        failed, = checks(path=str(bad), event_key='unhealthy-event')
        self.assertFalse(failed['passed'])
        self.assertEqual(failed['issues'], [{'code': 'root_extra', 'path': 'extra.tmp'}])
        decisions = self.http('GET', '/v1/decisions')[1]['items']
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]['id'], failed['decision_id'])
        (bad / 'extra.tmp').unlink()
        self.action('mount', good, 'reselect-healthy')
        requests_before = self.observe()
        self.assertTrue(tick('unhealthy-event', bad)['ok'])
        self.assertEqual(self.observe(), requests_before)
        self.assertEqual(checks(event_key='unhealthy-event'), [failed])
        self.assertEqual(self.http('GET', '/v1/decisions')[1]['items'], decisions)
        self.assertFalse(tick('unhealthy-event', good)['ok'])
        self.assertFalse(tick('unhealthy-event', bad, '2026-12-01T00:05:00Z')['ok'])
        self.assertFalse(tick('outside-event', self.root.parent)['ok'])
        link = self.root / 'escape'
        link.symlink_to(self.root.parent)
        self.assertFalse(tick('link-event', link)['ok'])
        self.stop()
        self.start_service(test_mode=True)
        self.assertTrue(tick('unhealthy-event', bad)['ok'])
        self.assertEqual(checks(event_key='unhealthy-event'), [failed])
        self.assertEqual(self.http('GET', '/v1/decisions')[1]['items'], decisions)

    def test_health_tick_without_selected_workspace_does_not_invent_a_check(self):
        reply = call(self.control, {'op': 'm5', 'cmd': 'tick', 'kind': 'workspace_health',
                                    'event_key': 'none', 'utc': '2026-11-30T00:05:00Z'})
        self.assertTrue(reply['ok'], reply)
        observed = call(self.control, {'op': 'm5', 'cmd': 'observe', 'channel': 'workspace_checks'})
        self.assertTrue(observed['ok'], observed)
        self.assertEqual(observed['records'], [])

    def test_terminal_invocation_without_output_ref_stays_visible(self):
        from core.testing.m5_workspace_requests import requests

        class FakeStore:
            def list_action_invocations(self, *, after=0, limit=50):
                return {'items': [{
                    'target': {'kind': 'plugin', 'plugin_id': 'workspace'},
                    'action': 'initialize',
                    'arguments': {'path': '/tmp/denied'},
                    'status': 'denied',
                    'output_ref': None,
                }], 'next_after': None}

        backend = type('Backend', (), {'store': FakeStore()})()
        self.assertEqual(requests(backend), [{
            'action': 'initialize', 'path': '/tmp/denied', 'status': 'denied', 'result': None,
        }])
