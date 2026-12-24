"""Durable append events with bounded checkpoints; v1 journals stay readable."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess


_MAX_PID = 0x7FFFFFFF


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def process_identity(pid=None):
    pid = os.getpid() if pid is None else pid
    if type(pid) is not int or pid <= 0 or pid > _MAX_PID:
        return None
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return None
    except PermissionError:
        return {'pid': pid, 'start': None}
    try:
        proc = Path(f'/proc/{pid}/stat')
        if proc.exists():
            start = proc.read_text().rsplit(')', 1)[1].split()[19]
        else:
            result = subprocess.run(['/bin/ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True, timeout=5)
            start = result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        start = None
    return {'pid': pid, 'start': start}


def current_owner(pid=None):
    """Return process ownership identity including host for journal, leases, and GC manifests."""
    identity = process_identity(pid)
    if identity is None:
        return None
    return {**identity, 'host': socket.gethostname()}


def validate_owner(owner):
    """Strictly validate an execution owner object (host, bounded pid, optional start)."""
    if not isinstance(owner, dict):
        raise ValueError('Execution owner must be a JSON object')
    extra = set(owner) - {'host', 'pid', 'start'}
    if extra:
        raise ValueError(f'Unexpected execution owner keys: {", ".join(sorted(extra))}')
    host = owner.get('host')
    if not isinstance(host, str) or not host.strip():
        raise ValueError('Execution owner must include a non-empty host')
    pid = owner.get('pid')
    if type(pid) is not int or pid <= 0 or pid > _MAX_PID:
        raise ValueError('Execution owner must include a valid PID')
    if 'start' in owner and owner['start'] is not None:
        if not isinstance(owner['start'], str) or not owner['start'].strip():
            raise ValueError('Execution owner start timestamp must be a string or null')
    return owner


def owner_status(owner):
    if not isinstance(owner, dict) or owner.get('host') != socket.gethostname():
        return 'unknown'
    pid = owner.get('pid')
    if type(pid) is not int or pid <= 0 or pid > _MAX_PID:
        return 'unknown'
    current = process_identity(pid)
    if current is None:
        return 'exited'
    if owner.get('start') is None or current['start'] is None:
        return 'unknown'
    return 'active' if current['start'] == owner['start'] else 'exited'


def read_journal(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('Journal cannot be a symlink')
    try:
        value = json.loads(path.read_bytes())
    except ValueError as exc:
        raise ValueError(f'Invalid journal JSON: {exc}') from exc
    if not isinstance(value, dict):
        raise ValueError('Journal root must be a JSON object')
    sv = value.get('schema_version')
    if type(sv) is not int:
        raise ValueError('Unsupported execution journal version')
    if sv == 1:
        return value
    if sv != 2 or value.get('kind') != 'profile-file-run':
        raise ValueError('Unsupported execution journal version')
    checkpoint = value.get('events')
    if not isinstance(checkpoint, dict):
        raise ValueError('Invalid journal checkpoint')
    expected_count = checkpoint.get('count')
    if type(expected_count) is not int or expected_count < 0:
        raise ValueError('Invalid journal checkpoint')
    log = path.with_name('events.jsonl')
    if log.is_symlink() or not log.is_file():
        raise ValueError('Execution event log is missing or unsafe')
    raw_ops = value.get('operations')
    if not isinstance(raw_ops, list):
        raise ValueError('Journal operations must be a list')
    operations = {}
    for row in raw_ops:
        if not isinstance(row, dict) or type(row.get('step')) is not int or row['step'] < 0:
            raise ValueError('Journal checkpoint operation is missing a valid step')
        if row['step'] in operations:
            raise ValueError('Duplicate journal step')
        operations[row['step']] = row
    previous, count = '0' * 64, 0
    anchored = expected_count == 0 and checkpoint.get('digest') == previous
    with log.open('rb') as stream:
        for line in stream:
            if not line.endswith(b'\n'):
                # An incomplete final append has no committed event. Earlier
                # complete intent remains sufficient to inspect the target.
                break
            try:
                event = json.loads(line)
            except ValueError as exc:
                raise ValueError('Execution event log contains invalid JSON') from exc
            if not isinstance(event, dict) or 'digest' not in event:
                raise ValueError('Execution event is malformed')
            digest = event.pop('digest')
            count += 1
            if event.get('sequence') != count or event.get('previous') != previous or hashlib.sha256(encoded(event)).hexdigest() != digest:
                raise ValueError('Execution event chain is corrupt')
            previous = digest
            if count == expected_count:
                anchored = digest == checkpoint.get('digest')
            if count > expected_count:
                kind = event.get('kind')
                if kind == 'operation':
                    row = event.get('row')
                    if not isinstance(row, dict) or type(row.get('step')) is not int or row['step'] < 0:
                        raise ValueError('Invalid execution step')
                    operations[row['step']] = row
                elif kind == 'status':
                    fields = event.get('fields')
                    if not isinstance(fields, dict):
                        raise ValueError('Invalid status event fields')
                    value.update(fields)
                else:
                    raise ValueError('Unknown execution event')
                if 'at' not in event:
                    raise ValueError('Execution event missing timestamp')
                value['updated_at'] = event['at']
    if count < expected_count or not anchored:
        raise ValueError('Execution checkpoint does not match its log')
    value['operations'] = [operations[key] for key in sorted(operations)]
    value['events'] = {'count': count, 'digest': previous}
    return value


class JournalWriter:
    def __init__(self, path, value, atomic_writer):
        self.path, self.value, self.atomic_writer = Path(path), value, atomic_writer
        self.sequence, self.digest, self.next_checkpoint = 0, '0' * 64, 256
        self.value.update(schema_version=2, events={'count': 0, 'digest': self.digest},
                          owner=current_owner())
        self.atomic_writer(self.path.with_name('events.jsonl'), b'')
        self.checkpoint()

    def checkpoint(self):
        self.value['events'] = {'count': self.sequence, 'digest': self.digest}
        snapshot = dict(self.value)
        snapshot['operations'] = [row for row in self.value['operations'] if row['status'] != 'unchanged']
        snapshot['unchanged_count'] = len(self.value['operations']) - len(snapshot['operations'])
        self.atomic_writer(self.path, encoded(snapshot) + b'\n')

    def append(self, kind, **fields):
        event = {'sequence': self.sequence + 1, 'previous': self.digest, 'kind': kind,
                 'at': datetime.now(timezone.utc).isoformat(), **fields}
        digest = hashlib.sha256(encoded(event)).hexdigest()
        data = encoded({**event, 'digest': digest}) + b'\n'
        fd = os.open(self.path.with_name('events.jsonl'), os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0))
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError('Execution event append did not progress')
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        self.sequence, self.digest = event['sequence'], digest
        self.value['updated_at'] = event['at']
        # Doubling checkpoints keep total serialization linear, rather than
        # rewriting a growing snapshot every fixed number of operations.
        if self.sequence >= self.next_checkpoint:
            self.checkpoint()
            self.next_checkpoint *= 2

    def operation(self, row):
        self.append('operation', row=deepcopy(row))

    def status(self, status, **fields):
        self.append('status', fields={'status': status, **fields})
        self.value.update(status=status, **fields)


def unfinished(state_root, scopes=None):
    result = []
    for path in sorted((Path(state_root) / 'runs').glob('*/journal.json')):
        journal = read_journal(path)
        if scopes is not None and not set(journal.get('scopes', ())).intersection(scopes):
            continue
        if journal.get('status') not in ('running', 'interrupted', 'failed'):
            continue
        if reconciliation(path):
            continue
        remaining = [row for row in journal.get('operations', []) if row.get('status') in ('started', 'applied', 'recovery_conflict')]
        if journal.get('status') == 'failed' and not remaining:
            continue
        state = owner_status(journal.get('owner'))
        result.append({'run_id': path.parent.name, 'journal': str(path), 'status': journal['status'],
                       'process': state, 'interrupted': journal['status'] == 'running' and state == 'exited',
                       'remaining': len(remaining), 'scopes': journal.get('scopes', []),
                       'updated_at': journal.get('updated_at', journal.get('created_at'))})
    return result


def reconciliation(journal_path):
    journal_path = Path(journal_path)
    path = journal_path.parents[2] / 'run-reconciliations' / (journal_path.parent.name + '.json')
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('Run reconciliation cannot be a symlink')
    if not path.exists():
        return None
    value = json.loads(path.read_bytes())
    if type(value.get('schema_version')) is not int or value.get('schema_version') != 1 or value.get('kind') != 'superseded-run' or value.get('run_id') != journal_path.parent.name or not value.get('proofs'):
        raise ValueError('Invalid run reconciliation')
    if value.get('journal_sha256') != hashlib.sha256(journal_path.read_bytes()).hexdigest():
        return None
    if value.get('events_sha256') is not None:
        if value['events_sha256'] != hashlib.sha256(journal_path.with_name('events.jsonl').read_bytes()).hexdigest():
            return None
    return value


def registered_pending(directory, scopes):
    path = Path(directory) / 'pending.json'
    if path.is_symlink():
        raise ValueError('Execution registry cannot be a symlink')
    registry = json.loads(path.read_bytes()) if path.exists() else {}
    rows = []
    locations = set()
    for scope in scopes:
        value = registry.get(scope, [])
        locations.update([value] if isinstance(value, str) else value)
    for location in sorted(locations):
        journal_path = Path(location)
        try:
            value = read_journal(journal_path)
            if reconciliation(journal_path):
                continue
            pending = value['status'] in ('running', 'interrupted') or value['status'] == 'failed' and any(
                row['status'] in ('started', 'applied', 'recovery_conflict') for row in value['operations'])
            if not pending:
                continue
            status = value['status']
        except (ValueError, OSError, KeyError):
            status = 'unreadable'
        rows.append({'run_id': journal_path.parent.name, 'journal': location, 'status': status})
    return rows


def register_run(directory, scopes, journal_path, writer, *, remove=False):
    if not scopes:
        return
    path = Path(directory) / 'pending.json'
    if path.is_symlink():
        raise ValueError('Execution registry cannot be a symlink')
    registry = json.loads(path.read_bytes()) if path.exists() else {}
    for scope in scopes:
        previous = registry.get(scope, [])
        locations = [previous] if isinstance(previous, str) else list(previous)
        # Keep other outstanding executions. A recovery in a different state
        # directory must not overwrite their registry entries.
        active = {row['journal'] for row in registered_pending(directory, [scope])}
        # Reconciled failures remain discoverable: changing their original
        # evidence invalidates the receipt and must restore cross-state gating.
        locations = [location for location in locations if location in active or reconciliation(Path(location))]
        if remove:
            locations = [location for location in locations if location != str(journal_path)]
        else:
            if str(journal_path) not in locations:
                locations.append(str(journal_path))
        if locations:
            registry[scope] = locations
        else:
            registry.pop(scope, None)
    writer(path, encoded(registry) + b'\n')
