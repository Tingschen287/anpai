"""P21: approved shared-memory writes run through a batch journal. A crash mid-batch is verified and
never replayed; rollback restores the batch's own files and index rows and nothing else."""
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
import uuid

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend.registry import LOCAL
from core.identity import ProofAuthority
from core.memory import KINDS
from core.memory.batch import TEMP_PREFIX, AFTER_WRITE, BatchError, area, target
from core.store import StoreError
from core.store.memory_batch import MemoryBatches, entry_id
from core.testing import m5_memory
from core.testing.m5_control import M5Control

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'api'))
from test_p20_preview import cache, snapshot as source_snapshot  # noqa: E402
from test_service import request  # noqa: E402

CONTROL, OTHER = ('M5-STABLE-CONTROL-ITEM\n', 'M5-OTHER-BATCH\n')
FAULT = AFTER_WRITE
MEMORY_PROPOSE = ('core', None, 'memory_propose')
MEMORY_ROLLBACK = ('core', None, 'memory_rollback')


def snapshot(root):
    """The acceptance driver's: `{relative: (type, mode, digest)}` over files, links and directories."""
    result = {}

    def visit(directory):
        for path in sorted(directory.iterdir()):
            mode = path.lstat().st_mode
            relative = path.relative_to(root).as_posix()
            if stat.S_ISLNK(mode):
                value = ('link', os.readlink(path))
            elif stat.S_ISDIR(mode):
                value = ('dir', None)
                visit(path)
            else:
                value = ('file', hashlib.sha256(path.read_bytes()).hexdigest())
            result[relative] = (value[0], stat.S_IMODE(mode), value[1])

    visit(root)
    return result


def single(rows):
    assert len(rows) == 1, rows
    return rows[0]


