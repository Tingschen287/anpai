"""Real quota commit crash, restart and replay checks for point 14."""
import json
import tempfile
from pathlib import Path


def check_quota_crashes(case, phases=('route', 'usage'), boundaries=('quota_before_commit', 'quota_committed')):
    case.__class__.quota_evidence = []
    for phase in phases:
        for boundary in boundaries:
            with case.subTest(quota_phase=phase, boundary=boundary):
                case.fresh_wake()
                case.recovery_config()
                case.bot('wake')
                body = dict(source='S', sender_id='U', dedupe_key='quota-crash', raw_ref=case.content('quota'))
                if phase == 'route':
                    _, saved = case.crash_receipt(body, 'quota-crash', boundary)
                else:
                    case.m3('wake', action='hold')
                    event = case.http('POST', '/v1/events', body, 201, key='quota-crash')
                    case.wait(lambda: case.observe()['external_inputs'], '额度崩溃前轮次已启动')
                    case.control('fault', scenario='exit_at_' + boundary)
                    case.m3('wake', action='release')
                    path = case.root / 'data/run/test/m3/boundary.json'
                    case.wait(lambda: path.exists() and json.loads(path.read_text())['boundary'] == boundary,
                              '用量额度提交崩溃')
                    saved = json.loads((path.parent / 'durable-snapshot.json').read_text())
                    case.control('launch_service')
                # Before replay, committed counters/usage records cannot disappear.
                case.assert_durable(saved)
                rows = case.http('GET', '/v1/limits')['items']
                for old in saved['tables']['limits']:
                    identity = ('scope', 'key', 'metric', 'period', 'timezone', 'window_start')
                    actual = next(r for r in rows if all(r[k] == old[k] for k in identity))
                    case.assertGreaterEqual(actual['used'], old['used'], '产品缺陷: 崩溃重启额度少扣')
                event = next(e for e in case.events() if e['dedupe_key'] == body['dedupe_key'])
                case.assertEqual(event['received_at'], case.cfg['point14_clock'])
                try:
                    case.wait(lambda: case.http('GET', '/v1/action-invocations?event_id=' + event['id'])['items'],
                              '额度崩溃后恢复草稿')
                except AssertionError as error:
                    evidence = dict(phase=phase, boundary=boundary, event=next(e for e in case.events() if e['id'] == event['id']),
                        limits=case.http('GET', '/v1/limits')['items'], observed=case.observe(),
                        receipts=case.sql("SELECT path,key,response FROM idempotency WHERE principal='@anpai-quota';"),
                        turns=case.sql('SELECT id,state,session_id FROM session_turns;'), durable=saved)
                    with tempfile.NamedTemporaryFile(prefix='s-m3-quota-failure-', suffix='.json', dir='/tmp', delete=False) as file:
                        path = Path(file.name)
                    path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
                    raise AssertionError(str(error) + '; evidence=' + str(path)) from error
                rows = case.http('GET', '/v1/limits')['items']
                expected = {('source', 'wakeups'): 1, ('bot', 'tokens'): 5, ('bot', 'runs'): 1,
                            ('global', 'tokens'): 5, ('global', 'runs'): 1, ('global', 'wakeups'): 1,
                            ('thread', 'turns'): 1, ('thread', 'hops'): 1}
                for (scope, metric), used in expected.items():
                    case.assertEqual(sum(r['used'] for r in rows if r['scope'] == scope and r['metric'] == metric),
                                     used, '产品缺陷: 崩溃重启额度少扣/重扣 ' + scope + '/' + metric)
                operations = case.sql("SELECT * FROM event_operations WHERE kind='usage';")
                case.assertEqual(len(operations), 1, '产品缺陷: 用量操作未恰好落账一次')
                before = case.http('GET', '/v1/action-invocations')['items']
                for _ in range(3):
                    case.assertEqual(case.http('POST', '/v1/events', body, 201)['id'], event['id'])
                case.control('wait_recovery_cycle')
                case.control('wait_recovery_cycle')
                case.assertEqual(case.http('GET', '/v1/limits')['items'], rows, '产品缺陷: 同一事件重投再次扣费')
                case.assertEqual(case.sql("SELECT * FROM event_operations WHERE kind='usage';"), operations)
                case.assertEqual(case.http('GET', '/v1/action-invocations')['items'], before)
                case.__class__.quota_evidence.append({'phase': phase, 'boundary': boundary,
                    'usage_operations': len(operations), 'replays': 3, 'quota_unchanged': True})
