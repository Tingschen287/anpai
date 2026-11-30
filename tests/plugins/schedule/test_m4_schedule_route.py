"""Headless regression for the schedule plugin's production intake path."""
import http.client
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import unittest

from core.testing.control import call

from core.testing.safe_temp import test_directory


ROOT = Path(__file__).resolve().parents[3]
BEFORE = '2026-11-22T16:04:59Z'
DUE = '2026-11-22T16:05:00Z'


class ScheduleRouteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='s15-', dir=test_directory('/private/tmp' if sys.platform == 'darwin' else None))
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        home, workspace, self.data = (root / name for name in ('home', 'workspace', 'data'))
        home.mkdir()
        workspace.mkdir()
        config = root / 'test.json'
        config.write_text('{}', encoding='utf-8')
        env = {'HOME': str(home), 'PATH': os.environ.get('PATH', os.defpath),
               'ANPAI_TEST_MODE': '1', 'TZ': 'UTC'}
        if 'ANPAI_TEST_TMP_ROOT' in os.environ:
            env['ANPAI_TEST_TMP_ROOT'] = test_directory(None)
        process = subprocess.Popen([sys.executable, '-B', '-m', 'core.api',
                                    '--data-dir', str(self.data), '--workspace', str(workspace),
                                    '--test-config', str(config), '--port', '0'],
                                   cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(self.stop, process)
        self.assertTrue(select.select([process.stdout], [], [], 15)[0], 'test service startup timed out')
        address = json.loads(process.stdout.readline())
        self.host, self.port = address['host'], address['port']
        self.token = (self.data / 'run/token').read_text(encoding='utf-8').strip()

    def stop(self, process):
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(15)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()

    def hook(self, command, **fields):
        result = call(self.data / 'run/test/control.sock',
                      {'op': 'm4', 'cmd': command, **fields}, timeout=35)
        self.assertTrue(result['ok'], result.get('error'))
        return result

    def get_items(self, path):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            connection.request('GET', path, headers={'Authorization': 'Bearer ' + self.token})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            return json.loads(response.read())['items']
        finally:
            connection.close()

    def tick(self, instant):
        self.hook('clock', utc=instant, wake=False)
        self.assertTrue(self.hook('settle')['idle'])

    def exercise(self, route, **fixture_options):
        fixture = self.hook('setup', point='15', process_timezone='UTC', route=route,
                            **fixture_options)['fixture']
        self.tick(BEFORE)
        self.assertEqual(self.get_items('/v1/events'), [])
        self.tick(DUE)
        event, = self.get_items('/v1/events')
        self.assertEqual((event['source'], event['trust'], event['dedupe_key']),
                         ('schedule', 'external', f"{fixture['plan']}:{DUE}"))

        audit = self.hook('observe', name='dispatch')['observation']
        count = int(route == 'wake')
        self.assertEqual((len(audit['launches']), audit['limit_delta']), (count, count))
        self.assertEqual((audit['external_sends'], audit['plugin_direct_launches']), (0, 0))
        actions_path = '/v1/action-invocations?event_id=' + event['id']
        actions = self.get_items(actions_path)
        self.assertEqual(len(actions), count)
        if route == 'exhausted':
            self.assertEqual(event['processing']['status'], 'limited')
            buckets = self.get_items('/v1/limits')
            bucket, = [row for row in buckets if (row['scope'], row['key'], row['metric']) ==
                       ('source', 'schedule', 'wakeups')]
            self.assertEqual((bucket['maximum'], bucket['used']), (0, 0))
        else:
            self.assertEqual(event['route'], route)
        if route == 'wake':
            action, = actions
            self.assertEqual((action['shadow'], action['executed']), (True, False))
            usage = self.get_items('/v1/limits')
            self.assertEqual(sum(row['used'] for row in usage if row['scope'] == 'bot' and
                                 row['metric'] == 'runs'), 1)
            self.assertTrue(self.hook('step', name='redeliver')['accepted'])
            self.assertTrue(self.hook('settle')['idle'])
            self.assertEqual(self.get_items('/v1/events'), [event])
            self.assertEqual(self.get_items(actions_path), actions)
            self.assertEqual(self.get_items('/v1/limits'), usage)
            self.assertEqual(self.hook('observe', name='dispatch')['observation'], audit)
        return event, fixture['bot_id']

    def test_ignore(self):
        self.exercise('ignore')

    def test_list(self):
        event, bot_id = self.exercise('list')
        self.assertEqual(self.get_items(f'/v1/events?bot={bot_id}'), [event])

    def test_list_with_unmatched_sender(self):
        event, bot_id = self.exercise('list', listener_sender_id='other-schedule')
        self.assertEqual(event['processing']['reason'], 'NO_LISTENER')
        self.assertEqual(self.get_items(f'/v1/events?bot={bot_id}'), [])

    def test_wake_and_redelivery(self):
        self.exercise('wake')

    def test_exhausted(self):
        self.exercise('exhausted')
