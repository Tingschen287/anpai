"""Write failure diagnostics. Only known UI labels and structured log metadata survive."""
import json
import os
from pathlib import Path
import re

AX_FIELDS = Path(__file__).with_name('ax-fields.json')
FIELDS = json.loads(AX_FIELDS.read_text(encoding='utf-8'))
IDENTIFIER_PATTERN = '|'.join(FIELDS['identifier_patterns'])
IDENTIFIER = re.compile(IDENTIFIER_PATTERN)
ROLES = frozenset(FIELDS['roles'])
SUBROLES = frozenset(FIELDS['subroles'])
REDACTED = '[已隐去]'
LOG_EXCEPTIONS = frozenset(('OSError', 'TimeoutError', 'RuntimeError', 'ValueError', 'APIError',
                            'BrokenPipeError', 'ConnectionResetError', 'PermissionError', 'FileNotFoundError'))
DIAGNOSTIC_ERRORS = frozenset(('ACCESSIBILITY_DENIED', 'INVALID_APP', 'BINDING_EXPIRED', 'BINDING_UNAVAILABLE',
                               'WINDOW_NOT_FOUND', 'NO_FOCUS'))
BIND_STAGES = frozenset("""
    BINDING_EXPIRED INVALID_REQUEST ACCESSIBILITY_DENIED ALREADY_BOUND BUNDLE_PATH_MISSING
    BUNDLE_PATH_FORMAT_INVALID BUNDLE_PATH_VALIDATION_FAILED NOT_ENUMERATED MULTIPLE_MATCHES
    PROCESS_START_TIME_UNAVAILABLE PROCESS_START_TIME_MISMATCH DRIVER_PARENT_INVALID APP_NOT_RUNNING
    BUNDLE_ID_MISMATCH BUNDLE_URL_MISMATCH EXECUTABLE_URL_MISMATCH PARENT_PID_MISMATCH EXIT_WATCH_FAILED PROCESS_EXITED
""".split())
BIND_FACTS = ('multiple_enumerated', 'url_present', 'path_matches', 'realpath_matches')
APP_LOG_LABELS = {
    'SERVICE_READY': r'Anpai service ready: (?:started|existing)$',
    'SERVICE_ERROR': r'Anpai service error: ',
    'CRASH': r'(?:[^:]+\.swift:\d+: )?Fatal error:|\*\*\* Terminating app due to uncaught exception|'
             r'\*\*\* Program crashed:|Segmentation fault|Abort trap:',
    'SIGNING_OR_LAUNCH_FAILURE': r'dyld(?:\[\d+\])?: (?:Library not loaded|Symbol not found|missing symbol)|'
                                 r'[^:]+: (?:code signature (?:invalid|not valid)|Bad CPU type in executable)',
}


def safe_bind(reply):
    if reply is None:
        return {'stage': 'NO_BIND_REPLY', 'facts': {}}
    stage, facts = reply.get('stage'), reply.get('facts')
    if reply.get('ok') is True:
        stage = 'BOUND_PID_MISMATCH'
    elif not isinstance(stage, str) or stage not in BIND_STAGES:
        stage = 'UNKNOWN_BIND_STAGE'
    return {'stage': stage, 'facts': {key: facts[key] for key in BIND_FACTS
                                     if isinstance(facts, dict) and type(facts.get(key)) is bool}}


def app_log_summary(path):
    labels, unknown = set(), 0
    try:
        with path.open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                for label, pattern in APP_LOG_LABELS.items():
                    if re.match(pattern, line):
                        labels.add(label)
                        break
                else:
                    unknown += 1
    except OSError:
        return None
    return {'labels': sorted(labels), 'unknown_lines': unknown}


