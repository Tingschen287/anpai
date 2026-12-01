"""Graph read API against the actual controller, builtin plugin and loopback service."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend import graph_read
from core.testing.m4_graph_ready import control, write, write_project

from core.testing.safe_temp import test_directory


class GraphReadServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(dir=test_directory('/private/tmp'))
        cls.root = Path(cls.temp.name).resolve()
        cls.workspace = cls.root / 'workspace'
        cls.workspace.mkdir()
        cls.roots = {}
        for name in ('demo-project', 'other-project', 'cursor-project', 'dir-project', 'model-project'):
            root = cls.workspace / name
            write_project(root, name)
            if name == 'dir-project':
                graph_path = root / 'work-graph.yaml'
                graph = json.loads(graph_path.read_text())
                node = graph['nodes'][0]
                node['deliverables'] = ['2.code/folder']
                node['verification']['commands'] = ['test -s 2.code/folder/out.txt']
                node['verification']['evidence_paths'] = ['2.code/folder/out.txt', '4.eval/loops/build.md']
                graph_path.write_text(json.dumps(graph))
            control(root, 'init', '--actor', 'fixture-planner')
            if name != 'cursor-project':
                model = 'Fixture Model' if name == 'model-project' else 'fixture-model'
                control(root, 'start', 'build', '--actor', 'fixture-worker', '--model', model)
                write(root, '2.code/folder/out.txt' if name == 'dir-project' else '2.code/build.txt',
                      'Synthetic artifact\n')
                write(root, '4.eval/loops/build.md', 'Synthetic work completed\n')
                control(root, 'submit', 'build', '--actor', 'fixture-worker', '--summary', 'Fixture complete')
                if name == 'other-project':
                    report = '4.eval/reports/fixture-review.md'
                    write(root, report, 'Synthetic rework\n')
                    control(root, 'review', 'build', '--decision', 'rework', '--reviewer', 'fixture-reviewer',
                            '--route-class', 'balanced', '--model', 'fixture-model', '--report', report,
                            '--reason', 'Synthetic rework', '--blocker', 'Synthetic correction')
                    control(root, 'start', 'build', '--actor', 'fixture-worker', '--model', 'fixture-model')
                    write(root, '4.eval/loops/build.md', 'Synthetic second attempt\n')
                    control(root, 'submit', 'build', '--actor', 'fixture-worker', '--summary', 'Second attempt')
            cls.roots[name] = root
        cls.store = ledger(cls.root / 'data')
        cls.store.register_principal('local', 'human', 'mac_signed')
        cls.store.register_owner('local')
        cls.backend = Backend(cls.store, cls.root / 'data',
                              {'claude-code': SimpleNamespace(workspace=cls.workspace)})
        cls.backend.m3.start()
        plugin_dir = cls.root / 'data/plugins/graph'
        write(plugin_dir, 'projects.json', json.dumps({name: name for name in cls.roots}))
        cls.settings(True, ['panels.update'], 'enable')
        cls.service = LocalService(cls.root / 'data', backend=cls.backend,
                                   events=cls.backend.events).start()

    @classmethod
    def tearDownClass(cls):
        cls.service.close()
        cls.backend.close()
        cls.store.close()
        cls.temp.cleanup()

    @classmethod
    def settings(cls, enabled, grants, key):
        access = cls.store.get_plugin_access('graph')
        cls.backend.handle('patch_v1_plugins_id', {'id': 'graph'}, {},
                           {'enabled': enabled, 'grants': grants},
                           {'If-Match': f'"{access["revision"]}"', 'Idempotency-Key': key})

    def get(self, path, query=None, headers=None):
        connection = http.client.HTTPConnection(*self.service.address, timeout=30)
        try:
            auth = {'Authorization': 'Bearer ' + self.service.token}
            auth.update(headers or {})
            if query:
                path += '?' + urlencode(query)
            connection.request('GET', path, headers=auth)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def nodes(self, project):
        return f'/v1/plugins/graph/projects/{project}/nodes'

    def evidence(self, project='demo-project', node='build', attempt=1):
        return f'{self.nodes(project)}/{node}/attempts/{attempt}/evidence'

    def selected(self, project='demo-project', kind='artifacts', attempt=1):
        route = self.evidence(project, attempt=attempt)
        status, page = self.get(route)
        self.assertEqual(status, 200, page)
        item = next(x for x in page['items'] if x['kind'] == kind)
        return route, page, item

    def test_directory_paging_is_complete_and_controller_derived(self):
        route = '/v1/plugins/graph/projects'
        projects, cursor = [], None
        while True:
            status, page = self.get(route, {'limit': 1, **({'cursor': cursor} if cursor else {})})
            self.assertEqual(status, 200, page)
            projects.extend(item['id'] for item in page['items'])
            cursor = page['next_cursor']
            if cursor is None:
                break
        self.assertEqual(projects, sorted(self.roots))
        status, first = self.get(self.nodes('demo-project'), {'limit': 1})
        status2, second = self.get(self.nodes('demo-project'), {'limit': 1, 'cursor': first['next_cursor']})
        self.assertEqual((status, status2), (200, 200))
        direct = control(self.roots['demo-project'], 'read-node-directory')['nodes']
        keys = ('id', 'short_name', 'status', 'latest_attempt')
        expected = sorted(({key: x[key] for key in keys} for x in direct), key=lambda x: x['id'])
        self.assertEqual(first['items'] + second['items'], expected)
        self.assertIsNone(next(x for x in expected if x['id'] == 'followup')['latest_attempt'])
        self.assertEqual(first['version'], second['version'])
        self.assertEqual(self.get(self.nodes('other-project'), {'cursor': first['next_cursor']})[0], 400)
        self.assertEqual(self.get(route, {'limit': 51})[0], 400)
        self.assertEqual(self.get(route, {'root': '/private/tmp'})[0], 400)

    def test_verified_evidence_uses_submitted_hash_and_selection(self):
        route, page, item = self.selected()
        status, result = self.get(route + '/' + item['id'], {'version': page['version']})
        self.assertEqual(status, 200, result)
        digest = hashlib.sha256((self.roots['demo-project'] / item['path']).read_bytes()).hexdigest()
        direct = control(self.roots['demo-project'], 'read-node', 'build')
        submission = direct['node']['attempts'][0]['submissions'][0]
        manifest = json.loads((self.roots['demo-project'] / submission['manifest_path']).read_text())
        self.assertEqual(item['submitted_sha256'], manifest['artifacts'][0]['sha256'])
        self.assertEqual((result['project'], result['node'], result['attempt']), ('demo-project', 'build', 1))
        self.assertEqual((result['submitted_sha256'], result['current_sha256'], result['verified']),
                         (digest, digest, True))
        self.assertEqual(self.get(route + '/' + item['id'], {'version': 'f' * 64})[1]['error']['code'],
                         'GRAPH_SNAPSHOT_CHANGED')
        self.assertEqual(self.get(self.evidence('demo-project', attempt=2))[1]['error']['code'],
                         'EVIDENCE_NOT_FOUND')

    def test_rework_reads_previous_attempt_from_submission_snapshot(self):
        old_route = self.evidence('other-project')
        status, old_page = self.get(old_route)
        self.assertEqual(status, 200, old_page)
        old_item = next(item for item in old_page['items']
                        if item['path'] == '4.eval/loops/build.md')
        source = self.roots['other-project'] / old_item['path']
        self.assertNotEqual(hashlib.sha256(source.read_bytes()).hexdigest(),
                            old_item['submitted_sha256'])
        for route, page in ((old_route, old_page),
                            (self.evidence('other-project', attempt=2), None)):
            if page is None:
                status, page = self.get(route)
                self.assertEqual(status, 200, page)
            for item in page['items']:
                with self.subTest(attempt=page['attempt'], kind=item['kind']):
                    status, result = self.get(route + '/' + item['id'], {'version': page['version']})
                    self.assertEqual((status, result.get('verified')), (200, True), result)
                    self.assertEqual(result['current_sha256'], item['submitted_sha256'])

    def test_tampered_historical_snapshot_is_evidence_changed(self):
        route = self.evidence('other-project')
        root = self.roots['other-project']
        record = control(root, 'read-node', 'build')['node']['attempts'][0]
        manifest_path = record['submissions'][0]['manifest_path']
        manifest = json.loads((root / manifest_path).read_text())
        descriptor = manifest['evidence'][0]
        status, page = self.get(route)
        self.assertEqual(status, 200, page)
        item = next(item for item in page['items']
                    if item['path'] == descriptor['source_path'] and item['kind'] == 'evidence')
        target = root / descriptor['snapshot_path']
        original = target.read_bytes()
        try:
            target.write_bytes(b'Synthetic snapshot tampering\n')
            self.assertNotEqual(hashlib.sha256(target.read_bytes()).hexdigest(),
                                item['submitted_sha256'])
            status, result = self.get(route + '/' + item['id'], {'version': page['version']})
            self.assertEqual((status, result.get('error', {}).get('code')), (409, 'EVIDENCE_CHANGED'),
                             (item, descriptor, result))
        finally:
            target.write_bytes(original)

    def test_legitimate_model_name_with_spaces_is_not_binding_identity(self):
        root = self.roots['model-project']
        record = control(root, 'read-node', 'build')['node']['attempts'][0]
        self.assertIsNone(record['executor']['model'])
        manifest = json.loads((root / record['submissions'][0]['manifest_path']).read_text())
        self.assertEqual(manifest['executor']['model'], 'Fixture Model')
        route, page, item = self.selected('model-project')
        status, result = self.get(route + '/' + item['id'], {'version': page['version']})
        self.assertEqual((status, result.get('verified')), (200, True), result)

    def test_controller_snapshot_change_is_a_conflict_not_source_failure(self):
        reader = graph_read.Reader(self.backend, {})
        cases = (
            (b'{"ok":false,"error":"graph_changed_retry: work-graph.yaml changed during read; retry"}',
             409, 'GRAPH_SNAPSHOT_CHANGED'),
            (b'{"ok":false,"error":"graph_unreadable: work-graph.yaml cannot be read"}',
             503, 'GRAPH_SOURCE_UNAVAILABLE'),
        )
        for output, status, code in cases:
            with self.subTest(code=code), patch.object(graph_read.subprocess, 'run',
                    return_value=SimpleNamespace(returncode=1, stdout=output)):
                with self.assertRaises(graph_read.APIError) as raised:
                    reader.read(self.roots['demo-project'], 'read-project')
                self.assertEqual((raised.exception.status, raised.exception.code), (status, code))

    def test_controller_never_opens_outside_bound_root(self):
        """Count actual successful opens of outside files in the controller subprocess."""
        reader = graph_read.Reader(self.backend, {})
        run = subprocess.run
        opened = []
        swap = None
        outside_ids = set()
        tracer = '''
import os, runpy, sys
ids = set(map(tuple, %r))
real_open = os.open
def counted(*args, **kwargs):
    fd = real_open(*args, **kwargs)
    info = os.fstat(fd)
    if (info.st_dev, info.st_ino) in ids:
        os.write(2, b"outside-open\\n")
    return fd
os.open = counted
%s
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
'''
        def tracked(command, **kwargs):
            nonlocal swap
            if swap:
                swap()
                swap = None
            controller_index = command.index(str(reader.controller))
            vendor = Path(reader.controller).parent / 'vendor'
            setup = 'sys.path.insert(0, %r)' % str(vendor) if vendor.is_dir() else ''
            prefix = [sys.executable, '-I', '-B'] + (['-S'] if vendor.is_dir() else [])
            kwargs['stderr'] = subprocess.PIPE
            result = run([*prefix, '-c', tracer % (sorted(outside_ids), setup),
                          *command[controller_index:]], **kwargs)
            opened.extend(result.stderr.splitlines())
            return result

        def identities(root):
            return {(p.stat().st_dev, p.stat().st_ino) for p in root.rglob('*') if p.is_file()}

        # Missing Graph under a bound root must not make the child search its parent.
        parent = self.roots['demo-project']
        bound = parent / 'empty-bound-root'
        bound.mkdir()
        outside_ids = identities(parent)
        try:
            with patch.object(graph_read.subprocess, 'run', side_effect=tracked):
                reader.read(parent, 'read-project')
                self.assertGreater(opened.count(b'outside-open'), 0, 'tracer must see a known open')
                opened.clear()
                with self.assertRaises(graph_read.APIError) as rejected:
                    reader.read(bound, 'read-project')
            self.assertEqual(rejected.exception.code, 'GRAPH_SOURCE_UNAVAILABLE')
            missing_graph_opens = opened.count(b'outside-open')
        finally:
            bound.rmdir()

        # Swap the path after the parent has opened it, but before the child starts.
        outside = self.roots['other-project']
        outside_ids = identities(outside)
        held = parent.with_name(parent.name + '-held')
        def replace_root():
            parent.rename(held)
            parent.symlink_to(outside, target_is_directory=True)
        swap = replace_root
        opened.clear()
        try:
            with patch.object(graph_read.subprocess, 'run', side_effect=tracked):
                with self.assertRaises(graph_read.APIError) as rejected:
                    reader.read(parent, 'read-project')
                self.assertEqual(rejected.exception.code, 'GRAPH_SOURCE_UNAVAILABLE')
                after_open_swapped = opened.count(b'outside-open')
                opened.clear()
                # The next read begins with the link already in place and must reject it.
                with self.assertRaises(graph_read.APIError) as rejected:
                    reader.read(parent, 'read-project')
                self.assertEqual(rejected.exception.code, 'GRAPH_SOURCE_UNAVAILABLE')
                before_open_swapped = opened.count(b'outside-open')
        finally:
            if parent.is_symlink():
                parent.unlink()
                held.rename(parent)
        self.assertEqual((missing_graph_opens, after_open_swapped, before_open_swapped), (0, 0, 0),
                         'outside opens: missing Graph, swapped after open, swapped before open')

    def test_evidence_pages_cover_every_submitted_reference(self):
        route = self.evidence()
        status, whole = self.get(route)
        self.assertEqual(status, 200)
        collected, cursor = [], None
        while True:
            status, page = self.get(route, {'limit': 1, **({'cursor': cursor} if cursor else {})})
            self.assertEqual(status, 200)
            self.assertEqual(page['version'], whole['version'])
            collected.extend(page['items'])
            cursor = page['next_cursor']
            if cursor is None:
                break
        self.assertGreater(len(collected), 1)
        self.assertEqual(collected, whole['items'])

    def test_tampered_manifest_never_supplies_expected_hash(self):
        root = self.roots['demo-project']
        node = control(root, 'read-node', 'build')['node']
        relative = node['attempts'][0]['submissions'][0]['manifest_path']
        manifest = root / relative
        original = manifest.read_bytes()
        try:
            value = json.loads(original)
            value['project_id'] = 'other-project'
            manifest.write_text(json.dumps(value))
            status, result = self.get(self.evidence())
            self.assertEqual((status, result['error']['code']), (409, 'EVIDENCE_CHANGED'))
        finally:
            manifest.write_bytes(original)

    def test_missing_and_changed_are_not_verified(self):
        route, page, item = self.selected()
        target = self.roots['demo-project'] / item['path']
        old = target.read_bytes()
        try:
            target.unlink()
            status, result = self.get(route + '/' + item['id'], {'version': page['version']})
            self.assertEqual((status, result['error']['code']), (404, 'EVIDENCE_NOT_FOUND'))
            target.write_bytes(b'changed\n')
            status, result = self.get(route + '/' + item['id'], {'version': page['version']})
            self.assertEqual((status, result['error']['code']), (409, 'EVIDENCE_CHANGED'))
        finally:
            target.write_bytes(old)

    def test_binding_rejects_other_project_and_attempt(self):
        route, page, item = self.selected()
        other_route, other_page, other_item = self.selected('other-project')
        second = self.evidence('other-project', attempt=2)
        status, second_page = self.get(second)
        self.assertEqual(status, 200, second_page)
        second_item = next(x for x in second_page['items'] if x['kind'] == 'artifacts')
        self.assertEqual(item['submitted_sha256'], other_item['submitted_sha256'])
        self.assertEqual(other_item['submitted_sha256'], second_item['submitted_sha256'])
        for path, version, identifier in ((other_route, other_page['version'], item['id']),
                                           (second, second_page['version'], other_item['id'])):
            status, result = self.get(path + '/' + identifier, {'version': version})
            self.assertEqual((status, result['error']['code']), (409, 'GRAPH_BINDING_MISMATCH'))

    def test_escaped_or_symlinked_reference_never_opens_outside_content(self):
        route, page, item = self.selected()
        outside = self.root / 'outside.txt'
        outside.write_text('Synthetic outside content')
        target = self.roots['demo-project'] / item['path']
        original = target.read_bytes()
        real_open = os.open
        outside_stat = outside.stat()
        outside_opens = []
        def tracked(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (outside_stat.st_dev, outside_stat.st_ino):
                outside_opens.append(True)
            return fd
        real_manifest = graph_read.load_manifest
        def inject_path(path):
            def load(*args):
                manifest = real_manifest(*args)
                manifest['artifacts'][0]['source_path'] = path
                return manifest
            return load
        try:
            with patch('core.store.graph_read.os.open', side_effect=tracked):
                for path in ('../outside.txt', str(outside)):
                    with self.subTest(path=path), patch.object(graph_read, 'load_manifest', inject_path(path)):
                        status, result = self.get(route)
                        self.assertEqual((status, result['error']['code']), (403, 'EVIDENCE_OUTSIDE_PROJECT'))
                target.unlink()
                target.symlink_to(outside)
                status, result = self.get(route + '/' + item['id'], {'version': page['version']})
                self.assertEqual((status, result['error']['code']), (403, 'EVIDENCE_OUTSIDE_PROJECT'))
        finally:
            if target.is_symlink():
                target.unlink()
            target.write_bytes(original)
        self.assertEqual(outside_opens, [])

    def test_directory_evidence_and_missing_or_changed_member(self):
        route, page, item = self.selected('dir-project')
        self.assertEqual(item['type'], 'directory')
        self.assertEqual(self.get(route + '/' + item['id'], {'version': page['version']})[0], 200)
        member = self.roots['dir-project'] / '2.code/folder/out.txt'
        old = member.read_bytes()
        try:
            member.write_bytes(b'changed\n')
            status, result = self.get(route + '/' + item['id'], {'version': page['version']})
            self.assertEqual((status, result['error']['code']), (409, 'EVIDENCE_CHANGED'))
        finally:
            member.write_bytes(old)

    def test_permissions_and_stale_cursor(self):
        path = '/v1/plugins/graph/projects'
        self.assertEqual(self.get(path, headers={'Authorization': 'Bearer invalid'})[0], 401)
        self.assertEqual(self.get(path, headers={'X-Anpai-Session': ''})[0], 403)
        self.settings(True, [], 'revoke')
        try:
            self.assertEqual(self.get(path)[0], 403)
        finally:
            self.settings(True, ['panels.update'], 'restore')
        route = self.nodes('cursor-project')
        status, first = self.get(route, {'limit': 1})
        self.assertEqual(status, 200)
        control(self.roots['cursor-project'], 'start', 'build', '--actor', 'fixture-worker', '--model', 'fixture-model')
        status, result = self.get(route, {'limit': 1, 'cursor': first['next_cursor']})
        self.assertEqual((status, result['error']['code']), (410, 'CURSOR_EXPIRED'))

    def test_expired_cursor_after_collection_shrinks(self):
        first = graph_read.page([1, 2, 3], {'limit': '2'}, ['nodes', 'p'], 'a' * 64)
        with self.assertRaises(graph_read.APIError) as error:
            graph_read.page([1], {'cursor': first['next_cursor']}, ['nodes', 'p'], 'b' * 64)
        self.assertEqual((error.exception.status, error.exception.code), (410, 'CURSOR_EXPIRED'))


if __name__ == '__main__':
    unittest.main()
