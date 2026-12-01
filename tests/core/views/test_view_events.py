"""P09: indexes consume durable event facts without replaying file effects."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.backend.events import ledger
from core.intake import Intake
from core.intake.content import ContentFiles
from core.testing.m5_view_indexes import install
from core.store import StoreError
from core.views.index_events import capture, flush, references


class IndexEventsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp).resolve()
        self.data = self.root / 'data'
        self.out = self.root / 'exports'
        self.out.mkdir()
        self.store = ledger(self.data)
        self.addCleanup(lambda: self.store.close())
        self.store.register_principal('local', 'human', 'mac_signed')
        self.files = ContentFiles(self.data)
        self.backend = SimpleNamespace(store=self.store, intake=SimpleNamespace(files=self.files),
                                       views_exports=self.out)
        for name in ('scorecard.md', 'INDEX.md', 'playbooks.md'):
            (self.out / name).write_text('BASELINE ' + name + '\n', encoding='utf-8')

    def reopen(self):
        self.store.close()
        self.store = ledger(self.data)
        self.backend.store = self.store

    def content(self, text):
        ref = self.files.save(text)
        self.store.put_content(ref['sha256'], ref['path'], 'local')
        return ref

    def event(self, identifier, kind, record=None):
        original = self.content('source-' + identifier)
        if record is None:
            record = identifier + ' [ref](' + original['path'] + ')'
        raw = self.content(json.dumps({'kind': kind, 'record': record}))
        event = self.store.record_event(identifier, 'fixture', 'fixture', raw, identifier, 'external')
        return event, original, record

    def snapshot(self):
        return {path.name: path.read_bytes() for path in self.out.iterdir()}

    def test_each_event_changes_only_its_index_and_replays_do_nothing(self):
        cases = (('scorecard.changed', 'scorecard.md'), ('project.index.changed', 'INDEX.md'),
                 ('playbook.changed', 'playbooks.md'))
        for number, (kind, name) in enumerate(cases):
            event, ref, record = self.event('event-' + str(number), kind)
            before = self.snapshot()
            self.assertTrue(capture(self.backend, event))
            with patch('core.views.index_events.os.replace', wraps=os.replace) as replace:
                self.assertEqual(flush(self.store), 1)
                self.assertEqual(replace.call_count, 1)
                self.assertFalse(capture(self.backend, event))
                self.assertEqual(flush(self.store), 0)
                self.assertEqual(replace.call_count, 1)
            after = self.snapshot()
            self.assertEqual({key for key in after if before[key] != after[key]}, {name})
            self.assertEqual(after[name].decode().count(record), 1)
            self.assertEqual(references(self.store, event['id']), [{'path': ref['path'], 'record': record}])
            self.assertEqual(self.files.read(ref), 'source-' + event['id'])
        unrelated, _, _ = self.event('unrelated', 'unrelated', 'negative')
        before = self.snapshot()
        self.assertFalse(capture(self.backend, unrelated))
        self.reopen()
        with patch('core.views.index_events.os.replace', wraps=os.replace) as replace:
            self.assertEqual(flush(self.store), 0)
            self.assertEqual(replace.call_count, 0)
        self.assertEqual(self.snapshot(), before)

    def test_multiple_facts_and_concurrent_drains_keep_order_and_records(self):
        records = []
        for identifier in ('one', 'two'):
            event, _, record = self.event(identifier, 'scorecard.changed')
            self.assertTrue(capture(self.backend, event))
            records.append(record)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(lambda _: flush(self.store), range(2))), 2)
        text = (self.out / 'scorecard.md').read_text()
        self.assertEqual([text.count(record) for record in records], [1, 1])
        self.assertLess(text.index(records[0]), text.index(records[1]))

    def test_recover_after_replace_before_commit_does_not_write_again(self):
        event, _, record = self.event('crash', 'playbook.changed')
        capture(self.backend, event)
        real_replace = os.replace
        def crash_after_replace(*args, **kwargs):
            real_replace(*args, **kwargs)
            raise RuntimeError('simulated interruption')
        with patch('core.views.index_events.os.replace', side_effect=crash_after_replace):
            with self.assertRaises(RuntimeError):
                flush(self.store)
        self.assertIn(record, (self.out / 'playbooks.md').read_text())
        self.reopen()
        with patch('core.views.index_events.os.replace', wraps=os.replace) as replace:
            self.assertEqual(flush(self.store), 1)
            self.assertEqual(replace.call_count, 0)
        self.assertEqual(flush(self.store), 0)

    def test_transaction_rollback_does_not_leave_pending_work(self):
        event, _, _ = self.event('rollback', 'scorecard.changed')
        before = self.snapshot()
        with self.assertRaises(RuntimeError):
            with self.store._write():
                capture(self.backend, event)
                raise RuntimeError('rollback')
        self.assertEqual(flush(self.store), 0)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_references_are_not_published(self):
        records = ('no reference', 'bad [ref](../escape)', 'bad [ref](https://example.invalid)',
                   'bad [ref](content/00/' + '0' * 64 + '.txt)',
                   'bad\n[ref](content/00/' + '0' * 64 + '.txt)')
        before = self.snapshot()
        for number, record in enumerate(records):
            event, _, _ = self.event('bad-' + str(number), 'project.index.changed', record)
            self.assertFalse(capture(self.backend, event))
        self.assertEqual(flush(self.store), 0)
        self.assertEqual(self.snapshot(), before)

    def test_real_intake_stages_inside_transaction_and_flushes_only_after_commit(self):
        intake = Intake(self.store, self.data)
        self.backend.intake = intake
        source = self.content('original source')
        record = 'real-intake [ref](' + source['path'] + ')'
        raw = json.dumps({'kind': 'scorecard.changed', 'record': record})
        baseline = self.snapshot()
        calls = []

        def receipt(event, inserted):
            calls.append(inserted)
            if inserted:
                self.assertTrue(self.store._conn.in_transaction)
                self.assertTrue(capture(self.backend, event))
                self.assertEqual(self.snapshot(), baseline)
                with self.assertRaises(StoreError) as refused:
                    flush(self.store)
                self.assertEqual(refused.exception.code, 'CONFLICT')

        fields = dict(source='fixture', sender_id='fixture', dedupe_key='intake',
                      raw_text=raw, principal='local', source_receipt=receipt)
        first = intake.receive(**fields)
        self.assertEqual(flush(self.store), 1)
        self.assertIn(record, (self.out / 'scorecard.md').read_text())
        before = self.snapshot()
        self.assertEqual(intake.receive(**fields)['id'], first['id'])
        self.assertEqual(calls, [True, False])
        self.assertEqual(flush(self.store), 0)
        self.assertEqual(self.snapshot(), before)

    def test_index_observation_reads_durable_facts_after_reopen(self):
        event, source, record = self.event('observe', 'playbook.changed')
        capture(self.backend, event)
        flush(self.store)
        self.reopen()
        control = SimpleNamespace(backend=self.backend, observers={})
        install(control)
        self.assertEqual(control.observers['index_refs'](self.root, event_id=event['id']),
                         [{'path': source['path'], 'record': record}])

    def test_malformed_and_duplicate_kind_fields_do_not_abort_other_events(self):
        samples = ('{"kind":[],"record":"x"}', '{"kind":{},"record":"x"}',
                   '{"kind":"unrelated","kind":"scorecard.changed","record":"x"}', 'not-json')
        for number, text in enumerate(samples):
            raw = self.content(text)
            event = self.store.record_event('malformed-' + str(number), 'fixture', 'fixture', raw,
                                            'malformed-' + str(number), 'external')
            self.assertFalse(capture(self.backend, event))
        self.assertEqual(flush(self.store), 0)

    def test_symlink_target_is_never_followed_or_replaced(self):
        outside = self.root / 'outside'
        outside.write_text('untouched')
        target = self.out / 'INDEX.md'
        target.unlink()
        target.symlink_to(outside)
        event, _, _ = self.event('link', 'project.index.changed')
        capture(self.backend, event)
        with self.assertRaises((OSError, ValueError)):
            flush(self.store)
        self.assertTrue(target.is_symlink())
        self.assertEqual(outside.read_text(), 'untouched')


if __name__ == '__main__':
    unittest.main()
