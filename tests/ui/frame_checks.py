"""Frame log wiring and gate verification for the windowed run (plan-part2 动0 + 动2). Never starts an App or a service.

Run explicitly: python3.12 tests/ui/frame_checks.py. Smoke runs it through tests/checks/test_ui_frame_checks.py.
"""
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import harness

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
METER = ROOT / 'mac/Sources/AnpaiShell/FrameMeter.swift'
LOG = HERE / 'results' / 'LAST-FRAMES.jsonl'
REQUIRED_FIELDS = frozenset({
    'kind', 'start_s', 'end_s', 'frames', 'refresh_ms',
    'max_ms', 'p95_ms', 'over_2x', 'hitch_ms_per_s', 'reduced_motion', 'ok',
})
VALID_KINDS = frozenset({'animation', 'stream', 'scroll'})
MAX_HITCH_MS_PER_S = 5.0


def verify_frame_log(path, expect_reduced=False):
    """Validate a FrameMeter JSONL file against the motion/streaming frame gate.

    Returns (ok: bool, issues: list[str], summary: dict).
    - Normal mode: requires non-empty JSONL covering animation, stream, and scroll;
      every segment must pass `ok == True`, `over_2x == 0`, `hitch_ms_per_s < 5.0`;
      stream and scroll segments must also satisfy `p95_ms <= 1.25 * refresh_ms`;
      concurrent animations (`during_stream == True`) must have `over_2x == 0`.
    - Reduced-motion control mode (`expect_reduced=True`): every segment must record
      `reduced_motion == True` and pass frame budgets, with zero displacement `animation` segments.
    """
    log_path = Path(path)
    issues = []
    if not log_path.is_file():
        return False, [f'missing frame log: {log_path}'], {'segments': 0, 'kinds': []}
    raw_lines = [line.strip() for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    if not raw_lines:
        return False, ['frame log is empty'], {'segments': 0, 'kinds': []}

    rows = []
    for idx, line in enumerate(raw_lines, start=1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            issues.append(f'line {idx}: invalid JSON ({exc})')
            continue
        if not isinstance(row, dict):
            issues.append(f'line {idx}: expected JSON object')
            continue
        missing = sorted(REQUIRED_FIELDS - set(row.keys()))
        if missing:
            issues.append(f'line {idx}: missing fields {", ".join(missing)}')
            continue
        kind = row['kind']
        if kind not in VALID_KINDS:
            issues.append(f'line {idx}: unknown kind {kind!r}')
            continue
        rows.append((idx, row))

    kinds = {row['kind'] for _, row in rows}
    max_frame_ms = 0.0
    max_hitch = 0.0
    total_over_2x = 0
    during_stream_animations = 0

    for idx, row in rows:
        kind = row['kind']
        refresh = float(row['refresh_ms'])
        p95 = float(row['p95_ms'])
        longest = float(row['max_ms'])
        over_2x = int(row['over_2x'])
        hitch = float(row['hitch_ms_per_s'])
        reduced = row['reduced_motion']
        max_frame_ms = max(max_frame_ms, longest)
        max_hitch = max(max_hitch, hitch)
        total_over_2x += over_2x

        if not isinstance(reduced, bool):
            issues.append(f'line {idx}: reduced_motion must be bool')
        elif expect_reduced and not reduced:
            issues.append(f'line {idx}: expected reduced_motion=True in reduced control log')
        elif not expect_reduced and reduced:
            issues.append(f'line {idx}: unexpected reduced_motion=True in normal log')

        if row['ok'] is not True:
            issues.append(f'line {idx} ({kind}): ok is not True')
        if over_2x != 0:
            issues.append(f'line {idx} ({kind}): over_2x={over_2x} (must be 0)')
        if hitch >= MAX_HITCH_MS_PER_S:
            issues.append(f'line {idx} ({kind}): hitch_ms_per_s={hitch} >= {MAX_HITCH_MS_PER_S}')
        if kind in ('stream', 'scroll') and p95 > 1.25 * refresh + 0.1:
            issues.append(f'line {idx} ({kind}): p95_ms={p95} > 1.25 * refresh_ms ({1.25 * refresh:.1f})')
        if kind == 'animation':
            if not isinstance(row.get('during_stream'), bool):
                issues.append(f'line {idx} (animation): missing boolean during_stream')
            elif row['during_stream']:
                during_stream_animations += 1
            if expect_reduced:
                issues.append(f'line {idx} (animation): unexpected animation segment under reduced motion')

    if not expect_reduced:
        missing_kinds = sorted(VALID_KINDS - kinds)
        if missing_kinds:
            issues.append(f'missing required segment kinds: {", ".join(missing_kinds)}')
    elif 'stream' not in kinds and 'scroll' not in kinds:
        issues.append('reduced-motion log must contain at least one stream or scroll segment')

    summary = {
        'segments': len(rows),
        'kinds': sorted(kinds),
        'max_ms': max_frame_ms,
        'max_hitch_ms_per_s': max_hitch,
        'total_over_2x': total_over_2x,
        'during_stream_animations': during_stream_animations,
    }
    return len(issues) == 0, issues, summary


def app_env(ambient):
    """The App's environment for a run started with `ambient` set around it."""
    with tempfile.TemporaryDirectory(prefix='afl-', dir='/private/tmp') as tmp, patch.dict(os.environ, ambient):
        service = harness.Service(tmp, '/unused/Anpai.app')
        try:
            return service.app_env()
        finally:
            service.close()


class FrameLogTests(unittest.TestCase):
    def test_the_windowed_run_turns_the_frame_meter_on(self):
        env = app_env({})
        self.assertEqual(env['ANPAI_TEST_MODE'], '1')
        self.assertEqual(env['ANPAI_FRAME_LOG'], str(LOG))
        self.assertTrue(Path(env['ANPAI_FRAME_LOG']).is_absolute())
        self.assertEqual(LOG.parent, harness.HERE / 'results')

    def test_ambient_settings_never_reach_the_app(self):
        env = app_env({'ANPAI_FRAME_LOG': '/elsewhere/frames.jsonl', 'ANPAI_UITEST': '1'})
        self.assertEqual(env['ANPAI_FRAME_LOG'], str(LOG))
        self.assertNotIn('ANPAI_UITEST', env)
        with patch.dict(os.environ, {'ANPAI_FRAME_LOG': '/elsewhere/frames.jsonl', 'SAFE_KEY': 'ok'}, clear=True):
            self.assertEqual(harness.clean_env(), {'SAFE_KEY': 'ok'})

    def test_the_meter_reads_exactly_the_names_the_run_gives(self):
        source = METER.read_text(encoding='utf-8')
        names = set(re.findall(r'"(ANPAI_[A-Z_]+)"', source))
        self.assertEqual(names, {'ANPAI_TEST_MODE', 'ANPAI_FRAME_LOG'})
        self.assertIn('environment["ANPAI_TEST_MODE"] == "1"', source)
        self.assertLessEqual(names, set(app_env({})))

    def test_the_log_stays_out_of_commits(self):
        rules = (HERE / '.gitignore').read_text(encoding='utf-8').split()
        self.assertIn('/results/*', rules)
        self.assertNotIn('!/results/' + LOG.name, rules)


class FrameGateTests(unittest.TestCase):
    def _write_log(self, rows):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.jsonl', dir='/private/tmp', delete=False, encoding='utf-8')
        try:
            for row in rows:
                tmp.write(json.dumps(row, sort_keys=True) + '\n')
        finally:
            tmp.close()
        path = Path(tmp.name)
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def _row(self, kind='stream', *, refresh=8.3, p95=8.5, max_ms=9.0, over_2x=0,
             hitch=0.0, reduced=False, ok=True, during_stream=None):
        row = {
            'kind': kind, 'start_s': 1.0, 'end_s': 2.0, 'frames': 120,
            'refresh_ms': refresh, 'max_ms': max_ms, 'p95_ms': p95,
            'over_2x': over_2x, 'hitch_ms_per_s': hitch, 'reduced_motion': reduced, 'ok': ok,
        }
        if kind == 'animation':
            row['during_stream'] = False if during_stream is None else during_stream
        return row

    def test_accepts_passing_120hz_and_60hz_logs_covering_all_three_kinds(self):
        for refresh, p95 in ((8.3, 8.6), (16.7, 17.5)):
            path = self._write_log([
                self._row('animation', refresh=refresh, p95=p95, max_ms=p95, during_stream=True),
                self._row('stream', refresh=refresh, p95=p95, max_ms=p95),
                self._row('scroll', refresh=refresh, p95=p95, max_ms=p95),
            ])
            ok, issues, summary = verify_frame_log(path)
            self.assertTrue(ok, issues)
            self.assertEqual(summary['kinds'], ['animation', 'scroll', 'stream'])
            self.assertEqual(summary['during_stream_animations'], 1)
            self.assertEqual(summary['total_over_2x'], 0)

    def test_rejects_round2_style_stream_hitches_and_over_2x_frames(self):
        path = self._write_log([
            self._row('animation', refresh=8.3, p95=23.4, max_ms=2733.7, over_2x=7, hitch=180.0, ok=False, during_stream=True),
            self._row('stream', refresh=8.3, p95=8.7, max_ms=4236.3, over_2x=139, hitch=42.5, ok=False),
            self._row('scroll', refresh=8.3, p95=8.5, max_ms=9.0, over_2x=0, hitch=0.0, ok=True),
        ])
        ok, issues, summary = verify_frame_log(path)
        self.assertFalse(ok)
        self.assertEqual(summary['total_over_2x'], 146)
        self.assertTrue(any('over_2x=139' in item for item in issues))
        self.assertTrue(any('hitch_ms_per_s=42.5' in item for item in issues))

    def test_rejects_high_hitch_ratio_or_high_stream_p95_or_missing_kind(self):
        high_hitch = self._write_log([
            self._row('animation', hitch=5.1, ok=False),
            self._row('stream'),
            self._row('scroll'),
        ])
        ok, issues, _ = verify_frame_log(high_hitch)
        self.assertFalse(ok)
        self.assertTrue(any('hitch_ms_per_s' in item for item in issues))

        high_p95 = self._write_log([
            self._row('animation'),
            self._row('stream', refresh=8.3, p95=11.0, max_ms=12.0, ok=False),
            self._row('scroll'),
        ])
        ok, issues, _ = verify_frame_log(high_p95)
        self.assertFalse(ok)
        self.assertTrue(any('p95_ms=11.0' in item for item in issues))

        missing_scroll = self._write_log([
            self._row('animation'),
            self._row('stream'),
        ])
        ok, issues, _ = verify_frame_log(missing_scroll)
        self.assertFalse(ok)
        self.assertTrue(any('scroll' in item for item in issues))

    def test_reduced_motion_control_log_requires_flag_and_no_animations(self):
        good = self._write_log([
            self._row('stream', reduced=True),
            self._row('scroll', reduced=True),
        ])
        ok, issues, _ = verify_frame_log(good, expect_reduced=True)
        self.assertTrue(ok, issues)

        bad_animation = self._write_log([
            self._row('animation', reduced=True),
            self._row('stream', reduced=True),
        ])
        ok, issues, _ = verify_frame_log(bad_animation, expect_reduced=True)
        self.assertFalse(ok)
        self.assertTrue(any('unexpected animation' in item for item in issues))

        bad_flag = self._write_log([
            self._row('stream', reduced=False),
        ])
        ok, issues, _ = verify_frame_log(bad_flag, expect_reduced=True)
        self.assertFalse(ok)
        self.assertTrue(any('reduced_motion=True' in item for item in issues))

    def test_rejects_missing_or_empty_log(self):
        ok, issues, _ = verify_frame_log('/private/tmp/does-not-exist-anpai-frames.jsonl')
        self.assertFalse(ok)
        self.assertTrue(any('missing' in item for item in issues))
        empty = self._write_log([])
        ok, issues, _ = verify_frame_log(empty)
        self.assertFalse(ok)
        self.assertTrue(any('empty' in item for item in issues))


if __name__ == '__main__':
    unittest.main(verbosity=2)