def approved(kind):
    """The bytes a shareable source file holds, which the writer copies verbatim under its kind name."""
    return f'---\nkind: {kind}\n---\nM5-SYNTHETIC-{kind}-ONLY\n'.encode()


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='p21-'))).resolve()
        self.data = self.root / 'data'
        self.shared = self.root / 'workspace/03.knowledge/memory'
        self.shared.mkdir(parents=True)
        self.source = self.root / 'source/claude-cache'
        self.markers = cache(self.source)
        self.original = source_snapshot(self.source)
        self.store = self.open_store()
        self.backend = self.open_backend()
        self.service = self.open_service()

    def open_store(self):
        store = ledger(self.data)
        self.addCleanup(store.close)
        store.register_principal(LOCAL, 'human', 'mac_signed')
        store.register_owner(LOCAL)
        return store

    def open_backend(self):
        backend = Backend(self.store, self.data, proofs=ProofAuthority(self.store, LOCAL, b'k' * 32),
                          m3_config={'plugin_dir': self.root / 'plugins'})
        self.addCleanup(backend.close)
        self.control = SimpleNamespace(backend=backend, root=self.root, commands={}, observers={}, idle_checks=[])
        m5_memory.install(self.control)
        return backend.start()

    def open_service(self):
        service = LocalService(self.data, self.backend, self.backend.events).start()
        self.addCleanup(service.close)
        return service

    def restart(self):
        """A graceful restart on the same ledger and shared area: recovery runs before any request."""
        self.service.close()
        self.backend.close()
        self.store.close()
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)
        self.backend = self.open_backend()  # the service is bound to this backend: open it first
        self.service = self.open_service()

    # product entrances -------------------------------------------------------------------
    def call(self, method, path, data=None, key=None, **options):
        headers = {'Idempotency-Key': key or uuid.uuid4().hex}
        return request(self.service, method, path, data, headers=headers)[:2]

    def action(self, name, arguments, key):
        body = {'target': {'kind': 'core'}, 'action': name, 'arguments': arguments}
        return self.call('POST', '/v1/actions', body, key=key)

    def content(self, action):
        return self.call('GET', '/v1/content/' + action['output_ref']['sha256'])[1]['text']

    def preview(self, suffix):
        status, action = self.action('memory_preview', {'path': str(self.source)}, 'preview-' + suffix)
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        return json.loads(self.content(action))

    def propose(self, document, kinds, key):
        items = [single([row for row in document['items'] if row['kind'] == kind]) for kind in kinds]
        status, action = self.action('memory_propose', {'preview_id': document['id'], 'items': [row['id'] for row in items]},
                                     'propose-' + key)
        self.assertEqual(status, 201)
        return action, items

    def answer(self, decision_id, answer='批准', key=None, *, relaxed=False):
        """Through the real proof path; `relaxed` exercises an already-allow trusted rule."""
        proof = self.backend.proofs.issue(b'p21', uuid.uuid4().hex, decision_id, answer)['proof']
        if not relaxed:
            return self.call('POST', f'/v1/decisions/{decision_id}/answer', {'answer': answer, 'proof': proof}, key=key)
        self.backend.action_gate.set_outcome(MEMORY_PROPOSE, 'allow')
        try:
            return self.call('POST', f'/v1/decisions/{decision_id}/answer', {'answer': answer, 'proof': proof}, key=key)
        finally:
            self.backend.action_gate.set_outcome(MEMORY_PROPOSE, 'decision')

    def approve(self, document, kinds, key):
        """Propose under the `decision` rule, then answer 批准 through the real proof and recheck."""
        action, items = self.propose(document, kinds, key)
        self.assertEqual((action['status'], action['decision_id'], action['shadow']),
                         ('awaiting_decision', action['decision_id'], True))
        status, _ = self.answer(action['decision_id'], key='answer-' + key)
        self.assertEqual(status, 201)
        self.settled()
        return single(self.observe('batches', decision_id=action['decision_id']))['id'], items

    def rollback(self, batch_id, key):
        status, action = self.action('memory_rollback', {'batch_id': batch_id}, key)
        if status == 201 and action['status'] == 'succeeded':
            return status, action, json.loads(self.content(action))
        return status, action, None

    # test control -------------------------------------------------------------------------
    def control_call(self, command, **values):
        return self.control.commands[command](self.root, **values)

    def observe(self, channel, **filters):
        return self.control.observers[channel](self.root, **filters)

    def settled(self):
        deadline = time.monotonic() + 5
        while not self.backend.memory_writer.idle():
            self.assertLess(time.monotonic(), deadline, 'the batch writer never went idle')
            time.sleep(.01)

    def entries(self):
        return {row['path']: row for row in MemoryBatches(self.store).index_entries()}

    def proposals(self):
        return [row for row in self.store.list_action_invocations()['items'] if row['action'] == 'memory_propose']

    def existing(self):
        for name, text in (('control.md', CONTROL), ('other-batch.md', OTHER)):
            path = self.shared / name
            path.write_text(text)
            path.chmod(0o600)
        self.control_call('index_existing', paths=[str(self.shared / 'control.md'), str(self.shared / 'other-batch.md')])

    # tests ---------------------------------------------------------------------------------
    def test_fault_hits_after_the_first_file_and_restart_never_replays(self):
        self.existing()
        before, original = snapshot(self.shared), self.entries()
        document = self.preview('fault')
        self.control_call('fault', name=FAULT, hits=1)
        batch, items = self.approve(document, ('preference', 'correction'), 'fault')
        self.assertEqual(self.observe('faults', name=FAULT), [{'hits': 1}])
        first, second = (self.shared / f'{kind}.md' for kind in ('preference', 'correction'))
        self.assertEqual((first.read_bytes(), second.exists()), (approved('preference'), False))
        record = single(self.observe('batches', id=batch))
        # The fault lands between the replace and its journal entry: the file is on disk with the
        # approved bytes while the journal still says pending and the index has no row for it.
        self.assertEqual((record['state'], record['auto_replays'], [(row['state'], row['on_disk'], row['matches']) for row in record['items']]),
                         ('writing', 0, [('pending', True, True), ('pending', False, False)]))
        self.assertTrue(self.backend.memory_writer.idle(), 'a batch left writing is not work in progress')
        self.assertEqual(self.entries(), original, 'an unjournaled file must not be readable through the index')
        self.assertEqual(self.observe('migration_excluded'), [])
        self.assertEqual(source_snapshot(self.source), self.original)

        self.restart()
        record = single(self.observe('batches', id=batch))
        self.assertEqual((record['state'], record['auto_replays']), ('unknown', 0))
        self.assertEqual([(row['state'], row['on_disk'], row['matches']) for row in record['items']],
                         [('pending', True, True), ('pending', False, False)])
        self.assertEqual((first.read_bytes(), second.exists()), (approved('preference'), False), 'restart replayed')
        self.assertEqual((self.entries(), self.observe('migration_excluded')), (original, []))
        self.assertTrue(self.backend.memory_writer.idle())
        for refused in ('approved', 'writing'):
            self.assertNotIn(refused, [row['state'] for row in self.observe('batches')])

        status, action, report = self.rollback(batch, 'fault-rollback')
        self.assertEqual((status, action['status'], action['executed'], action['shadow']), (201, 'succeeded', True, False))
        self.assertEqual((report['was'], report['state'], [row['action'] for row in report['items']], report['temp_removed']),
                         ('unknown', 'rolled_back', ['removed', 'absent'], []))
        record = single(self.observe('batches', id=batch))
        self.assertEqual((record['state'], record['detail']), ('rolled_back', report['items']))
        self.assertEqual((snapshot(self.shared), self.entries()), (before, original))
        body = {'target': {'kind': 'core'}, 'action': 'memory_rollback', 'arguments': {'batch_id': batch}}
        self.assertEqual(self.call('POST', '/v1/actions', body, key='again')[1]['error']['code'], 'CONFLICT')

    def test_rollback_removes_the_temporary_files_a_crash_left_behind(self):
        before = snapshot(self.shared)
        document = self.preview('temp')
        self.control_call('fault', name=FAULT, hits=1)
        batch, _ = self.approve(document, ('preference', 'correction'), 'temp')
        unverified = self.shared / f'{TEMP_PREFIX}{batch}-2'
        unverified.write_bytes(b'unverified file')
        self.restart()
        status, _, _ = self.rollback(batch, 'unverified-rollback')
        self.assertEqual(status, 409)
        self.assertEqual(unverified.read_bytes(), b'unverified file')
        unverified.unlink()  # test-owned file; inspection would otherwise be required
        leftover = self.shared / f'{TEMP_PREFIX}{batch}-1'
        os.link(self.shared / 'preference.md', leftover)  # crash left the verified temporary link
        status, _, report = self.rollback(batch, 'temp-rollback')
        self.assertEqual(status, 201)
        self.assertEqual(report['temp_removed'], [leftover.name])
        self.assertEqual((snapshot(self.shared), self.entries()), (before, {}))
        self.assertEqual(list(self.shared.iterdir()), [])

    def test_handled_failure_keeps_its_detail_and_rolls_back_without_a_restart(self):
        def disk_full(name):
            raise OSError(errno.ENOSPC, 'synthetic disk full')
        self.existing()
        before, original = snapshot(self.shared), self.entries()
        document = self.preview('full')
        self.backend.memory_checkpoint = disk_full
        batch, _ = self.approve(document, ('preference', 'correction'), 'full')
        record = single(self.observe('batches', id=batch))
        self.assertEqual((record['state'], record['detail']), ('failed', {'error': '[Errno 28] synthetic disk full'}))
        self.assertEqual([(row['on_disk'], row['matches']) for row in record['items']], [(True, True), (False, False)])
        self.assertEqual(self.entries(), original, 'nothing was journaled before the failure')
        status, _, report = self.rollback(batch, 'full-rollback')
        self.assertEqual(status, 201)
        self.assertEqual([row['action'] for row in report['items']], ['removed', 'absent'])
        self.assertEqual((snapshot(self.shared), self.entries()), (before, original))

    def test_successful_batch_rolls_back_only_its_own_files_and_rows(self):
        self.existing()
        before, original = snapshot(self.shared), self.entries()
        document = self.preview('success')
        batch, items = self.approve(document, ('preference', 'correction'), 'success')
        record = single(self.observe('batches', id=batch))
        self.assertEqual((record['state'], [(row['state'], row['matches']) for row in record['items']]),
                         ('done', [('written', True), ('written', True)]))
        after = snapshot(self.shared)
        self.assertEqual(set(after) - set(before), {'preference.md', 'correction.md'})
        self.assertEqual({name: after[name] for name in before}, before, 'an existing entry changed')
        for item in items:
            row = self.entries()[item['path']]
            self.assertEqual((row['id'], row['sha256'], row['batch_id'], row['item_id'], row['preview_id'], row['kind']),
                             (entry_id(item['path']), item['content_ref']['sha256'], batch, item['id'], document['id'], item['kind']))
            self.assertEqual(self.call('GET', '/v1/content/' + row['sha256'])[1]['text'].encode(),
                             (self.shared.parent.parent / item['path']).read_bytes())
        self.assertEqual(self.entries()['03.knowledge/memory/other-batch.md'], original['03.knowledge/memory/other-batch.md'])
        self.assertEqual(self.observe('migration_excluded'), [])
        status, action, report = self.rollback(batch, 'success-rollback')
        self.assertEqual((status, action['status'], report['was'], [row['action'] for row in report['items']]),
                         (201, 'succeeded', 'done', ['removed', 'removed']))
        self.assertEqual((snapshot(self.shared), self.entries(), source_snapshot(self.source)), (before, original, self.original))
        self.assertEqual(self.observe('migration_excluded'), [])
        self.assertEqual(self.action('memory_rollback', {'batch_id': 'f' * 32}, 'missing')[1]['error']['code'], 'NOT_FOUND')

    def test_rollback_keeps_a_path_a_later_batch_owns_and_the_row_it_replaced(self):
        document = self.preview('later')
        first, _ = self.approve(document, ('preference',), 'first')
        action, _ = self.propose(document, ('preference',), 'collision')
        status, response = self.answer(action['decision_id'], key='collision', relaxed=True)
        self.assertEqual((status, response['error']['code']), (409, 'CONFLICT'))
        self.assertEqual(self.entries()['03.knowledge/memory/preference.md']['batch_id'], first)
        second, _ = self.approve(document, ('correction',), 'second')
        path = self.shared / 'correction.md'
        inode, written = path.stat().st_ino, path.read_bytes()
        status, _, report = self.rollback(first, 'first-rollback')
        self.assertEqual((status, [row['action'] for row in report['items']]), (201, ['removed']))
        self.assertEqual((path.stat().st_ino, path.read_bytes(), self.entries()['03.knowledge/memory/correction.md']['batch_id']),
                         (inode, written, second), 'the later batch\'s file or row was touched')
        status, _, report = self.rollback(second, 'second-rollback')
        self.assertEqual((status, [row['action'] for row in report['items']]), (201, ['removed']))
        self.assertFalse(path.exists())
        self.assertEqual(self.entries(), {})
        status, _, _ = self.rollback(first, 'first-again')
        self.assertEqual(status, 409)

    def test_propose_refuses_what_the_preview_did_not_offer_and_targets_that_changed(self):
        document = self.preview('refusals')
        offered = [row['id'] for row in document['items']]
        excluded = hashlib.sha256(approved('sensitive')).hexdigest()
        for items in ([excluded], ['0' * 64], [], [offered[0], '0' * 64], ['not-a-hash']):
            with self.subTest(items=items):
                status, body = self.action('memory_propose', {'preview_id': document['id'], 'items': items}, 'bad')
                self.assertEqual((status, body['error']['code']), (400, 'INVALID_REQUEST'))
        status, body = self.action('memory_propose', {'preview_id': 'f' * 64, 'items': offered[:1]}, 'gone')
        self.assertEqual((status, body['error']['code']), (404, 'NOT_FOUND'))  # no such preview body
        forged = json.dumps({'items': document['items'][:1], 'excluded': []},
                            ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        status, ref = self.call('POST', '/v1/content', {'text': forged, 'media_type': 'text/plain'})
        self.assertEqual(status, 201)
        status, body = self.action('memory_propose', {'preview_id': ref['sha256'], 'items': offered[:1]}, 'forged')
        self.assertEqual((status, body['error']['code']), (404, 'NOT_FOUND'))
        status, body = self.action('memory_propose', {'preview_id': document['id'], 'items': offered, 'extra': 1}, 'extra')
        self.assertEqual(status, 400)
        self.assertEqual((self.proposals(), self.store.list_decisions()), ([], []))
        (self.shared / 'preference.md').write_text('someone else\'s entry\n')
        status, body = self.action('memory_propose', {'preview_id': document['id'], 'items': offered}, 'clash')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        (self.shared / 'preference.md').unlink()
        (self.shared / 'preference.md').symlink_to(self.source / 'memory/preference.md')
        status, body = self.action('memory_propose', {'preview_id': document['id'], 'items': offered}, 'link')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        (self.shared / 'preference.md').unlink()
        knowledge = self.shared.parent
        shutil.rmtree(knowledge)
        (self.root / 'elsewhere').mkdir()
        knowledge.symlink_to(self.root / 'elsewhere', target_is_directory=True)
        status, body = self.action('memory_propose', {'preview_id': document['id'], 'items': offered}, 'area-link')
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual((self.proposals(), self.store.list_decisions(), list((self.root / 'elsewhere').iterdir())),
                         ([], [], []))
        knowledge.unlink()
        knowledge.mkdir()
        (knowledge / 'memory').mkdir()
        self.assertEqual(source_snapshot(self.source), self.original)

    def test_decision_bodies_say_what_will_be_written_without_action_names(self):
        from core.backend.memory_actions import MEMORY_PREVIEW
        self.backend.action_gate.set_outcome(MEMORY_PREVIEW, 'decision')
        status, preview_action = self.action('memory_preview', {'path': str(self.source)}, 'body-preview')
        self.assertEqual(status, 201)
        preview_context = self.store.get_decision(preview_action['decision_id'])['context']
        self.assertEqual(preview_context.splitlines(), [
            f'要读取 {self.source.name}，整理出要记住的内容', str(self.source),
            '批准后只生成预览。写进记忆还要你再批一次'])
        self.assertNotIn('memory_preview', preview_context)
        self.backend.action_gate.set_outcome(MEMORY_PREVIEW, 'allow')

        document = self.preview('body')
        action, items = self.propose(document, ('preference',), 'body-propose')
        context = self.store.get_decision(action['decision_id'])['context']
        self.assertEqual(context.splitlines(), ['要把 1 条内容写进共享记忆', items[0]['path']])
        self.assertNotIn('memory_propose', context)

    def test_two_long_paths_that_share_a_prefix_stay_told_apart(self):
        """评审：两个长路径只在末尾不同，卡上要能分清批准的是哪个目录。"""
        from core.backend.memory_actions import MEMORY_PREVIEW
        base = self.root / ('p' * 70)
        paths = [base / 'one', base / 'two']
        for path in paths:
            cache(path)
        self.backend.action_gate.set_outcome(MEMORY_PREVIEW, 'decision')
        contexts = []
        for index, path in enumerate(paths):
            status, action = self.action('memory_preview', {'path': str(path)}, f'long-{index}')
            self.assertEqual(status, 201)
            contexts.append(self.store.get_decision(action['decision_id'])['context'])
        self.assertNotEqual(contexts[0], contexts[1])
        for path, context in zip(paths, contexts):
            self.assertIn(str(path), context)

    def test_more_than_three_paths_list_three_and_count_the_rest(self):
        from core.memory.batch_actions import _propose_context
        rows = [{'path': f'03.knowledge/memory/{index}.md'} for index in range(4)]
        self.assertEqual(_propose_context(rows).splitlines(), [
            '要把 4 条内容写进共享记忆', '03.knowledge/memory/0.md', '03.knowledge/memory/1.md',
            '03.knowledge/memory/2.md', '还有 1 个'])

    def test_rule_decisions_bind_a_decision_and_other_rules_never_write(self):
        document = self.preview('rules')
        items = [row['id'] for row in document['items']][:1]
        self.backend.action_gate.set_outcome(MEMORY_PROPOSE, 'allow')
        status, body = self.action('memory_propose', {'preview_id': document['id'], 'items': items}, 'allow')
        self.assertEqual((status, body['error']['code']), (403, 'FORBIDDEN'))
        self.backend.action_gate.set_outcome(MEMORY_PROPOSE, 'deny')
        status, action = self.action('memory_propose', {'preview_id': document['id'], 'items': items}, 'deny')
        self.assertEqual((status, action['status'], action['shadow'], action['executed'], action['decision_id']),
                         (201, 'denied', True, False, None))
        self.backend.action_gate.set_outcome(MEMORY_PROPOSE, 'decision')
        action, _ = self.propose(document, ('preference',), 'decision')
        self.assertEqual((action['outcome'], action['effect']), ('decision', 'local'))
        self.assertEqual((self.observe('batches'), self.entries(), list(self.shared.iterdir())), ([], {}, []))
        status, answered = self.answer(action['decision_id'], '拒绝', 'reject')
        self.assertEqual((status, answered['answer']), (201, '拒绝'))
        self.assertEqual((self.observe('batches'), list(self.shared.iterdir())), ([], []))
        action, _ = self.propose(document, ('preference',), 'changed')
        (self.shared / 'preference.md').write_text('changed after the proposal\n')
        before = snapshot(self.shared)
        status, body = self.answer(action['decision_id'], key='changed', relaxed=True)
        self.assertEqual((status, body['error']['code']), (409, 'CONFLICT'))
        self.assertEqual((self.observe('batches'), snapshot(self.shared), self.store.get_decision(action['decision_id'])['state']),
                         ([], before, 'open'))
        self.backend.action_gate.set_outcome(MEMORY_ROLLBACK, 'decision')
        status, body = self.action('memory_rollback', {'batch_id': 'a' * 32}, 'rule')
        self.assertEqual((status, body['error']['code']), (403, 'FORBIDDEN'))

    def test_approval_under_the_decision_rule_rechecks_and_stages_once(self):
        """A signed approval satisfies the pending local rule and appends an allow recheck.

        The P15 recheck of local Decisions (`core.backend.gate`) is on this branch, so the
        answer is 201 and the batch completes; the owner authorised this expectation on 11-26."""
        document = self.preview('gap')
        action, _ = self.propose(document, ('preference',), 'gap')
        proof = self.backend.proofs.issue(b'p21', uuid.uuid4().hex, action['decision_id'], '批准')['proof']
        body = {'answer': '批准', 'proof': proof}
        path = f"/v1/decisions/{action['decision_id']}/answer"
        status, _ = self.call('POST', path, body, key='gap')
        self.assertEqual(status, 201)
        self.settled()
        batch = single(self.observe('batches', decision_id=action['decision_id']))
        self.assertEqual(batch['state'], 'done')
        checks = self.store.get_action_invocation(action['id'])['checks']
        self.assertEqual([(row['outcome'], row['decision_proof']) for row in checks],
                         [('decision', None), ('allow', 'approval')])
        self.assertEqual(self.call('POST', path, body, key='gap')[0], 201)
        self.assertEqual(len(self.observe('batches')), 1)

    def test_without_an_approved_decision_no_batch_exists_and_nothing_is_written(self):
        """P21 on its own: a pending Decision stages nothing, the writer has nothing to apply, and the
        journal's own entry point refuses a Decision nobody answered."""
        from core.memory.batch_actions import _selection, _targets
        document = self.preview('unanswered')
        action, _ = self.propose(document, ('preference',), 'unanswered')
        self.backend.memory_writer.wake()
        self.settled()
        self.assertEqual((self.observe('batches'), self.entries(), list(self.shared.iterdir())), ([], {}, []))
        arguments = self.store.get_action_invocation(action['id'])['arguments']  # the view masks the preview id
        items = _targets(self.backend, _selection(self.backend, arguments))
        with self.assertRaises(StoreError) as refused:
            MemoryBatches(self.store).stage(uuid.uuid4().hex, decision_id=action['decision_id'],
                                            preview_id=arguments['preview_id'], principal=LOCAL, items=items)
        self.assertEqual(refused.exception.code, 'HUMAN_PROOF_REQUIRED')
        status, _ = self.answer(action['decision_id'], '拒绝', 'unanswered-reject')
        self.assertEqual((status, self.store.get_action_invocation(action['id'])['status']), (201, 'denied'))
        self.backend.memory_writer.wake()
        self.settled()
        self.assertEqual((self.observe('batches'), list(self.shared.iterdir())), ([], []))

    def test_index_existing_registers_shared_files_through_the_product(self):
        paths = [self.shared / name for name in ('control.md', 'other-batch.md')]
        for path in paths:
            path.write_text(CONTROL)
        (self.shared / 'linked.md').symlink_to(paths[0])
        (self.shared / 'folder').mkdir()
        for bad in ([], 'control.md', [str(self.shared / 'linked.md')], [str(self.shared / 'folder')], [str(self.source)],
                    [str(self.root / 'outside.md')]):
            with self.subTest(paths=bad), self.assertRaises(ValueError):
                self.control_call('index_existing', paths=bad)
        self.assertEqual(self.entries(), {})
        (self.root / 'outside.md').write_text(CONTROL)
        self.assertEqual(self.control_call('index_existing', paths=[str(paths[0]), str(self.shared / 'other-batch.md')]),
                         {'registered': ['03.knowledge/memory/control.md', '03.knowledge/memory/other-batch.md']})
        rows = self.entries()
        digest = hashlib.sha256(CONTROL.encode()).hexdigest()
        for name in ('control.md', 'other-batch.md'):
            path = f'03.knowledge/memory/{name}'
            self.assertEqual((rows[path]['id'], rows[path]['sha256'], rows[path]['batch_id'], rows[path]['item_id'],
                              rows[path]['preview_id'], rows[path]['kind']), (entry_id(path), digest, None, None, None, 'existing'))
        self.assertEqual(self.call('GET', '/v1/content/' + digest)[1]['text'], CONTROL)
        self.assertEqual(self.observe('migration_excluded'), [])
        with self.assertRaises(ValueError):
            self.control_call('fault', name='not_a_memory_fault', hits=1)
        with self.assertRaises(ValueError):
            self.control_call('fault', name=FAULT, hits=0)
        self.assertEqual(self.observe('faults'), [])
        self.assertEqual(self.observe('faults', name=FAULT), [{'hits': 0}])

    def test_the_control_adapter_registers_once_per_control(self):
        control = M5Control(self.backend, None, self.data / 'run/test')
        self.assertEqual({'fault', 'index_existing'} <= set(control.commands), True)
        self.assertEqual({'faults', 'batches', 'migration_excluded'} <= set(control.observers), True)
        self.assertEqual('fault' in control.pending_commands or 'index_existing' in control.pending_commands, False)
        self.assertEqual(control.idle_checks[-1](), True)
        self.assertEqual(self.backend.memory_checkpoint, control.observers['faults'].__self__.reached)

    def test_paths_and_the_area_refuse_traversal(self):
        folder = self.shared
        for bad in ('../memory/x.md', '03.knowledge/memory/../x.md', '03.knowledge/memory', '/etc/passwd',
                    '03.knowledge/memory/sub/x.md', '03.knowledge/memory/', '03.knowledge/x.md', '03.knowledge/memory/..',
                    '03.knowledge/memory/x.md\\y'):
            with self.subTest(path=bad), self.assertRaises(BatchError):
                target(folder, bad)
        self.assertEqual(target(folder, '03.knowledge/memory/preference.md'), folder / 'preference.md')
        with self.assertRaises(BatchError):
            area('relative/workspace')
        link = self.root / 'link'
        os.symlink(self.root / 'workspace', link)
        with self.assertRaises(BatchError):
            area(link)


if __name__ == '__main__':
    unittest.main()
