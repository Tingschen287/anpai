"""PATCH /v1/plugins/schedule/plans/{id} through the real HTTP service."""
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from core.api import LocalService
from core.backend import Backend, ledger

from test_service import request


PLAN = {'id': 'moved', 'kind': 'daily', 'schedule': '5 0 * * *', 'timezone': 'Asia/Taipei'}
CHANGE = {'kind': 'daily', 'schedule': '20 0 * * *', 'timezone': 'Asia/Taipei'}
PATH = '/v1/plugins/schedule/plans/moved'


class ScheduleUpdateRouteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / 'data'
        self.store = ledger(self.data)
        self.addCleanup(lambda: self.store.close())
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.backend = Backend(self.store, self.data)
        self.backend.m3.schedule_override = datetime(2026, 11, 22, 15, 30, tzinfo=UTC)
        self.service = LocalService(self.data, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)
        self.addCleanup(self.backend.close)
        status, self.plan, _ = request(self.service, 'POST', '/v1/plugins/schedule/plans', PLAN)
        self.assertEqual((status, self.plan['revision'], self.plan['schedule']), (201, 1, '5 0 * * *'))

    def code(self, response):
        return response[0], response[1]['error']['code']

    def test_patch_route_replaces_under_revision_and_reads_back(self):
        status, updated, _ = request(self.service, 'PATCH', PATH, CHANGE)
        self.assertEqual(status, 200)
        self.assertEqual(updated, self.plan | {'schedule': '20 0 * * *', 'revision': 2})
        self.assertEqual(request(self.service, 'GET', PATH)[1], updated)
        self.assertEqual(request(self.service, 'GET', '/v1/plugins/schedule/plans')[1],
                         {'items': [updated], 'next_after': None})
        # Same key, body and If-Match replay the first receipt.
        self.assertEqual(request(self.service, 'PATCH', PATH, CHANGE)[:2], (200, updated))
        self.assertEqual(self.code(request(self.service, 'PATCH', PATH, CHANGE | {'schedule': '25 0 * * *'})),
                         (409, 'IDEMPOTENCY_CONFLICT'))
        fresh = {'Idempotency-Key': 'fresh-key'}
        self.assertEqual(self.code(request(self.service, 'PATCH', PATH, CHANGE, headers=fresh)), (409, 'CONFLICT'))
        self.assertEqual(request(self.service, 'GET', PATH)[1], updated)

    def test_patch_route_rejects_before_writing(self):
        original = request(self.service, 'GET', PATH)[1]
        cases = [
            (('PATCH', PATH, CHANGE, {'Idempotency-Key': 'a', 'If-Match': '1'}), (400, 'INVALID_REQUEST')),
            (('PATCH', PATH, CHANGE, {'Idempotency-Key': 'a', 'If-Match': '"0"'}), (400, 'INVALID_REQUEST')),
            (('PATCH', PATH, CHANGE, {'Idempotency-Key': 'a'}, True, ('If-Match',)), (400, 'INVALID_REQUEST')),
            (('PATCH', PATH, CHANGE, {'Idempotency-Key': 'a', 'X-Anpai-Session': 'fixture'}), (403, 'FORBIDDEN')),
            (('PATCH', PATH, CHANGE | {'id': 'moved'}, {'Idempotency-Key': 'a'}), (400, 'INVALID_REQUEST')),
            (('PATCH', PATH, CHANGE | {'schedule': '@daily'}, {'Idempotency-Key': 'a'}), (400, 'INVALID_REQUEST')),
            (('PATCH', PATH, CHANGE | {'timezone': 'utc'}, {'Idempotency-Key': 'a'}), (400, 'INVALID_REQUEST')),
            (('PATCH', PATH, {k: v for k, v in CHANGE.items() if k != 'kind'}, {'Idempotency-Key': 'a'}),
             (400, 'INVALID_REQUEST')),
            (('PATCH', '/v1/plugins/schedule/plans/missing', CHANGE, {'Idempotency-Key': 'a'}), (404, 'NOT_FOUND')),
            (('PATCH', '/v1/plugins/schedule/plans/bad:id', CHANGE, {'Idempotency-Key': 'a'}),
             (400, 'INVALID_REQUEST')),
            (('PATCH', PATH, CHANGE, None, False), (401, 'UNAUTHENTICATED')),
        ]
        for args, expected in cases:
            with self.subTest(args=args[:3]):
                self.assertEqual(self.code(request(self.service, *args)), expected)
        self.assertEqual(request(self.service, 'GET', PATH)[1], original)
        self.assertEqual(self.store.list_events()['items'], [])


if __name__ == '__main__':
    unittest.main()
