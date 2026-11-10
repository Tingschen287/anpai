"""Run all 20 points; write sanitized machine-readable numbered results and call ids."""
import argparse
import json
import os
from pathlib import Path
import tempfile
import unittest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--calls', type=Path, help='private persistent budget ledger; reuse across retries')
    parser.add_argument('--point', action='append', help='run only this two-digit point (repeatable)')
    args = parser.parse_args()
    results = {}

    class Result(unittest.TextTestResult):
        def record(self, test, status, reason=''):
            parent = getattr(test, 'test_case', test)
            point = parent._testMethodName.split('_')[1]
            entry = results.setdefault(point, {'status': status, 'reasons': []})
            if {'PASS': 0, 'SKIP': 1, 'FAIL': 2, 'ERROR': 3}[status] > {'PASS': 0, 'SKIP': 1, 'FAIL': 2, 'ERROR': 3}[entry['status']]:
                entry['status'] = status
            if reason and reason not in entry['reasons']:
                entry['reasons'].append(reason)

        def addSuccess(self, test):
            super().addSuccess(test)
            self.record(test, 'PASS')

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self.record(test, 'SKIP', reason)

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self.record(test, 'FAIL', str(err[1]))

        def addError(self, test, err):
            super().addError(test, err)
            self.record(test, 'ERROR', str(err[1]))

        def addSubTest(self, test, subtest, err):
            super().addSubTest(test, subtest, err)
            if err:
                self.record(subtest, 'FAIL', str(err[1]))

    with tempfile.TemporaryDirectory(prefix='m1-calls-') as tmp:
        ledger = args.calls or Path(tmp) / 'calls.jsonl'
        prior = sum(json.loads(s)['event'] == 'start' for s in ledger.read_text().splitlines()) if ledger.exists() else 0
        os.environ['ANPAI_M1_CALLS'] = str(ledger)
        suite = unittest.defaultTestLoader.discover(str(Path(__file__).parent), pattern='test_m1.py')
        if args.point:
            import test_m1
            suite = unittest.TestSuite(test_m1.M1Acceptance(name) for name in
                unittest.defaultTestLoader.getTestCaseNames(test_m1.M1Acceptance) if name.split('_')[1] in args.point)
        result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
        calls = [json.loads(s) for s in ledger.read_text().splitlines()] if ledger.exists() else []
        # Native session ids and observed model only. No fixture paths, PID, prompt or identity.
        public = [{k: v for k, v in r.items() if k in
                   ('event', 'call_id', 'point', 'session_id', 'model', 'observed_model', 'returncode',
                    'stream_sha256', 'snapshot_sha256')} for r in calls]
        args.output.write_text(json.dumps({'real': os.getenv('ANPAI_M1_REAL_CLAUDE') == '1',
            'tests_run': result.testsRun, 'results': dict(sorted(results.items())),
            'prior_calls': prior, 'real_calls': sum(r['event'] == 'start' for r in calls), 'calls': public}, ensure_ascii=False, indent=2) + '\n')
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
