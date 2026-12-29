"""Read-only dispatch trials. Only the existing admission path can create a Run."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from core.dispatch import evaluate_hard_bans, load_hard_rules
from core.plugin_host.schema import RPC, valid
from core.store.metrics_ro import read_host_metrics
from .events import rows
from .redact import redact

_FILES = ('routing.json', 'owner-rules.json', 'project-rules.json', 'dispatch-config.json')
_MODEL_PART = r'[a-zA-Z0-9][a-zA-Z0-9_.:+@-]{0,63}'
_MODEL = re.compile(rf'{_MODEL_PART}(?:/{_MODEL_PART})?')
_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.:+@-]{0,127}')
_EFFORT = re.compile(rf'{_ID.pattern}|低|中|高|更高|最高')
_CANDIDATE_LIMIT = 128
_MAC_DEFAULTS = dict(mac_cpu_pct=80, mac_mem_pct=80, stale_after_s=30)


def mac_thresholds(raw=None):
    """Read optional admission thresholds from dispatch-config.json bytes."""
    try:
        routing = json.loads(raw).get('routing', {})
    except (AttributeError, TypeError, ValueError, RecursionError):
        return _MAC_DEFAULTS.copy()
    thresholds = _MAC_DEFAULTS.copy()
    if isinstance(routing, dict):
        for key in thresholds:
            value = routing.get(key)
            limit = math.inf if key == 'stale_after_s' else 100
            if type(value) in (int, float) and 0 < value <= limit and value != math.inf:
                thresholds[key] = value
    return thresholds


def mac_unavailable(metrics, thresholds):
    mac = (metrics or {}).get('mac')
    return (not mac or not mac['net_ok'] or mac['age_s'] > thresholds['stale_after_s']
            or mac['cpu_pct'] >= thresholds['mac_cpu_pct'] or mac['mem_pct'] >= thresholds['mac_mem_pct']
            or mac['slots_used'] >= mac['slots_max'])


def _source(config, deadline, *, thresholds=False):
    """Bind a plugin version to independent kernel reads of the same policy."""
    directory = config.get('policy_dir') or config.get('policy_path')
    repo = config.get('policy_repo')
    if directory and repo:
        raise ValueError
    if repo:
        subdir = config.get('policy_subdir', 'skills/dispatch')
        if (not Path(repo).is_absolute() or '\\' in subdir or
                any(p in ('', '.', '..') or p.startswith('-') for p in subdir.split('/'))):
            raise ValueError

        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args], stderr=subprocess.DEVNULL,
                env={'PATH': os.defpath, 'TMPDIR': os.getenv('TMPDIR', '/tmp'),
                     'GIT_CONFIG_NOSYSTEM': '1', 'GIT_NO_LAZY_FETCH': '1'},
                timeout=max(0.001, deadline - time.monotonic()))

        version = git('rev-parse', 'refs/heads/main').decode('ascii').strip()
        if not re.fullmatch('[0-9a-f]{40,64}', version):
            raise ValueError
        routing, owner = (git('cat-file', 'blob', f'{version}:{subdir}/{f}') for f in _FILES[:2])
        raw = None
        if thresholds:
            try:
                raw = git('cat-file', 'blob', f'{version}:{subdir}/dispatch-config.json')
            except (OSError, subprocess.SubprocessError):
                pass
        return version, load_hard_rules(owner, routing), mac_thresholds(raw)
    if not directory:
        return None, None, mac_thresholds()
    root = Path(directory)
    if not root.is_absolute():
        raise ValueError
    digest = hashlib.sha256()
    blobs = {}
    for name in _FILES:
        digest.update(name.encode() + b'\0')
        try:
            data = (root / name).read_bytes()
        except FileNotFoundError:
            digest.update(b'<absent>\0')
        except OSError:
            if name != 'dispatch-config.json':
                raise
            digest.update(b'<unreadable>\0')
        else:
            digest.update(hashlib.sha256(data).digest())
            blobs[name] = data
    return (digest.hexdigest(), load_hard_rules(blobs['owner-rules.json'], blobs.get('routing.json')),
            mac_thresholds(blobs.get('dispatch-config.json') if thresholds else None))


class Trial:
    def __init__(self, backend, config, role, pinned):
        self.backend, self.config, self.role, self.pinned = backend, config, role, pinned
        roles = config.get('advisory_roles', ['lookup'])
        self.active = (config.get('mode') == 'active' and isinstance(roles, (list, tuple))
                       and role in roles and not pinned)
        self.audit = dict(role=role if self.safe(role) else None, request_id=uuid.uuid4().hex, policy_version=None,
                          mode='active' if self.active else 'shadow', legacy_choice=None,
                          plugin_choice=None, unregistered_models=[], recommended_host=None,
                          actual_host=None, actual_choice=None, fallback_reason=None, rework_notice=None)
        self.ranked = {}
        self.gap = None
        self.snapshot = None
        self.metrics = None
        self.pause = False

    def discard(self, reason):
        self.audit.update(fallback_reason=reason, recommended_host=None, plugin_choice=None,
                          unregistered_models=[], rework_notice=None)
        self.audit.pop('model_notice', None)
        self.ranked.clear()
        self.pause = False
        self.gap = None

    def safe(self, value, pattern=_ID):
        return (isinstance(value, str) and bool(pattern.fullmatch(value))
                and redact(value, secrets=self.backend.redaction_values()) == value)

    def safe_model(self, value):
        return self.safe(value, _MODEL) and len(value) <= 128 and '..' not in value and ':/' not in value

    def safe_candidate(self, candidate):
        return (self.safe_model(candidate['model']) and self.safe(candidate['effort'], _EFFORT)
                and all(self.safe(candidate[key]) for key in ('bot_id', 'cli', 'role_type')))

    def ask(self, task_id, attempted):
        from .dispatching import _role_policy
        runtime = self.backend.m3
        deadline = time.monotonic() + min(.5, float(self.config.get('timeout_s', .5)))
        if not runtime.authorize('dispatch').enabled or not runtime.loop:
            self.discard('unauthorized_or_offline')
            return
        task = self.backend.store.get_task(task_id)
        self.revision, settings, bots = _role_policy(self.backend, task, self.role)
        self.versions = {k: v['version'] for k, v in bots.items()}
        candidates = [dict(bot_id=k, role_type=v['definition']['type'],
                           **{field: settings.executors[k][field] for field in ('cli', 'model', 'effort')})
                      for k, v in bots.items() if k in settings.executors]
        if (not all(self.safe_candidate(c) for c in candidates)
                or not all(self.safe(v) for v in [self.role, *attempted])
                or self.pinned and self.pinned not in self.versions):
            self.discard('invalid_candidate')
            return
        if len(candidates) > _CANDIDATE_LIMIT:
            # Preserve roster order (bot rowid), keeping a pinned bot in the request.
            if self.pinned:
                candidates.sort(key=lambda candidate: candidate['bot_id'] != self.pinned)
            candidates = candidates[:_CANDIDATE_LIMIT]
            self.audit['candidates_truncated'] = True
        candidate_ids = {candidate['bot_id'] for candidate in candidates}
        project = (task.get('graph_ref') or {}).get('project')
        if not project or not self.safe(project):
            project = None
        rounds = rows(self.backend.store, "SELECT COUNT(DISTINCT run_watermark) AS n FROM reviews "
                      "WHERE task_id=? AND verdict='rework'", task_id)[0]['n']
        self.version, _, _ = _source(self.config, deadline)
        self.access_revision = self.backend.store.get_plugin_access('dispatch')['revision']
        self.metrics = read_host_metrics(self.config.get('metrics_db'), timeout=max(0, deadline - time.monotonic()))
        params = dict(request_id=self.audit['request_id'], role=self.role, project_key=project,
                      rework_rounds=min(rounds, 1000),
                      at_utc=datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
                      mode='fallback' if attempted else 'review' if self.role == 'review' else 'normal',
                      candidates=candidates, attempted=attempted, review_author=None,
                      pinned_executor=dict(bot_id=self.pinned, host=None) if self.pinned else None,
                      host_metrics=self.metrics)
        remaining = deadline - time.monotonic() - .005
        if remaining <= 0:
            raise TimeoutError
        future = asyncio.run_coroutine_threadsafe(
            runtime.host.advise_dispatch('dispatch', params, timeout=remaining), runtime.loop)
        try:
            result = future.result(timeout=max(0, deadline - time.monotonic()))
        except TimeoutError:
            future.cancel()
            raise
        if time.monotonic() > deadline:
            raise TimeoutError
        if (not valid(RPC['$defs']['DispatchAdviseResult'], result)
                or result['request_id'] != params['request_id']):
            self.discard('invalid_result')
            return
        version = result['policy_version']
        if (not self.safe(version) or version == 'unverified' or
                self.version and version != self.version):
            self.discard('policy_version')
            return
        self.audit['policy_version'] = version
        ranked = {r['bot_id']: r for r in result['ranked']}
        if len(ranked) != len(result['ranked']) or any(
                k not in candidate_ids or k in attempted or self.pinned and k != self.pinned
                or any(r[f] != settings.executors[k][f] for f in ('model', 'effort'))
                for k, r in ranked.items()):
            self.discard('invalid_candidate')
            return
        gaps = [g['model'] for g in result['unregistered_models'] if self.safe_model(g['model'])]
        self.ranked = ranked
        first = next(iter(ranked), None)
        self.audit.update(plugin_choice=first, recommended_host=ranked[first]['recommended_host'] if first else None,
                          unregistered_models=gaps, rework_notice=f'累计 {rounds} 轮返工，请复核' if result['rework_notice'] else None)
        if gaps:
            self.gap = f'派工推荐了未登记模型 {gaps[0]}，请先登记对应员工'
            self.audit['model_notice'] = self.gap
        self.pause = result['decision'] == 'pause' and bool(ranked or not gaps)

    def verify(self, revision, bots):
        from .dispatching import DispatchBlocked
        try:
            version, self.snapshot, _ = _source(self.config, time.monotonic() + .2)
        except Exception:
            raise DispatchBlocked('selection', 'HARD_RULES_UNAVAILABLE', '无法核实当前硬禁令。',
                                  '请检查派工策略来源。') from None
        if not self.audit['policy_version'] or self.audit['fallback_reason']:
            return
        if (not self.backend.m3.authorize('dispatch').enabled or
                self.backend.store.get_plugin_access('dispatch')['revision'] != self.access_revision):
            self.discard('revoked')
        elif revision != self.revision or self.versions != {k: v['version'] for k, v in bots.items()}:
            self.discard('stale_candidates')
        elif version != self.version:
            self.discard('policy_version')

    def check(self, name, model, *, final=False):
        from .dispatching import DispatchBlocked
        try:
            rules = self.snapshot
            if final:
                needs_mac_gate = self.active and not self.pause and bool(self.ranked or self.gap)
                version, rules, thresholds = _source(self.config, time.monotonic() + .2,
                                                     thresholds=needs_mac_gate)
            if rules:
                decision = evaluate_hard_bans(rules, role=self.role, executor_name=name, model=model,
                                              at=datetime.now(timezone.utc), match_registered_model=True,
                                              unscoped=bool(self.pinned or self.role == 'fallback'))
                if not decision.allowed:
                    raise DispatchBlocked('selection', 'HARD_BAN', '执行者或模型命中硬禁令。', '请更换执行者。')
                if final and self.active and self.ranked and version != self.version:
                    raise ValueError
        except DispatchBlocked:
            raise
        except Exception:
            raise DispatchBlocked('selection', 'HARD_RULES_UNAVAILABLE', '无法核实当前硬禁令。',
                                  '请检查派工策略来源。') from None
        if not final or not self.active:
            return
        if self.pause:
            raise DispatchBlocked('selection', 'POLICY_PAUSE', '派工策略建议暂停。', '请核对策略与本机状态。')
        # Phase one always records actual_host='mac'. The plugin checks its target
        # host, so a laptop recommendation still needs the kernel's Mac gate.
        if (self.gap or self.ranked) and mac_unavailable(self.metrics, thresholds):
            raise DispatchBlocked('admission', 'MAC_UNAVAILABLE', 'Mac 指标缺失、负载过高或槽位已满。',
                                  '请确认 Mac 空闲后再派工。')

    def selected(self, run):
        name = run['executor']
        self.audit['run_id'] = run['id']
        if self.safe_model(run['model']):
            self.audit['actual_model'] = run['model']
        if self.safe(name):
            self.audit['actual_choice'] = name
            self.audit['legacy_choice'] = self.audit['legacy_choice'] or name
        self.audit['actual_host'] = 'mac'
        if self.active and name in self.ranked:
            self.audit['recommended_host'] = self.ranked[name]['recommended_host']
        if self.audit['recommended_host'] == 'laptop':
            self.audit['host_notice'] = '原建议用笔记本，实际在 Mac 执行'


@contextmanager
def trial(backend, task_id, role, *, pinned=None, previous=None):
    config = backend.m3.config.get('dispatch_policy') or {}
    if config.get('enabled') is not True:
        yield None
        return
    if previous:
        role = backend.dispatch_ledger.role(previous) or role
    item = Trial(backend, config, role, pinned)
    try:
        attempted = [r['executor'] for r in rows(backend.store, 'SELECT executor FROM runs WHERE task_id=?',
                                                 task_id)] if previous else []
        item.ask(task_id() if callable(task_id) else task_id, attempted)
    except TimeoutError:
        item.discard('timeout')
    except Exception as exc:
        item.discard({'RPC deadline exceeded': 'timeout', 'advisory circuit open': 'circuit_open',
                      'permission denied': 'revoked'}.get(str(exc), 'unavailable'))
    try:
        yield item
    except Exception:
        item.audit.update(actual_host=None, actual_choice=None)
        item.audit.pop('host_notice', None)
        item.audit.pop('run_id', None)
        item.audit.pop('actual_model', None)
        raise
    finally:
        try:
            backend.store.execute_idempotent('@anpai-dispatch', 'INTERNAL', '/dispatch/advisory',
                item.audit['request_id'], item.audit, lambda: (200, item.audit))
        except Exception:
            logging.getLogger(__name__).warning('Dispatch advisory receipt unavailable')
