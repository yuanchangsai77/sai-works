"""Bounded task-local facts about explicitly selected test executions."""
import hashlib
import json
import re
import shlex
from pathlib import PurePosixPath
from ..safety.redaction import redact_text

KEY = '_verification_v1'
MAX_CHECKS = 64


def load(checkpoint):
    raw = checkpoint.runtime_state.get(KEY)
    if raw and (not isinstance(raw, str) or len(raw) > 32768):
        raise ValueError('Oversized verification snapshot')
    data = json.loads(raw) if raw else {'version': 1, 'task_id': checkpoint.task_id, 'checks': {}, 'overflow': False}
    if (not isinstance(data, dict) or data.get('version') != 1
            or data.get('task_id') != checkpoint.task_id or not isinstance(data.get('checks'), dict)
            or len(data['checks']) > MAX_CHECKS or type(data.get('overflow')) is not bool):
        raise ValueError('Invalid verification snapshot')
    for identity, row in data['checks'].items():
        if (not re.fullmatch('[a-f0-9]{64}', identity) or not isinstance(row, dict)
                or row.get('status') not in {'execution_passed', 'failed'}
                or type(row.get('revision')) is not int or row['revision'] < 0
                or type(row.get('attempts')) is not int or row['attempts'] < 1):
            raise ValueError('Invalid verification entry')
        if 'label' in row and (not isinstance(row['label'], str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',row['label'])):
            raise ValueError('Invalid verification label')
    return data


def record(checkpoint, result):
    if result.metadata.get('execution_risk') != 'test' or result.metadata.get('_notebook_control'):
        return
    args = result.metadata.get('action_arguments') or {}
    if not isinstance(args, dict):
        return
    # Store identity only: raw command/output stays in the existing private trace.
    command = args.get('command') or result.metadata.get('command')
    if not isinstance(command, str) or not command.strip():
        return
    identity = hashlib.sha256(json.dumps([
        result.name, result.metadata.get('execution_workspace', checkpoint.workspace_root),
        args.get('cwd', '.'), command,
    ], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    data = load(checkpoint)
    previous = data['checks'].get(identity)
    if previous is None and len(data['checks']) >= MAX_CHECKS:
        data['overflow'] = True
    else:
        label = 'run_tests'
        try:
            for word in shlex.split(command[:8192]):
                name = PurePosixPath(word).name
                if re.fullmatch(r'[A-Za-z0-9_.-]{1,75}\.(?:py|sh|js|ts)', name) and redact_text(name) == name:
                    label = name
                    break
        except ValueError:
            pass
        data['checks'][identity] = {
            'status': 'execution_passed' if result.success else 'failed',
            'revision': checkpoint.workspace_revision,
            'attempts': previous['attempts'] + 1 if previous else 1,
            'label': label,
        }
    checkpoint.runtime_state[KEY] = json.dumps(data, sort_keys=True)


def projection(checkpoint):
    state = getattr(checkpoint, 'runtime_state', {})
    if not isinstance(state, dict) or KEY not in state:
        return []
    data = load(checkpoint)
    counts = {'execution_passed': 0, 'failed': 0, 'stale': 0}
    details = []
    for identity, row in data['checks'].items():
        status = row['status']
        if status == 'execution_passed' and row['revision'] != checkpoint.workspace_revision:
            status = 'stale'
        counts[status] += 1
        if status != 'execution_passed':
            details.append(f"{identity[:16]}({row.get('label','run_tests')})={status}")
    lines = [f'- test execution ledger: {json.dumps(counts, sort_keys=True)}; '
             'execution success is not proof of semantic correctness or coverage.']
    if details:
        lines.append('- unresolved or stale test identities: ' + ', '.join(details[:8]))
        if len(details) > 8:
            lines.append(f'- additional unresolved/stale checks: {len(details) - 8}')
    if data['overflow']:
        lines.append('- verification ledger capacity reached; new checks are not fully tracked. Consult raw task history.')
    return lines
