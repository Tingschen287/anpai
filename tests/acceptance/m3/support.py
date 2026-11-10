"""Reuse the M2 HTTP/schema/WS client; use the isolated M3 service driver."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
os.environ['LC_ALL'] = 'C'
# M2 imports a module named driver. Keep those names out of this suite.
sys.path.insert(0, str(HERE.parent / 'm2'))
saved = sys.modules.pop('driver', None)
spec = importlib.util.spec_from_file_location('m3_m2_support', HERE.parent / 'm2/support.py')
m2 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m2)
sys.path.pop(0)
sys.modules.pop('driver', None)
if saved is not None:
    sys.modules['driver'] = saved
sys.path.insert(0, str(HERE))
import driver

uid = m2.uid
Stream = m2.Stream
WINDOW = '待 owner 试用: 12 窗口环节、19、20 共用 tests/ui 一轮一次窗口；见 OWNER-TRIAL.md'


class Case(m2.Case):
    def setUp(self):
        self.point = self._testMethodName.split('_')[1]
        if self.point in ('19', '20'):
            self.skipTest(WINDOW)
        tmp = tempfile.TemporaryDirectory(prefix='m3-', dir='/private/tmp' if sys.platform == 'darwin' else None)
        self.addCleanup(tmp.cleanup)
        self.cfg = driver.configure(tmp.name, self.point)
        self.root, self.timeout = Path(tmp.name), 60
        self.addCleanup(lambda: self.control('cleanup'))
        self.control('launch_service')
        self.base = self.cfg['base_url']
        self.token = Path(self.cfg['token_file']).read_text().strip()

    def m3(self, cmd, **values):
        return self.control('m3', cmd=cmd, **values)

    def unfinished(self, entry):
        self.fail('未实现入口: ' + entry)

    def events(self):
        values, after = [], None
        while True:
            page = self.http('GET', '/v1/events' + ('' if after is None else '?after=' + str(after)))
            values.extend(page['items'])
            after = page['next_after']
            if after is None:
                return values

    def post_event(self, key, text, source='S', idem=None):
        body = dict(source=source, sender_id='U', dedupe_key=key, raw_ref=self.content(text))
        return self.http('POST', '/v1/events', body, 201, key=idem), body

    def triage(self, result=None):
        self.m3('f2', action='triage', triage={'mode': 'fixed', 'result': result or
                {'category': 'note', 'urgency': 'normal', 'summary': 'synthetic'}})

    def bot(self, route='list'):
        body = dict(name='m3', avatar='M3', type='supervisor', mode='resident',
                    executors=[{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}],
                    studio='m3', brief='m3/brief.md', trust='owner',
                    listen={'version': 1, 'rules': [{'match': {'source': 'S'}, 'route': route}]})
        return self.http('POST', '/v1/bots', body, 201)

    def plugin(self, specs=None):
        self.m3('f1', action='install', plugins=specs or [{'id': 'synth'}])
        return self.m3('f1', action='discover')

    def enable(self, pid='synth'):
        info = self.http('GET', '/v1/plugins/' + pid)
        return self.http('PATCH', '/v1/plugins/' + pid, {'enabled': True, 'grants': info['permissions']},
                         200, {'If-Match': '"%d"' % info['revision']})

    def emit(self, key, text, rid=2000, pid='synth'):
        self.m3('f1', action='kick', id=pid, patch={'emits': [dict(id=rid, source='S', sender_id='U',
                                                               dedupe_key=key, raw_text=text)]})
        def receipt():
            found = next((r for r in self.m3('f1', action='audit', id=pid)['items']
                          if r['event'] in ('ok', 'err') and r['id'] == rid), None)
            state = self.m3('f1', action='status', id=pid)['status']['state']
            if found is None and state not in ('running', 'initializing'):
                self.fail('RPC event.emit 在回执前停止，状态=' + state)
            return found
        return self.wait(receipt, '插件回执')
