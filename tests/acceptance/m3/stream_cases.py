"""Point 17: real transport, public retention startup, read-only ledger oracle."""
from concurrent.futures import ThreadPoolExecutor
import json
import socket
import struct
import time

from support import Stream, m2


def encode(item):
    return json.dumps(item, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


class Projection:
    def __init__(self, case, snapshot):
        self.case, self.epoch = case, snapshot['epoch']
        self.cursor = snapshot['high_watermark']
        self.events = {e['id']: e for e in snapshot['objects']['events']}
        self.seen = []

    def apply(self, item):
        c = self.case
        m2.m1s.check(m2.m1s.WS_SCHEMA, item, m2.m1s.WS_SCHEMA)
        c.assertEqual(item['epoch'], self.epoch, '产品缺陷: 增量 epoch 错误')
        c.assertEqual(item['seq'], self.cursor + 1, '产品缺陷: 补拉/续订缺包或重复')
        self.cursor = item['seq']
        self.seen.append(item['seq'])
        if item['type'] == 'event.received':
            self.events[item['data']['id']] = item['data']

    def catchup(self):
        while True:
            page = self.case.http('GET', f'/v1/stream/events?after={self.cursor}&limit=2&epoch={self.epoch}')
            for item in page['items']:
                self.apply(item)
            if page['next_after'] is None:
                return
            self.case.assertTrue(page['items'], '产品缺陷: 分页未前进')
            self.case.assertEqual(page['next_after'], self.cursor)


def assert_projection(case, projection):
    """Compare every Event field and link; SQLite is an independent read-only oracle."""
    http = case.events()
    case.assertEqual(len(http), len({e['id'] for e in http}), '产品缺陷: HTTP 事件重复')
    case.assertEqual(projection.events, {e['id']: e for e in http},
                     '产品缺陷: WS 投影与 HTTP 全量不一致')
    ledger = case.sql('SELECT * FROM events ORDER BY rowid;')
    links = case.sql('SELECT event_id,bot_id,session_id,message_id,action_id,decision_id FROM event_links ORDER BY rowid;')
    for row in ledger:
        for field in ('raw_ref', 'triage', 'processing'):
            row[field] = json.loads(row[field]) if row[field] is not None else None
        if row['processing'] is None:
            del row['processing']
        own = [{k: v for k, v in link.items() if k != 'event_id' and v is not None}
               for link in links if link['event_id'] == row['id']]
        if own:
            row['links'] = own
    case.assertEqual(projection.events, {e['id']: e for e in ledger},
                     '产品缺陷: WS/HTTP 与只读账本不一致')
    case.assertEqual(len(projection.seen), len(set(projection.seen)))
    case.assertEqual(projection.cursor, case.http('GET', '/v1/snapshot')['high_watermark'])


def routed(case, event_id):
    return case.wait(lambda: next((e for e in case.events() if e['id'] == event_id
                     and e['processing']['stage'] == 'routed'), None), '事件路由提交')


def resume(case, projection, key):
    """Subscribe at the replay watermark, then require new live updates exactly once."""
    stream = Stream(case, {'epoch': projection.epoch, 'high_watermark': projection.cursor})
    try:
        event, _ = case.post_event(key, key)
        final = routed(case, event['id'])
        deadline = time.monotonic() + case.timeout
        while time.monotonic() < deadline:
            stream.sock.settimeout(max(.01, deadline - time.monotonic()))
            item = stream.event()
            projection.apply(item)
            if item['type'] == 'event.received' and item['data'] == final:
                break
        else:
            case.fail('产品缺陷: 续订未收到最终路由')
    finally:
        stream.sock.close()
    assert_projection(case, projection)


def slow_frames(case, stream, projection, expected):
    """Parse complete RFC6455 frames, including the interrupted JSON message prefix.

    4408 may interrupt a fragmented message, but must never split a frame. Only
    complete JSON messages advance the cursor; the interrupted message is replayed.
    """
    index, offset, frames, payload_bytes = 0, 0, 0, 0
    deadline = time.monotonic() + case.timeout
    while time.monotonic() < deadline:
        stream.sock.settimeout(max(.01, deadline - time.monotonic()))
        first, size = stream.exact(2)
        case.assertEqual(first & 0x70, 0, '产品缺陷: WS 保留位错误')
        case.assertFalse(size & 128, '产品缺陷: 服务端帧被掩码')
        size &= 127
        if size == 126:
            size = struct.unpack('!H', stream.exact(2))[0]
            case.assertGreaterEqual(size, 126)
        elif size == 127:
            size = struct.unpack('!Q', stream.exact(8))[0]
            case.assertGreaterEqual(size, 65536)
        case.assertLessEqual(size, 2**21, '产品缺陷: WS 帧长度损坏')
        body = stream.exact(size)  # EOF/timeout must fail, never swallowed.
        opcode = first & 15
        if opcode == 8:
            case.assertTrue(first & 128)
            case.assertGreaterEqual(len(body), 2)
            case.assertLessEqual(len(body), 125)
            case.assertEqual(struct.unpack('!H', body[:2])[0], 4408,
                             '产品缺陷: 慢消费者未收到 4408')
            case.assertGreater(frames, 0, '产品缺陷: 当前帧未完整送达')
            case.assertGreater(payload_bytes, 16384, '未真正读取大事件帧')
            return {'frames': frames, 'payload_bytes': payload_bytes,
                    'partial_message_bytes': offset, 'last_complete': projection.cursor, 'close': 4408}
        case.assertLess(index, len(expected))
        case.assertEqual(opcode, 1 if offset == 0 else 0, '产品缺陷: WS 分片次序损坏')
        wire = encode(expected[index])
        case.assertEqual(body, wire[offset:offset + size], '产品缺陷: 4408 前当前帧截断或正文损坏')
        offset += size
        frames += 1
        payload_bytes += size
        case.assertEqual(bool(first & 128), offset == len(wire), '产品缺陷: WS FIN/正文长度不符')
        if first & 128:
            projection.apply(expected[index])
            index, offset = index + 1, 0
    case.fail('产品缺陷: 慢消费者恢复读取后未在超时内关闭')


def slow_consumer(case):
    snapshot = case.http('GET', '/v1/snapshot')
    slow = Stream(case, snapshot)
    slow.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    port = slow.sock.getsockname()[1]
    case.m3('recovery', action='stream_probe')
    fast = Stream(case, snapshot)
    fast_projection, slow_projection = Projection(case, snapshot), Projection(case, snapshot)
    marker = 'healthy-after-backpressure'
    def read_fast():
        deadline = time.monotonic() + case.timeout
        while time.monotonic() < deadline:
            fast.sock.settimeout(max(.01, deadline - time.monotonic()))
            item = fast.event()
            fast_projection.apply(item)
            if (item['type'] == 'event.received' and item['data']['dedupe_key'] == marker
                    and item['data']['processing']['stage'] == 'routed'):
                return
        case.fail('产品缺陷: 健康订阅者受慢消费者影响')
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            healthy = pool.submit(read_fast)
            case.triage({'category': 'note', 'urgency': 'normal', 'summary': 'x' * 800000})
            for n in range(4):
                event, _ = case.post_event('slow-' + str(n), 'slow')
                routed(case, event['id'])
            observed = case.wait(lambda: next((x for x in case.m3('recovery', action='stream_probe')['timeouts']
                                               if x['port'] == port), None), '真实 WS 发送阻塞超时')
            case.assertGreaterEqual(observed['elapsed'], 1, '未达到真实 1 秒背压超时')
            case.triage()
            event, _ = case.post_event(marker, marker)
            routed(case, event['id'])
            healthy.result(timeout=case.timeout)  # Propagate every background reader error.
            assert_projection(case, fast_projection)
            all_packets = Projection(case, snapshot)
            # Read the HTTP stream without applying it to the slow client's cursor.
            expected = []
            after = snapshot['high_watermark']
            while True:
                page = case.http('GET', f'/v1/stream/events?after={after}&limit=2&epoch={snapshot["epoch"]}')
                for item in page['items']:
                    all_packets.apply(item)
                expected.extend(page['items'])
                if page['next_after'] is None:
                    break
                after = page['next_after']
            assert_projection(case, all_packets)
            try:
                evidence = slow_frames(case, slow, slow_projection, expected)
            except (AssertionError, OSError) as error:
                raise AssertionError('产品缺陷: 慢消费者完整帧/4408 验收失败: ' + str(error)) from error
            case.assertLess(slow_projection.cursor, all_packets.cursor, '没有制造待补拉的事件')
            slow_projection.catchup()
            case.assertEqual(slow_projection.seen, [p['seq'] for p in expected], '产品缺陷: 补拉不全或重复')
            assert_projection(case, slow_projection)
    finally:
        slow.sock.close()
        fast.sock.close()
    resume(case, slow_projection, 'slow-reconnected')
    return {'timeout': observed, **evidence, 'replayed_through': slow_projection.cursor,
            'healthy_through': fast_projection.cursor}


def retention(case):
    old = case.http('GET', '/v1/snapshot')
    path = case.root / 'config.json'
    cfg = json.loads(path.read_text())
    cfg['stream_max_events'] = 8
    path.write_text(json.dumps(cfg))
    case.control('restart_service')  # Public ANPAI_STREAM_MAX_EVENTS startup configuration.
    case.triage()
    for n in range(3):
        event, _ = case.post_event('retained-' + str(n), 'retained')
        routed(case, event['id'])
    fresh = case.http('GET', '/v1/snapshot')
    case.assertEqual(fresh['epoch'], old['epoch'], '产品缺陷: 留存裁剪改变 epoch')
    case.assertGreater(fresh['high_watermark'] - old['high_watermark'], 8)
    rows = case.sql('SELECT seq FROM stream_events ORDER BY seq;')
    case.assertEqual([r['seq'] for r in rows], list(range(fresh['high_watermark'] - 7, fresh['high_watermark'] + 1)))
    expired = case.http('GET', f'/v1/stream/events?after={old["high_watermark"]}&epoch={old["epoch"]}', expected=410)
    case.assertEqual(expired['error']['code'], 'CURSOR_EXPIRED', '产品缺陷: 旧游标未提示过期，须重取快照')
    rejected = Stream(case, old, expected=410)
    rejected.sock.close()
    projection = Projection(case, fresh)
    assert_projection(case, projection)
    case.m3('f2', action='pause', paused=True)
    event, _ = case.post_event('after-new-snapshot', 'new-snapshot')
    received = case.http('GET', f'/v1/stream/events?after={projection.cursor}&epoch={projection.epoch}')
    case.assertTrue(any(p['type'] == 'event.received' and p['data']['id'] == event['id'] for p in received['items']))
    case.m3('f2', action='pause', paused=False)
    routed(case, event['id'])
    projection.catchup()
    case.assertTrue(projection.seen, '重取快照后未应用真实增量')
    assert_projection(case, projection)
    resume(case, projection, 'retention-reconnected')
    case.control('restart_service')
    case.assertEqual(case.http('GET', '/v1/snapshot')['epoch'], old['epoch'])
    projection.catchup()
    assert_projection(case, projection)
    return {'epoch_unchanged': True, 'expired_after': old['high_watermark'],
            'retained_from': rows[0]['seq'], 'snapshot_high': fresh['high_watermark'],
            'replayed_through': projection.cursor, 'retained_count': len(rows),
            'http_expired': expired['error']['code'], 'ws_expired': 410}
