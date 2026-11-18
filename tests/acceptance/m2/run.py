"""Run M2 points 01–20 and write numbered results. Does not start an App window."""
import argparse
import json
import os
from pathlib import Path
import unittest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--point', action='append', help='two-digit point, repeatable')
    args = parser.parse_args()
    results = {}
    rank = {'PASS': 0, 'SKIP': 1, 'FAIL': 2, 'ERROR': 3}

    class Result(unittest.TextTestResult):
        def record(self, test, status, reason=''):
            parent = getattr(test, 'test_case', test)
            point = parent._testMethodName.split('_')[1]
            entry = results.setdefault(point, {'status': status, 'reasons': []})
            if point == '18':
                entry['real_connectors'] = getattr(parent, 'real_connectors', {})
            if rank[status] > rank[entry['status']]:
                entry['status'] = status
            if reason and reason not in entry['reasons']:
                entry['reasons'].append(reason[:500])

        def addSuccess(self, test):
            super().addSuccess(test)
            self.record(test, 'PASS')

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self.record(test, 'SKIP', reason)

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self.record(test, 'FAIL', str(err[1]).splitlines()[0])

        def addError(self, test, err):
            super().addError(test, err)
            self.record(test, 'ERROR', str(err[1]).splitlines()[0])

        def addSubTest(self, test, subtest, err):
            super().addSubTest(test, subtest, err)
            if err:
                self.record(subtest, 'FAIL', str(err[1]).splitlines()[0])

    suite = unittest.defaultTestLoader.discover(str(Path(__file__).parent), pattern='test_m2.py')
    if args.point:
        import test_m2
        names = unittest.defaultTestLoader.getTestCaseNames(test_m2.M2Acceptance)
        suite = unittest.TestSuite(test_m2.M2Acceptance(name) for name in names if name.split('_')[1] in args.point)
    outcome = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    counts = {state: sum(item['status'] == state for item in results.values()) for state in rank}
    args.output.write_text(json.dumps({
        'real_acp': os.getenv('ANPAI_M2_REAL_ACP') == '1',
        'real_codex': os.getenv('ANPAI_M2_REAL_CODEX') == '1',
        'real_grok': os.getenv('ANPAI_M2_REAL_GROK') == '1',
        'tests_run': outcome.testsRun, 'counts': counts,
        'results': dict(sorted(results.items()))}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return 0 if outcome.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