def safe_node(row):
    safe = {}
    identifier = row.get('id')
    if isinstance(identifier, str):
        if IDENTIFIER.fullmatch(identifier):
            safe['id'] = identifier
        else:
            safe['id'] = REDACTED
            length = row.get('id_length') if identifier == REDACTED else None
            safe['id_length'] = length if type(length) is int and length >= 0 else len(identifier)
    for key, allowed in (('role', ROLES), ('subrole', SUBROLES)):
        if key in row:
            value = row[key]
            safe[key] = value if isinstance(value, str) and value in allowed else 'other'
    for key in ('parent', 'title_length', 'description_length', 'value_length'):
        if type(row.get(key)) is int:
            safe[key] = row[key]
    if type(row.get('enabled')) is bool:
        safe['enabled'] = row['enabled']
    return safe


def tail(path, size=32768):
    with path.open('rb') as stream:
        stream.seek(0, 2)
        stream.seek(max(0, stream.tell() - size))
        return stream.read().decode(errors='replace').splitlines()[-60:]


def service_tail(root):
    output = ['服务 stdout/stderr 最近 60 行（仅保留已知结构）']
    for line in tail(root / 'service.log'):
        match = re.fullmatch(r'\{"host": "127\.0\.0\.1", "port": (\d{1,5})\}', line)
        if match:
            output.append('服务就绪，loopback 端口 ' + match[1])
        elif line.partition(':')[0] in LOG_EXCEPTIONS:
            output.append(line.partition(':')[0] + ' [详情隐去]')
        elif line.strip():
            output.append(f'[已隐去，{len(line)} 字符]')
    audit = root / 'data/run/test/audit.jsonl'
    if audit.is_file():
        output.append('E1 fake 审计尾部（只保留事件类型和返回码）')
        for line in tail(audit):
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict):
                continue
            event, code = item.get('event'), item.get('returncode')
            if event == 'run' and type(code) is int:
                output.append(f'run returncode={code}')
            elif event in ('start', 'exit', 'interrupt'):
                output.append(event)
    tools = root / 'fake-tools.log'
    if tools.is_file():
        output.append('M2 fake 工具错误（只保留固定阶段和错误码）')
        output.extend(line for line in tail(tools) if re.fullmatch(
            r'(?:dispatch|change|read|summarize|rework|pass|finish): '
            r'(?:[a-z_]+|<genexpr>):\d+ (?:[A-Za-z]+(?:Error|Iteration)|[A-Z]+ HTTP \d{3}|'
            r'anpai (?:task|dispatch|review) failed)', line))
    return '\n'.join(output) + '\n'


def record(results, run_id, step, service, ax=None):
    names = []
    prefix = f'{run_id}-{step}'
    if ax is not None:
        try:
            reply = ax.call('tree')
            try:
                focus = ax.call('focus') if reply.get('ok') else {}
            except Exception:
                focus = {}
            focus_node = focus.get('node') if isinstance(focus, dict) and focus.get('ok') else None
            tree = {'nodes': [safe_node(row) for row in reply.get('nodes', [])],
                    'focus': safe_node(focus_node) if isinstance(focus_node, dict) else None}
            if not reply.get('ok'):
                code = reply.get('error')
                tree['error'] = code if code in DIAGNOSTIC_ERRORS else 'AX_ERROR'
                if code in ('BINDING_EXPIRED', 'BINDING_UNAVAILABLE'):
                    stage = reply.get('stage')
                    if isinstance(stage, str) and stage in BIND_STAGES:
                        tree['stage'] = stage
        except Exception:
            tree = {'error': 'AX_UNAVAILABLE', 'nodes': [], 'focus': None}
    else:
        tree = {'error': 'NO_APP', 'nodes': [], 'focus': None}
    for suffix, render in (('ax.json', lambda: json.dumps(tree, ensure_ascii=False, indent=2) + '\n'),
                           ('service.log', lambda: service_tail(service.root))):
        path = results / f'{prefix}-{suffix}'
        try:
            payload = render()
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(payload)
            names.append(path.name)
        except (OSError, TypeError):
            names.append(f'{suffix} 写入失败')
    return '，'.join(names), tree
