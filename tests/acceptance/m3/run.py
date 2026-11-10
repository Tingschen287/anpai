"""M3 01–20 headless acceptance; missing implementation is FAIL, never SKIP."""
import argparse
import json
import os
from pathlib import Path
import sys
import unittest

os.environ['LC_ALL'] = 'C'
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--markdown', type=Path)
    parser.add_argument('--point', action='append', choices=[f'{n:02}' for n in range(1, 21)])
    args = parser.parse_args()
    results = {}
    rank = {'PASS': 0, 'SKIP': 1, 'FAIL': 2}

    class Result(unittest.TextTestResult):
        def record(self, test, status, reason):
            parent = getattr(test, 'test_case', test)
            point = parent._testMethodName.split('_')[1]
            item = results.setdefault(point, {'status': status, 'reasons': []})
            if rank[status] > rank[item['status']]:
                item['status'] = status
            if status == 'PASS' and item['status'] == 'FAIL':
                return
            if status == 'FAIL':
                item['reasons'] = [r for r in item['reasons'] if r != '该编号全部自动断言通过']
                for label in ('产品缺陷: ', '未实现入口: '):
                    if label in reason:
                        reason = reason[reason.index(label):]
                        break
                if not reason.startswith(('产品缺陷: ', '未实现入口: ', '驱动异常: ')):
                    reason = '产品缺陷: ' + reason
                if hasattr(test, 'params'):
                    reason += ' [' + str(dict(test.params)) + ']'
            if reason not in item['reasons']:
                item['reasons'].append(reason[:1200])

        def addSuccess(self, test):
            super().addSuccess(test)
            self.record(test, 'PASS', '该编号全部自动断言通过')

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self.record(test, 'SKIP', reason)

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self.record(test, 'FAIL', str(err[1]).splitlines()[0])

        def addError(self, test, err):
            super().addFailure(test, err)
            self.record(test, 'FAIL', '驱动异常: ' + err[0].__name__ + '；详见本次 stderr')

        def addSubTest(self, test, subtest, err):
            super().addSubTest(test, subtest, err)
            if err:
                reason = (str(err[1]).splitlines()[0] if issubclass(err[0], AssertionError) else
                          '驱动异常: ' + err[0].__name__ + '；详见本次 stderr')
                self.record(subtest, 'FAIL', reason)

    import test_m3
    names = unittest.defaultTestLoader.getTestCaseNames(test_m3.M3Acceptance)
    suite = unittest.TestSuite(test_m3.M3Acceptance(n) for n in names
                               if not args.point or n.split('_')[1] in args.point)
    outcome = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    counts = {s: sum(x['status'] == s for x in results.values()) for s in rank}
    payload = {'tests_run': outcome.testsRun, 'counts': counts, 'results': dict(sorted(results.items())),
               'window_parts': {'12': {'status': 'SKIP', 'reason': '与 19/20 共用 tests/ui 一轮一次窗口；见 OWNER-TRIAL.md'}}}
    payload['stream_evidence'] = getattr(test_m3.M3Acceptance, 'stream_evidence', {})
    payload['quota_evidence'] = getattr(test_m3.M3Acceptance, 'quota_evidence', [])
    payload['recovery_evidence'] = getattr(test_m3.M3Acceptance, 'recovery_evidence', [])
    for point, item in sorted(results.items()):
        print(point + ' ' + item['status'] + ' ' + '；'.join(item['reasons']))
    print(f"M3: {counts['PASS']} PASS / {counts['FAIL']} FAIL / {counts['SKIP']} SKIP")
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')
    if args.markdown:
        lines = ['# M3 默认验收记录', '', f"{counts['PASS']} PASS / {counts['FAIL']} FAIL / {counts['SKIP']} SKIP。退出码 {0 if outcome.wasSuccessful() else 1}。",
                 '', '仅用隔离服务、fake 与合成离线输入。无窗口、无真实凭据、无外部网络；未运行 swift test。',
                 'FAIL 只记录已复现产品缺陷或经核对缺失的产品入口；驱动异常必须修复后重跑。部分断言通过不算整条通过。',
                 '', '| 编号 | 结果 | 理由 |', '|---|---|---|']
        for point, item in payload['results'].items():
            reason = '；'.join(item['reasons']).replace('|', '\\|').replace('\n', ' ')
            lines.append(f"| {point} | {item['status']} | {reason} |")
        lines += ['', '12 的窗口环节单独 SKIP；19、20 SKIP。见 [OWNER-TRIAL.md](OWNER-TRIAL.md)。', '',
                  Path(__file__).with_name('SCOPE.md').read_text(),
                  Path(__file__).with_name('REVIEW-R2.md').read_text(),
                  Path(__file__).with_name('FINDINGS.md').read_text(),
                  Path(__file__).with_name('VERIFICATION.md').read_text()]
        args.markdown.write_text('\n'.join(lines))
    return 0 if outcome.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
