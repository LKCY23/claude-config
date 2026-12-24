"""Controlled garbage-collection planning and execution for private .state storage.

Phase 1A+1B+1C scope:
- Read-only storage summary, runs dependency closure, optional read-only sources
  inspection (always using `git --no-optional-locks`), and stale other-directory
  warnings.
- Explicit `--only` category selector (`reports`, `runs`, `sources`, `trash`)
  bound into the canonical action-bound `plan_id`.
- Locked `--write --expect-plan-id` execution for:
  * `reports`: retention delete and lossless `.json.gz` compression preserving
    original timestamps.
  * `runs`: Tier 0/1 classification + 3-state Fail-Closed transitive closure +
    recursive SHA-256 fingerprinting + transactional `.gc-trash/<tx_id>` deletion.
  * `trash`: explicit 4-quadrant crash-recovered `resume_purge` of residual
    `.gc-trash/<tx_id>/manifest.json` transactions.
- `sources`/`releases` deletion remains gated until Phase 1D lands unified
  storage coordination locks, full `.before` backup reachability, and the
  positive-allowlist `verify_disposable_checkout()` gate.
"""
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time

from .diagnostics import STALE_OTHER_DIR_DAYS, format_bytes, storage_summary
from .gc_reachability import plan_sources_and_releases_gc, verify_disposable_checkout
from .gc_trash import (
    TrashTransaction,
    directory_content_sha256,
    inspect_trash_transactions,
    is_macos_finder_ds_store,
    resume_trash_transaction,
)
from .journal import owner_status, read_journal, reconciliation, validate_owner
from .merge import fingerprint
from .native import parse_json
from .recovery import snapshot as validate_recovery_snapshot
from .reporting import (
    MAX_REPORT_DECOMPRESS_BYTES,
    _private_path,
    report_id_from_path,
)
from .resources import validate_resource_state
from .schema import AGENTS, APPS, closed, mapping, require, version
from .storage_locks import storage_lock
from .transaction import (
    PlanStale,
    file_fingerprint,
    interruption_handlers,
    lock,
    plan_id_matches,
    private_dir,
    sync_directory,
)

DEFAULT_KEEP_REPORTS = 20
DEFAULT_MAX_REPORT_AGE_DAYS = 14
DEFAULT_COMPRESS_AFTER_REPORTS = 5
DEFAULT_KEEP_RUNS = 10
DEFAULT_KEEP_RELEASES = 2

VALID_ONLY_CATEGORIES = ('reports', 'runs', 'sources', 'baselines', 'trash')
DEFAULT_ACTIVE_CATEGORIES = ('reports', 'runs', 'trash')
GC_WRITE_ENABLED_CATEGORIES = frozenset(('reports', 'runs', 'gc_trash', 'sources', 'releases', 'baselines'))
_COMMIT_RE = re.compile(r'^[0-9a-f]{40}$')
_RUN_ID_RE = re.compile(r'^[0-9a-f]{32}$')
_BASELINE_BIN_RE = re.compile(r'^[0-9a-f]{64}\.bin$')
_BASELINE_PATH_REF_RE = re.compile(r'(?:^|[/\\])resource-baselines[/\\]([0-9a-f]{64})\.bin$', re.IGNORECASE)
_BASELINE_TEXT_REF_RE = re.compile(r'resource-baselines[/\\]([0-9a-f]{64})\.bin', re.IGNORECASE)


def normalize_only_categories(only, *, include_unreferenced_sources=False):
    if only is None or len(only) == 0:
        selected = list(DEFAULT_ACTIVE_CATEGORIES)
        if include_unreferenced_sources:
            selected.append('sources')
        return sorted(set(selected))
    normalized = []
    for item in only:
        if item not in VALID_ONLY_CATEGORIES:
            raise ValueError(f'未知的 --only 类别：{item}（可选：{", ".join(VALID_ONLY_CATEGORIES)}）')
        normalized.append(item)
    return sorted(set(normalized))


def _check_no_symlink_ancestors(path):
    path = Path(path).absolute()
    for parent in reversed((path, *path.parents)):
        system_alias = (
            os.sys.platform == 'darwin'
            and str(parent) in ('/var', '/tmp')
            and parent.resolve() == Path('/private' + str(parent))
        )
        if parent.is_symlink() and not system_alias:
            raise ValueError(f'GC cannot traverse symlink path: {parent}')
    return path


def _ensure_within(root, candidate):
    root_resolved = Path(root).resolve()
    candidate = Path(candidate)
    if candidate.is_symlink():
        raise ValueError(f'Refusing symlink target: {candidate}')
    cur = candidate
    while cur != root and cur != cur.parent:
        if cur.is_symlink():
            raise ValueError(f'Refusing symlink component: {cur}')
        cur = cur.parent
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f'Target escapes allowed root: {candidate}')
    return resolved


def _file_sha256(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Expected regular non-symlink file: {path}')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _gzip_decompressed_sha256(path, *, max_bytes=MAX_REPORT_DECOMPRESS_BYTES):
    digest = hashlib.sha256()
    total = 0
    with gzip.open(path, 'rb') as stream:
        while True:
            chunk = stream.read(min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError('Compressed report exceeds safe decompression limit')
            digest.update(chunk)
    return digest.hexdigest(), total


def git_readonly(root, *args):
    """Run a strictly read-only git command that never refreshes .git/index."""
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    return subprocess.run(
        [
            'git',
            '--no-optional-locks',
            '--literal-pathspecs',
            '-c', 'core.fsmonitor=false',
            '-c', 'core.hooksPath=/dev/null',
            '-C', str(root),
            *args,
        ],
        env=env,
        capture_output=True,
        timeout=20,
    )


def _inspect_reports(state_root, *, keep_reports, max_report_age_days, compress_reports, now_ts, selected):
    reports_dir = state_root / 'reports'
    actions = []
    warnings = []
    blockers = []
    kept = []

    if reports_dir.is_symlink():
        if selected:
            blockers.append({
                'code': 'symlink_reports_dir',
                'path': ['gc', 'reports'],
                'reason': 'reports 目录是符号链接，已阻断报告清理。',
            })
        else:
            warnings.append({
                'code': 'symlink_reports_dir',
                'path': ['gc', 'reports'],
                'reason': 'reports 目录是符号链接，已跳过检查。',
            })
        return actions, kept, warnings, blockers

    if not reports_dir.is_dir():
        return actions, kept, warnings, blockers

    by_id = {}
    for entry in sorted(reports_dir.iterdir(), key=lambda p: p.name):
        if is_macos_finder_ds_store(entry):
            continue
        if entry.is_symlink():
            warnings.append({
                'code': 'symlink_skipped',
                'path': ['gc', 'reports', entry.name],
                'reason': f'跳过符号链接：{entry.name}',
            })
            continue
        if not entry.is_file():
            warnings.append({
                'code': 'unknown_report_entry',
                'path': ['gc', 'reports', entry.name],
                'reason': f'跳过 reports 中的非报告目录/条目：{entry.name}',
            })
            continue
        rid = report_id_from_path(entry)
        if rid is None:
            warnings.append({
                'code': 'unknown_report_entry',
                'path': ['gc', 'reports', entry.name],
                'reason': f'跳过非标准报告文件：{entry.name}',
            })
            continue
        bucket = by_id.setdefault(rid, {})
        if entry.name.endswith('.json.gz'):
            bucket['gz'] = entry
        else:
            bucket['json'] = entry

    records = []
    for rid, bucket in by_id.items():
        primary = bucket.get('json') or bucket.get('gz')
        secondary = bucket.get('gz') if 'json' in bucket and 'gz' in bucket else None
        st = primary.lstat()
        records.append({
            'report_id': rid,
            'primary': primary,
            'secondary': secondary,
            'mtime_ns': st.st_mtime_ns,
            'mtime': st.st_mtime,
            'size': st.st_size,
        })

    records.sort(key=lambda row: (row['mtime_ns'], row['report_id']), reverse=True)
    max_age_seconds = max_report_age_days * 86400

    for rank, rec in enumerate(records, 1):
        age_seconds = max(0.0, now_ts - rec['mtime'])
        keep_by_count = keep_reports > 0 and rank <= keep_reports
        keep_by_age = max_report_age_days > 0 and age_seconds < max_age_seconds
        primary = rec['primary']
        secondary = rec['secondary']

        if keep_by_count or keep_by_age or not selected:
            kept.append({
                'report_id': rec['report_id'],
                'relative_path': f'reports/{primary.name}',
                'logical_bytes': rec['size'],
                'compressed': primary.name.endswith('.json.gz'),
            })
            if not selected:
                continue
            if secondary is not None:
                warnings.append({
                    'code': 'duplicate_report_archive',
                    'path': ['gc', 'reports', secondary.name],
                    'reason': f'报告 {rec["report_id"][:12]} 同时存在 .json 与 .json.gz，已按同一报告去重保留原件。',
                })
            if compress_reports and rank > DEFAULT_COMPRESS_AFTER_REPORTS and primary.name.endswith('.json'):
                if secondary is not None:
                    continue
                if rec['size'] > MAX_REPORT_DECOMPRESS_BYTES:
                    warnings.append({
                        'code': 'report_too_large_for_gzip',
                        'path': ['gc', 'reports', primary.name],
                        'reason': f'报告 {primary.name} 体积 {format_bytes(rec["size"])} 超过 64 MiB 解压保护上限，已跳过压缩。',
                    })
                    continue
                actions.append({
                    'category': 'reports',
                    'action': 'compress',
                    'relative_path': f'reports/{primary.name}',
                    'path': str(primary),
                    'report_id': rec['report_id'],
                    'logical_bytes': rec['size'],
                    'mtime_ns': rec['mtime_ns'],
                    'fingerprint': _file_sha256(primary),
                })
        else:
            targets = [primary] + ([secondary] if secondary is not None else [])
            for target in targets:
                st = target.lstat()
                actions.append({
                    'category': 'reports',
                    'action': 'delete',
                    'relative_path': f'reports/{target.name}',
                    'path': str(target),
                    'report_id': rec['report_id'],
                    'logical_bytes': st.st_size,
                    'mtime_ns': st.st_mtime_ns,
                    'fingerprint': _file_sha256(target),
                })

    return actions, kept, warnings, blockers


def _extract_run_id_from_path(raw_path, runs_dir_lexical, runs_dir_resolved):
    if not isinstance(raw_path, str) or not raw_path:
        return None
    candidate = Path(raw_path)
    for base in (runs_dir_lexical, runs_dir_resolved):
        try:
            rel = candidate.relative_to(base)
        except ValueError:
            try:
                rel = candidate.resolve().relative_to(base)
            except (ValueError, OSError):
                continue
        if rel.parts and _RUN_ID_RE.fullmatch(rel.parts[0]):
            return rel.parts[0]
    return None


_KNOWN_JOURNAL_STATUSES = frozenset(('running', 'interrupted', 'failed', 'applied', 'rolled_back'))
_TERMINAL_JOURNAL_STATUSES = frozenset(('applied', 'rolled_back'))
_VALID_OP_STATUSES = frozenset(('planned', 'started', 'applied', 'unchanged', 'failed', 'rolled_back', 'recovery_conflict'))
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_JOURNAL_ALLOWED_KEYS = (
    'schema_version', 'kind', 'plan_id', 'created_at', 'status', 'scopes',
    'operations', 'error_type', 'events', 'owner', 'updated_at', 'unchanged_count',
    'original_run',
)
_JOURNAL_REQUIRED_KEYS = (
    'schema_version', 'kind', 'plan_id', 'created_at', 'status', 'scopes', 'operations',
)
_FILE_OP_ALLOWED_KEYS = (
    'path', 'owner', 'before', 'action', 'after_sha256', 'status',
    'backup', 'expected_after', 'after', 'step',
)
_FILE_OP_REQUIRED_KEYS = (
    'path', 'owner', 'before', 'action', 'after_sha256', 'status',
)


def _parse_iso_utc(raw):
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_run_protected_non_terminal(journal, proc, reconciled):
    """Unified Tier-0 non-terminal / active / local-unverifiable owner predicate for live and staged runs."""
    status = journal['status']
    remaining = [
        row for row in journal['operations']
        if row.get('status') in ('started', 'applied', 'recovery_conflict')
    ]
    is_explicit_terminal = (
        status in _TERMINAL_JOURNAL_STATUSES
        or (status == 'failed' and not remaining)
    )
    is_active_owner = proc == 'active'
    owner_obj = journal.get('owner')
    is_local_unverifiable_owner = (
        isinstance(owner_obj, dict)
        and owner_obj.get('host') == socket.gethostname()
        and proc == 'unknown'
    )
    is_unknown_non_terminal = (proc == 'unknown' and not is_explicit_terminal)
    is_unreconciled_failed = (status == 'failed' and bool(remaining) and reconciled is None)
    protected = (
        not is_explicit_terminal
        or is_active_owner
        or is_local_unverifiable_owner
        or is_unknown_non_terminal
        or is_unreconciled_failed
    )
    return protected, remaining


def _validate_gc_journal(journal, journal_path, *, expected_run_dir=None):
    """Strict GC validation layer aligned with recovery.py for both v1 and v2 journals."""
    if not isinstance(journal, dict):
        raise ValueError('Journal document must be a JSON object')
    closed(journal, _JOURNAL_ALLOWED_KEYS, _JOURNAL_REQUIRED_KEYS, 'recovery journal')
    sv = journal.get('schema_version')
    if type(sv) is not int or sv not in (1, 2):
        raise ValueError(f'Unsupported journal schema_version: {sv!r}')
    if journal.get('kind') != 'profile-file-run':
        raise ValueError(f"Unsupported journal kind: {journal.get('kind')!r}")
    if not isinstance(journal.get('plan_id'), str) or not journal['plan_id']:
        raise ValueError('Journal is missing valid plan_id')
    status = journal.get('status')
    if not isinstance(status, str) or status not in _KNOWN_JOURNAL_STATUSES:
        raise ValueError(f'Unknown or missing journal status: {status!r}')
    created_at = journal.get('created_at')
    if not isinstance(created_at, str) or not created_at:
        raise ValueError('Journal is missing valid created_at timestamp')
    try:
        _parse_iso_utc(created_at)
    except ValueError as exc:
        raise ValueError(f'Invalid journal created_at timestamp: {created_at!r}') from exc
    updated_at = journal.get('updated_at')
    if updated_at is not None:
        if not isinstance(updated_at, str) or not updated_at:
            raise ValueError('Invalid journal updated_at timestamp')
        try:
            _parse_iso_utc(updated_at)
        except ValueError as exc:
            raise ValueError(f'Invalid journal updated_at timestamp: {updated_at!r}') from exc
    scopes = journal.get('scopes')
    if not isinstance(scopes, list) or not all(isinstance(item, str) for item in scopes):
        raise ValueError('Journal scopes must be a list of strings')
    operations = journal.get('operations')
    if not isinstance(operations, list):
        raise ValueError('Journal operations must be a list')
    run_dir_resolved = (
        Path(expected_run_dir).resolve()
        if expected_run_dir is not None
        else Path(journal_path).parent.resolve()
    )
    seen_targets = set()
    for row in operations:
        if not isinstance(row, dict):
            raise ValueError('Journal operation must be an object')
        op_status = row.get('status')
        if not isinstance(op_status, str) or op_status not in _VALID_OP_STATUSES:
            raise ValueError(f'Unknown journal operation status: {op_status!r}')
        if row.get('kind') == 'native-plugin':
            from .native_plugins import PluginOperation, validate_native_row
            operation = PluginOperation(row.get('definition'))
            validate_native_row(row, operation)
            for backup in row['backups'].values():
                require(isinstance(backup, str) and Path(backup).is_absolute(), 'Invalid native backup path')
                require(Path(backup).parent.resolve() == run_dir_resolved, 'Native recovery backup must belong to this run')
            continue
        if row.get('action') in ('native_plugin', 'native_plugin_remove'):
            require(
                op_status in ('planned', 'unchanged') and isinstance(row.get('path'), str),
                'Invalid native_plugin marker operation',
            )
            continue
        closed(row, _FILE_OP_ALLOWED_KEYS, _FILE_OP_REQUIRED_KEYS, 'recovery file operation')
        require(
            isinstance(row['path'], str) and Path(row['path']).is_absolute() and isinstance(row['owner'], str),
            'Invalid recovery target identity',
        )
        actual_target = Path(row['path']).resolve()
        require(
            actual_target not in seen_targets and not actual_target.is_relative_to(run_dir_resolved),
            'Duplicate target or run metadata used as a recovery target',
        )
        seen_targets.add(actual_target)
        require(row['action'] in ('write', 'delete'), f"Unknown file operation action: {row['action']!r}")
        validate_recovery_snapshot(row['before'])
        if 'backup' in row:
            require(isinstance(row['backup'], str) and Path(row['backup']).is_absolute(), 'Invalid recovery backup path')
            require(Path(row['backup']).parent.resolve() == run_dir_resolved, 'Recovery backup must belong to this run')
        if op_status not in ('planned', 'unchanged'):
            if row['before']['exists']:
                require('backup' in row, 'Recovery operation has no backup')
            validate_recovery_snapshot(row.get('expected_after'))
            require(
                (
                    row['action'] == 'write'
                    and row['expected_after']['exists']
                    and row['after_sha256'] == row['expected_after']['sha256']
                )
                or (
                    row['action'] == 'delete'
                    and row['expected_after'] == {'exists': False}
                    and row['after_sha256'] is None
                ),
                'Recovery action and expected result disagree',
            )
            if 'after' in row:
                validate_recovery_snapshot(row['after'])
                require(row['after'] == row['expected_after'], 'Recorded write differs from planned result')
    if sv == 2 or ('owner' in journal and journal['owner'] is not None):
        validate_owner(journal.get('owner'))
    return journal


def _load_reconciliations(state_root):
    """Load and cryptographically verify run-reconciliations/*.json; fail-closed on any mismatch."""
    rec_dir = state_root / 'run-reconciliations'
    runs_dir = state_root / 'runs'
    pairs = set()
    protected_ids = set()
    blockers = []

    if rec_dir.is_symlink():
        blockers.append({
            'code': 'symlink_run_reconciliations_dir',
            'path': ['gc', 'run-reconciliations'],
            'reason': 'run-reconciliations 目录是符号链接，已阻断 runs 清理。',
        })
        return pairs, protected_ids, blockers
    if not rec_dir.is_dir():
        return pairs, protected_ids, blockers

    for entry in sorted(rec_dir.iterdir(), key=lambda p: p.name):
        if is_macos_finder_ds_store(entry):
            continue
        if entry.is_symlink() or not entry.is_file() or not entry.name.endswith('.json'):
            blockers.append({
                'code': 'corrupt_run_reconciliation',
                'path': ['gc', 'run-reconciliations', entry.name],
                'reason': f'run-reconciliations 中存在非标准条目或符号链接：{entry.name}，已阻断 runs 清理。',
            })
            continue
        try:
            value = parse_json(entry.read_bytes())
            if (
                not isinstance(value, dict)
                or type(value.get('schema_version')) is not int
                or value.get('schema_version') != 1
                or value.get('kind') != 'superseded-run'
                or not _RUN_ID_RE.fullmatch(str(value.get('run_id', '')))
                or not _RUN_ID_RE.fullmatch(str(value.get('superseding_run', '')))
                or not value.get('proofs')
                or not isinstance(value.get('journal_sha256'), str)
                or not _SHA256_RE.fullmatch(value['journal_sha256'])
            ):
                raise ValueError('Invalid run reconciliation schema')
            if entry.stem != value['run_id']:
                raise ValueError('Reconciliation filename disagrees with run_id')
            # Verify cryptographic digests against actual run artifacts when present on disk
            run_journal = runs_dir / value['run_id'] / 'journal.json'
            if run_journal.is_symlink():
                raise ValueError('Reconciled run journal is a symlink')
            if run_journal.is_file():
                if _file_sha256(run_journal) != value['journal_sha256']:
                    raise ValueError('Reconciliation journal_sha256 does not match run journal')
                if value.get('events_sha256') is not None:
                    events_file = run_journal.with_name('events.jsonl')
                    if events_file.is_symlink() or not events_file.is_file():
                        raise ValueError('Reconciled run events.jsonl is missing or symlink')
                    if _file_sha256(events_file) != value['events_sha256']:
                        raise ValueError('Reconciliation events_sha256 does not match run events.jsonl')
            sup_sha = value.get('superseding_journal_sha256')
            if sup_sha is not None:
                if not isinstance(sup_sha, str) or not _SHA256_RE.fullmatch(sup_sha):
                    raise ValueError('Invalid superseding_journal_sha256')
                sup_journal = runs_dir / value['superseding_run'] / 'journal.json'
                if sup_journal.is_symlink():
                    raise ValueError('Superseding run journal is a symlink')
                if sup_journal.is_file() and _file_sha256(sup_journal) != sup_sha:
                    raise ValueError('Reconciliation superseding_journal_sha256 does not match superseding run')
        except (OSError, ValueError, TypeError) as exc:
            blockers.append({
                'code': 'corrupt_run_reconciliation',
                'path': ['gc', 'run-reconciliations', entry.name],
                'reason': f'核对证明 {entry.name} 无法解析或证据指纹校验失败（{exc}），已阻断 runs 清理。',
            })
            continue
        rid = value['run_id']
        sup = value['superseding_run']
        pairs.add((rid, sup))
        protected_ids.add(rid)
        protected_ids.add(sup)

    return pairs, protected_ids, blockers


def _load_global_pending_runs(state_root, global_root=None):
    """Read /tmp/claude-config-execution-<uid>/pending.json for runs under state_root."""
    if global_root is None:
        global_root = Path('/tmp').resolve() / ('claude-config-execution-' + str(os.getuid()))
    pending_path = Path(global_root) / 'pending.json'
    protected_ids = set()
    blockers = []

    if pending_path.is_symlink():
        blockers.append({
            'code': 'corrupt_pending_registry',
            'path': ['gc', 'runs'],
            'reason': '全局执行挂起注册表 pending.json 是符号链接，已阻断 runs 清理。',
        })
        return protected_ids, blockers
    if not pending_path.exists():
        return protected_ids, blockers

    try:
        registry = json.loads(pending_path.read_bytes())
        if not isinstance(registry, dict):
            raise ValueError('pending.json must be an object')
        all_locations = []
        for value in registry.values():
            if isinstance(value, str):
                all_locations.append(value)
            elif isinstance(value, list) and all(isinstance(loc, str) for loc in value):
                all_locations.extend(value)
            else:
                raise ValueError('pending.json values must be path strings or lists of path strings')
    except (OSError, ValueError) as exc:
        blockers.append({
            'code': 'corrupt_pending_registry',
            'path': ['gc', 'runs'],
            'reason': f'全局执行挂起注册表 pending.json 无法解析（{exc}），已阻断 runs 清理。',
        })
        return protected_ids, blockers

    runs_lexical = state_root / 'runs'
    runs_resolved = runs_lexical if runs_lexical.is_symlink() else runs_lexical.resolve()
    for loc in all_locations:
        rid = _extract_run_id_from_path(loc, runs_lexical, runs_resolved)
        if rid is not None:
            protected_ids.add(rid)
    return protected_ids, blockers


def _validate_managed_state_doc(sub, value):
    """Validate managed/*.json or managed-apps/*.json schema; fail-closed on corrupt/truncated files."""
    if not isinstance(value, dict):
        raise ValueError(f'{sub} state must be a JSON object')
    if sub == 'managed':
        closed(
            value,
            ('schema_version', 'kind', 'agent_type', 'native_path', 'profile', 'managed', 'declared', 'resources', 'bindings'),
            ('schema_version', 'kind', 'agent_type', 'native_path', 'profile', 'managed', 'declared'),
            'managed state',
        )
        version(value)
        require(value['kind'] == 'profile-managed-state', 'Invalid managed state kind')
        require(value['agent_type'] in AGENTS, f"Unknown managed agent_type: {value['agent_type']!r}")
        require(isinstance(value['native_path'], str) and Path(value['native_path']).is_absolute(), 'Invalid managed native_path')
        require(
            isinstance(value['profile'], str) and Path(value['profile']).parts[:3] == ('profiles', 'agents', value['agent_type']),
            'Invalid managed Profile identity',
        )
        mapping(value['managed'], 'managed settings')
        mapping(value['declared'], 'declared settings')
        if 'resources' in value:
            validate_resource_state(value['resources'])
        if 'bindings' in value:
            mapping(value['bindings'], 'managed command bindings')
    else:
        closed(
            value,
            ('schema_version', 'kind', 'app', 'scopes', 'profile', 'managed', 'declared'),
            ('schema_version', 'kind', 'app', 'scopes', 'profile', 'managed', 'declared'),
            'App managed state',
        )
        version(value)
        require(value['kind'] == 'app-profile-managed-state', 'Invalid App managed state kind')
        require(value['app'] in APPS, f"Unknown managed app: {value['app']!r}")
        require(
            isinstance(value['scopes'], list) and all(isinstance(s, str) for s in value['scopes']),
            'Invalid App managed scopes',
        )
        require(
            isinstance(value['profile'], str) and Path(value['profile']).parts[:3] == ('profiles', 'apps', value['app']),
            'Invalid App managed Profile identity',
        )
        mapping(value['managed'], 'App managed settings')
        mapping(value['declared'], 'App declared settings')


def _load_managed_fingerprints(state_root):
    """Snapshot and schema-validate managed/*.json and managed-apps/*.json to protect provenance runs."""
    fingerprints = {}
    blockers = []
    for sub in ('managed', 'managed-apps'):
        directory = state_root / sub
        if directory.is_symlink():
            blockers.append({
                'code': f'symlink_{sub}_dir',
                'path': ['gc', sub],
                'reason': f'{sub} 目录是符号链接，已阻断 runs 与 sources 清理。',
            })
            continue
        if not directory.is_dir():
            continue
        for entry in sorted(directory.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                blockers.append({
                    'code': f'symlink_{sub}_file',
                    'path': ['gc', sub, entry.name],
                    'reason': f'{sub}/{entry.name} 是符号链接，已阻断 runs 与 sources 清理。',
                })
                continue
            if not entry.is_file() or not entry.name.endswith('.json'):
                continue
            try:
                raw = entry.read_bytes()
                parsed = parse_json(raw)
                _validate_managed_state_doc(sub, parsed)
                fingerprints[str(entry.resolve())] = file_fingerprint(entry)
            except (OSError, ValueError, TypeError) as exc:
                blockers.append({
                    'code': f'corrupt_{sub}_file',
                    'path': ['gc', sub, entry.name],
                    'reason': f'{sub}/{entry.name} JSON 损坏或 schema 校验失败（{exc}），已阻断 runs 与 sources 清理。',
                })
    return fingerprints, blockers


def _inspect_runs(state_root, *, keep_runs, selected, global_root=None):
    """Classify runs into Tier 0/1, compute 3-state Fail-Closed transitive closure, and plan deletions."""
    runs_dir = state_root / 'runs'
    overview = {
        'total': 0,
        'terminal': 0,
        'retained': 0,
        'protected_by_closure': [],
        'broken_recovery_chains': [],
        'non_terminal': [],
        'corrupt': [],
        'write_enabled': True,
        'selected': bool(selected),
        'note': f'按 (target, scope) 保留最近 {keep_runs} 次终态 run，并执行三态 Fail-Closed 恢复依赖传递闭包保护。',
    }
    actions = []
    protected_snapshot = []
    warnings = []
    blockers = []
    sources_blocked_reasons = []

    rec_pairs, rec_protected_ids, rec_blockers = _load_reconciliations(state_root)
    pending_ids, pending_blockers = _load_global_pending_runs(state_root, global_root=global_root)
    managed_fps, managed_blockers = _load_managed_fingerprints(state_root)
    runs_blocked_reasons = [*rec_blockers, *pending_blockers, *managed_blockers]
    sources_blocked_reasons.extend(managed_blockers)
    sources_blocked_reasons.extend(rec_blockers)

    def _base_live_required_by():
        req = {}
        for a, b in rec_pairs:
            req.setdefault(a, []).append(f'reconciliation:{b}')
            req.setdefault(b, []).append(f'reconciliation:{a}')
        for pid in sorted(pending_ids):
            req.setdefault(pid, []).append('pending-registry')
        return req

    runs_lexical = runs_dir
    runs_resolved = runs_dir if runs_dir.is_symlink() else runs_dir.resolve()

    if runs_dir.is_symlink():
        blk = {
            'code': 'symlink_runs_dir',
            'path': ['gc', 'runs'],
            'reason': 'runs 目录是符号链接，已阻断 runs 与 sources 清理。',
        }
        if selected:
            blockers.append(blk)
        else:
            warnings.append({'code': blk['code'], 'path': blk['path'], 'reason': blk['reason']})
        sources_blocked_reasons.append(blk)
        return actions, overview, protected_snapshot, warnings, blockers, sources_blocked_reasons, {
            'live_required_by': _base_live_required_by(),
            'has_unreadable_runs': True,
            'runs_dir_lexical': runs_lexical,
            'runs_dir_resolved': runs_resolved,
            'managed_fps': managed_fps,
            'matched_managed_paths': set(),
            'surviving_runs': [],
        }

    if runs_dir.exists() and not runs_dir.is_dir():
        blk = {
            'code': 'invalid_runs_dir',
            'path': ['gc', 'runs'],
            'reason': 'runs 路径不是目录，已阻断 runs 与 trash 清理。',
        }
        if selected:
            blockers.append(blk)
        else:
            warnings.append({'code': blk['code'], 'path': blk['path'], 'reason': blk['reason']})
        sources_blocked_reasons.append(blk)
        return actions, overview, protected_snapshot, warnings, blockers, sources_blocked_reasons, {
            'live_required_by': _base_live_required_by(),
            'has_unreadable_runs': True,
            'runs_dir_lexical': runs_lexical,
            'runs_dir_resolved': runs_resolved,
            'managed_fps': managed_fps,
            'matched_managed_paths': set(),
            'surviving_runs': [],
        }

    if not runs_dir.is_dir():
        if selected:
            blockers.extend(runs_blocked_reasons)
        else:
            for blk in runs_blocked_reasons:
                warnings.append({'code': blk['code'], 'path': blk.get('path', []), 'reason': blk['reason']})
        return actions, overview, protected_snapshot, warnings, blockers, sources_blocked_reasons, {
            'live_required_by': _base_live_required_by(),
            'has_unreadable_runs': bool(runs_blocked_reasons),
            'runs_dir_lexical': runs_lexical,
            'runs_dir_resolved': runs_resolved,
            'managed_fps': managed_fps,
            'matched_managed_paths': set(),
            'surviving_runs': [],
        }

    valid_runs = {}
    corrupt_runs = {}
    unknown_entries = []

    for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
        if is_macos_finder_ds_store(entry):
            warnings.append({
                'code': 'macos_ds_store_ignored',
                'path': ['gc', 'runs', entry.name],
                'reason': '忽略 runs 中的 macOS Finder .DS_Store 隐藏文件（已通过 Bud1 魔数校验，未自动删除）。',
            })
            continue
        if entry.is_symlink() or not entry.is_dir() or not _RUN_ID_RE.fullmatch(entry.name):
            unknown_entries.append(entry.name)
            corrupt_runs[entry.name] = 'non_standard_or_symlink'
            warnings.append({
                'code': 'unknown_run_entry',
                'path': ['gc', 'runs', entry.name],
                'reason': f'runs 中存在非标准条目或符号链接：{entry.name}，永久受保护，请人工核查。',
            })
            if entry.is_symlink():
                runs_blocked_reasons.append({
                    'code': 'symlink_run_entry',
                    'path': ['gc', 'runs', entry.name],
                    'reason': f'runs/{entry.name} 是符号链接，已阻断 runs 清理。',
                })
            continue

        overview['total'] += 1
        journal_path = entry / 'journal.json'
        try:
            if journal_path.is_symlink():
                raise ValueError('Journal cannot be a symlink')
            journal = _validate_gc_journal(read_journal(journal_path), journal_path)
            journal_sha = _file_sha256(journal_path)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            corrupt_runs[entry.name] = str(exc)
            overview['corrupt'].append({'run_id': entry.name, 'reason': str(exc)})
            warnings.append({
                'code': 'corrupt_run_journal',
                'path': ['gc', 'runs', entry.name],
                'reason': f'运行记录 {entry.name} 无法读取或校验失败，永久受保护并阻断 runs 清理，请人工检查。',
            })
            continue

        status = journal['status']
        proc = owner_status(journal.get('owner'))
        remaining = [
            row for row in journal['operations']
            if row.get('status') in ('started', 'applied', 'recovery_conflict')
        ]
        try:
            reconciled = reconciliation(journal_path)
        except (OSError, ValueError, TypeError) as exc:
            corrupt_runs[entry.name] = f'reconciliation_error:{exc}'
            overview['corrupt'].append({'run_id': entry.name, 'reason': str(exc)})
            runs_blocked_reasons.append({
                'code': 'corrupt_run_reconciliation',
                'path': ['gc', 'runs', entry.name],
                'reason': f'运行 {entry.name} 的核对记录校验失败（{exc}），已阻断 runs 清理。',
            })
            continue

        # Pre-check directory safety BEFORE transitive closure so unsafe runs become Tier 0
        # AND their dependencies are protected by transitive closure!
        dir_safe = True
        dir_unsafe_reason = None
        dir_fingerprint = None
        dir_files = 0
        dir_bytes = 0
        try:
            dir_fingerprint, dir_files, dir_bytes = directory_content_sha256(entry)
        except (OSError, ValueError) as exc:
            dir_safe = False
            dir_unsafe_reason = str(exc)

        valid_runs[entry.name] = {
            'run_id': entry.name,
            'dir': entry,
            'journal_path': journal_path,
            'journal': journal,
            'journal_sha256': journal_sha,
            'status': status,
            'process': proc,
            'remaining': remaining,
            'reconciled': reconciled,
            'created_at': journal['created_at'],
            'updated_at': journal.get('updated_at') or journal['created_at'],
            'created_dt': _parse_iso_utc(journal['created_at']),
            'updated_dt': _parse_iso_utc(journal.get('updated_at') or journal['created_at']),
            'scope_key': tuple(sorted(str(s) for s in journal['scopes'])),
            'dir_safe': dir_safe,
            'dir_unsafe_reason': dir_unsafe_reason,
            'dir_fingerprint': dir_fingerprint,
            'dir_files': dir_files,
            'dir_bytes': dir_bytes,
        }

    # Build Tier 0 seed set (strict allowlist for Tier 1: only valid terminal runs with exited owner & safe dir)
    tier0_ids = set(corrupt_runs) | set(rec_protected_ids) | set(pending_ids)
    for rid, info in valid_runs.items():
        if not info['dir_safe']:
            tier0_ids.add(rid)
            warnings.append({
                'code': 'unsafe_run_directory',
                'path': ['gc', 'runs', rid],
                'reason': f"运行目录 {rid} 含符号链接或不可读文件（{info['dir_unsafe_reason']}），永久受保护并展开其依赖。",
            })
        protected_non_terminal, _ = _is_run_protected_non_terminal(
            info['journal'], info['process'], info['reconciled'],
        )
        if protected_non_terminal:
            tier0_ids.add(rid)
            overview['non_terminal'].append({
                'run_id': rid,
                'status': info['status'],
                'process': info['process'],
                'remaining': len(info['remaining']),
                'updated_at': info['updated_at'],
                'hint': f'claude-config runs --run {rid}',
            })
            warnings.append({
                'code': 'non_terminal_run_protected',
                'path': ['gc', 'runs', rid],
                'reason': (
                    f"受保护的运行 {rid}（status={info['status']}, process={info['process']}, "
                    f"remaining={len(info['remaining'])}）；活跃进程或非终态运行不会被删除，请运行 claude-config runs --run {rid} 查看。"
                ),
            })
        else:
            overview['terminal'] += 1

    # Protect latest applied run matching each current managed/*.json and managed-apps/*.json baseline.
    # Reuse recovery.py snapshot semantics: fall back to verified expected_after when `after` is omitted.
    matched_managed_paths = set()
    for managed_path, expected_fp in managed_fps.items():
        matching = []
        for rid, info in valid_runs.items():
            if info['status'] != 'applied':
                continue
            for op in info['journal'].get('operations', []):
                op_path = op.get('path')
                if not isinstance(op_path, str):
                    continue
                try:
                    resolved_op = str(Path(op_path).resolve())
                except OSError:
                    resolved_op = op_path
                op_result = op['after'] if 'after' in op else op.get('expected_after')
                if (
                    resolved_op == managed_path
                    and op.get('status') in ('applied', 'started', 'recovery_conflict')
                    and op_result == expected_fp
                ):
                    matching.append(info)
                    break
        if matching:
            matching.sort(key=lambda r: (r['created_dt'], r['updated_dt'], r['run_id']), reverse=True)
            tier0_ids.add(matching[0]['run_id'])
            matched_managed_paths.add(managed_path)

    # Build Tier 1 per-scope top-K seed set
    by_scope = {}
    for rid, info in valid_runs.items():
        if rid in tier0_ids:
            continue
        by_scope.setdefault(info['scope_key'], []).append(info)

    tier1_kept = set()
    for scope_runs in by_scope.values():
        scope_runs.sort(key=lambda r: (r['created_dt'], r['updated_dt'], r['run_id']), reverse=True)
        for info in scope_runs[:keep_runs]:
            tier1_kept.add(info['run_id'])

    # Build dependency graph helper
    rec_adj = {}
    for a, b in rec_pairs:
        rec_adj.setdefault(a, set()).add(b)
        rec_adj.setdefault(b, set()).add(a)

    def extract_dependencies(rid):
        deps = set(rec_adj.get(rid, ()))
        info = valid_runs.get(rid)
        if info is None:
            return sorted(deps)
        journal = info['journal']
        orig_run = journal.get('original_run')
        if isinstance(orig_run, str) and _RUN_ID_RE.fullmatch(orig_run) and orig_run != rid:
            deps.add(orig_run)
        for op in journal.get('operations', []):
            dep = _extract_run_id_from_path(op.get('path'), runs_lexical, runs_resolved)
            if dep is not None and dep != rid:
                deps.add(dep)
        return sorted(deps)

    # 3-State Fail-Closed Fixed-Point Transitive Closure
    seed_ids = set(tier0_ids) | set(tier1_kept)
    retained = set(seed_ids)
    queue = sorted(seed_ids)
    closure_added = {}

    while queue:
        current = queue.pop(0)
        if current in corrupt_runs:
            runs_blocked_reasons.append({
                'code': 'unreadable_retained_run',
                'path': ['gc', 'runs', current],
                'reason': f'保留的运行目录 {current} 无法解析（{corrupt_runs[current]}），Fail-Closed 阻断 runs 与 sources 清理。',
            })
            sources_blocked_reasons.append({
                'code': 'unreadable_retained_run',
                'path': ['gc', 'runs', current],
                'reason': f'保留的运行目录 {current} 无法解析，阻断 sources 清理。',
            })
            continue
        if current not in valid_runs:
            # Referenced by reconciliation or pending registry, but absent on disk
            overview['broken_recovery_chains'].append({'from': 'metadata', 'missing_run': current})
            rec_hints = []
            for peer_id in sorted(rec_adj.get(current, ())):
                peer_info = valid_runs.get(peer_id)
                rec_info = peer_info.get('reconciled') if peer_info else None
                if isinstance(rec_info, dict) and rec_info.get('outcome') == 'preserved_later_verified_management':
                    rec_hints.append(
                        f'（{peer_id} 已完成历史核对 preserved_later_verified_management；'
                        f'若确认无需保留该历史失败记录，可人工归档 runs/{peer_id} 与 run-reconciliations/{peer_id}.json 后重跑 GC）'
                    )
            hint_suffix = ''.join(rec_hints)
            warnings.append({
                'code': 'broken_recovery_chain',
                'path': ['gc', 'runs', current],
                'reason': f'恢复或核对元数据引用的历史运行 {current} 已不在磁盘上（恢复链残缺），已保守阻断 sources 与 baselines 清理。{hint_suffix}',
            })
            sources_blocked_reasons.append({
                'code': 'missing_run_dependency_for_reachability',
                'path': ['gc', 'runs', current],
                'reason': f'缺失历史运行 {current}，无法完整证明源码与资源基线可达性，阻断 sources 与 baselines 清理。{hint_suffix}',
            })
            continue

        for dep in extract_dependencies(current):
            if dep in valid_runs:
                if dep not in retained:
                    retained.add(dep)
                    queue.append(dep)
                    closure_added[dep] = current
            elif dep in corrupt_runs or (runs_dir / dep).exists() or (runs_dir / dep).is_symlink():
                retained.add(dep)
                runs_blocked_reasons.append({
                    'code': 'unreadable_run_dependency',
                    'path': ['gc', 'runs', dep],
                    'reason': f'保留运行 {current} 依赖的 run {dep} 损坏或为符号链接，Fail-Closed 阻断 runs 与 sources 清理。',
                })
                sources_blocked_reasons.append({
                    'code': 'unreadable_run_dependency',
                    'path': ['gc', 'runs', dep],
                    'reason': f'保留运行 {current} 依赖的 run {dep} 损坏，阻断 sources 清理。',
                })
            else:
                # Confirmed missing on disk: report broken_recovery_chain, keep current protected, block sources
                overview['broken_recovery_chains'].append({'from': current, 'missing_run': dep})
                rec_info = valid_runs[current].get('reconciled')
                reconciled_hint = ''
                if isinstance(rec_info, dict) and rec_info.get('outcome') == 'preserved_later_verified_management':
                    reconciled_hint = (
                        f'（{current} 已完成历史核对 preserved_later_verified_management；'
                        f'若确认无需保留该历史失败记录，可人工归档 runs/{current} 与 run-reconciliations/{current}.json 后重跑 GC）'
                    )
                warnings.append({
                    'code': 'broken_recovery_chain',
                    'path': ['gc', 'runs', current],
                    'reason': f'保留运行 {current} 引用的历史运行 {dep} 已不存在（恢复链残缺）；保留 {current} 并保守阻断 sources 与 baselines 清理。{reconciled_hint}',
                })
                sources_blocked_reasons.append({
                    'code': 'missing_run_dependency_for_reachability',
                    'path': ['gc', 'runs', dep],
                    'reason': f'保留运行 {current} 依赖的历史运行 {dep} 缺失，无法证明其历史配置引用，阻断 sources 与 baselines 清理。{reconciled_hint}',
                })

    overview['retained'] = len([rid for rid in retained if rid in valid_runs])
    overview['protected_by_closure'] = [
        {'run_id': dep, 'referenced_by': ref} for dep, ref in sorted(closure_added.items())
    ]

    for rid in sorted(retained):
        if rid in valid_runs:
            protected_snapshot.append({
                'run_id': rid,
                'status': valid_runs[rid]['status'],
                'journal_sha256': valid_runs[rid]['journal_sha256'],
            })
        elif rid in corrupt_runs:
            protected_snapshot.append({'run_id': rid, 'state': 'corrupt'})
        else:
            protected_snapshot.append({'run_id': rid, 'state': 'missing'})

    # Deduplicate blockers
    seen_blk = set()
    unique_runs_blockers = []
    for blk in runs_blocked_reasons:
        key = (blk['code'], tuple(blk.get('path', [])), blk['reason'])
        if key not in seen_blk:
            seen_blk.add(key)
            unique_runs_blockers.append(blk)

    if selected:
        blockers.extend(unique_runs_blockers)
    else:
        for blk in unique_runs_blockers:
            warnings.append({'code': blk['code'], 'path': blk.get('path', []), 'reason': blk['reason']})

    # Build unified protection-root map across ALL live runs, reconciliations, and global pending registry
    # (used both for topological staging order AND to forbid resume_purge of any staged run still required).
    live_dep_map = {rid: extract_dependencies(rid) for rid in valid_runs}
    live_required_by = _base_live_required_by()
    for rid, deps in live_dep_map.items():
        for dep in deps:
            live_required_by.setdefault(dep, []).append(rid)

    # Only schedule candidate run deletions when runs category is selected and unblocked
    # Note: directory safety and recursive SHA-256 were already verified before closure!
    if selected and not unique_runs_blockers:
        for rid, info in sorted(valid_runs.items()):
            if rid in retained:
                continue
            actions.append({
                'category': 'runs',
                'action': 'delete',
                'relative_path': f'runs/{rid}',
                'path': str(info['dir'].resolve()),
                'run_id': rid,
                'logical_bytes': info['dir_bytes'],
                'files': info['dir_files'],
                'fingerprint': info['dir_fingerprint'],
                'depends_on': live_dep_map.get(rid, []),
            })

    # Every valid run that will survive this GC plan must contribute its `.before` backups
    # to sources/releases reachability. When `runs` are NOT being deleted in this plan,
    # ALL valid runs currently on disk survive!
    surviving_run_ids = (
        sorted(rid for rid in retained if rid in valid_runs)
        if (selected and not unique_runs_blockers)
        else sorted(valid_runs)
    )
    runs_meta = {
        'live_required_by': live_required_by,
        'has_unreadable_runs': bool(corrupt_runs or unique_runs_blockers),
        'runs_dir_lexical': runs_lexical,
        'runs_dir_resolved': runs_resolved,
        'managed_fps': managed_fps,
        'matched_managed_paths': matched_managed_paths,
        'surviving_runs': [valid_runs[rid] for rid in surviving_run_ids],
    }
    return actions, overview, protected_snapshot, warnings, blockers, sources_blocked_reasons, runs_meta


def _inspect_sources_readonly(state_root):
    """Read-only Phase 1A inspection of .state/sources using `git --no-optional-locks`."""
    sources_dir = state_root / 'sources'
    overview = {
        'checked': True,
        'checkouts': 0,
        'dirty_or_invalid': 0,
        'write_enabled': False,
        'note': 'Phase 1D 启用 sources/releases 可达性清理；当前仅只读检查且不修改 Git 索引。',
    }
    if sources_dir.is_symlink() or not sources_dir.is_dir():
        return overview
    for repo_dir in sorted(sources_dir.iterdir(), key=lambda p: p.name):
        if repo_dir.is_symlink() or not repo_dir.is_dir():
            continue
        for commit_dir in sorted(repo_dir.iterdir(), key=lambda p: p.name):
            if commit_dir.is_symlink() or not commit_dir.is_dir():
                continue
            if not _COMMIT_RE.fullmatch(commit_dir.name):
                continue
            overview['checkouts'] += 1
            res = git_readonly(commit_dir, 'status', '--porcelain', '--untracked-files=all', '--ignored')
            if res.returncode != 0 or res.stdout.strip():
                overview['dirty_or_invalid'] += 1
    return overview


def _scan_strings_for_baselines(obj, reachable_shas):
    """Recursively extract referenced <64-hex>.bin baseline digests from structured JSON/journal data."""
    if isinstance(obj, str):
        if _BASELINE_BIN_RE.fullmatch(obj):
            reachable_shas.add(obj[:-4].lower())
        else:
            m = _BASELINE_PATH_REF_RE.search(obj)
            if m is not None:
                reachable_shas.add(m.group(1).lower())
            elif 'resource-baselines' in obj:
                for m2 in _BASELINE_TEXT_REF_RE.finditer(obj):
                    reachable_shas.add(m2.group(1).lower())
    elif isinstance(obj, dict):
        for v in obj.values():
            _scan_strings_for_baselines(v, reachable_shas)
    elif isinstance(obj, list):
        for v in obj:
            _scan_strings_for_baselines(v, reachable_shas)


def _is_managed_op(op, state_root):
    owner = op.get('owner')
    if owner in ('managed-baseline', 'app-managed-baseline', 'profile-managed-state', 'app-managed-state'):
        return True
    op_path = op.get('path')
    if not isinstance(op_path, str):
        return False
    p = Path(op_path)
    for sub in ('managed', 'managed-apps'):
        sub_lex = state_root / sub
        try:
            if p.is_relative_to(sub_lex):
                return True
        except ValueError:
            pass
        try:
            if sub_lex.exists() and p.resolve().is_relative_to(sub_lex.resolve()):
                return True
        except OSError:
            pass
    return False


def _plan_baselines_gc(
    state_root,
    *,
    surviving_runs,
    upstream_blockers,
    selected,
    has_pending_trash,
    trash_blockers,
    trash_selected,
    has_resumable_trash,
):
    """Build a Fail-Closed reachability set and single batched action for orphaned resource-baselines/*.bin."""
    overview = {
        'checked': True,
        'total': 0,
        'reachable': 0,
        'orphans': 0,
        'orphan_bytes': 0,
        'unknown_or_corrupt': 0,
        'write_enabled': True,
        'selected': bool(selected),
        'note': '按当前管理态、全部存活 runs（含 .before 备份）与 resource-reviews 执行 Fail-Closed 可达性校验，批次清理孤立 .bin。',
    }
    actions = []
    warnings = []
    blockers = []
    root_fingerprints = {}
    reachable_shas = set()
    targets = []

    for blk in (upstream_blockers or ()):
        blockers.append(dict(blk))

    if selected and has_pending_trash:
        if trash_blockers:
            for blk in trash_blockers:
                blockers.append(dict(blk))
        elif trash_selected and has_resumable_trash:
            warnings.append({
                'code': 'pending_gc_trash_defers_baselines',
                'path': ['gc', 'baselines'],
                'reason': '存在待收尾的 .gc-trash 事务；本次仅先续删残留事务，完成后再规划新的 baselines 清理。',
            })
            overview['checked'] = False
            overview['deferred_by_trash'] = True
            overview['note'] = '存在待收尾的 .gc-trash 事务，已推迟资源基线扫描与清理。'
            return {
                'actions': [],
                'targets': [],
                'overview': overview,
                'warnings': warnings,
                'blockers': [],
                'root_fingerprints': {},
            }
        else:
            blockers.append({
                'code': 'pending_gc_trash_blocks_baselines',
                'path': ['gc', 'baselines'],
                'reason': '存在未完成的 .gc-trash 事务；请先运行 claude-config gc --only trash 完成或排查残留事务，再规划 baselines 清理。',
            })

    # Root 1: current managed/*.json & managed-apps/*.json
    for sub in ('managed', 'managed-apps'):
        mdir = state_root / sub
        if mdir.is_symlink():
            blockers.append({
                'code': f'symlink_{sub}_dir',
                'path': ['gc', sub],
                'reason': f'{sub} 目录是符号链接，已阻断 baselines 清理。',
            })
            continue
        if mdir.exists() and not mdir.is_dir():
            blockers.append({
                'code': f'invalid_{sub}_dir',
                'path': ['gc', sub],
                'reason': f'{sub} 路径不是目录，已阻断 baselines 清理。',
            })
            continue
        if not mdir.is_dir():
            continue
        try:
            entries = sorted(mdir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            blockers.append({
                'code': f'unreadable_{sub}_dir',
                'path': ['gc', sub],
                'reason': f'无法读取 {sub} 目录（{exc}），已阻断 baselines 清理。',
            })
            continue
        for entry in entries:
            if is_macos_finder_ds_store(entry):
                continue
            if entry.is_symlink():
                blockers.append({
                    'code': f'symlink_{sub}_file',
                    'path': ['gc', sub, entry.name],
                    'reason': f'{sub}/{entry.name} 是符号链接，已阻断 baselines 清理。',
                })
                continue
            if not entry.is_file() or not entry.name.endswith('.json'):
                continue
            try:
                raw = entry.read_bytes()
                doc = parse_json(raw)
                _validate_managed_state_doc(sub, doc)
                root_fingerprints[f'baselines:{sub}/{entry.name}'] = hashlib.sha256(raw).hexdigest()
                _scan_strings_for_baselines(doc, reachable_shas)
            except (OSError, ValueError, TypeError) as exc:
                blockers.append({
                    'code': f'corrupt_{sub}_file',
                    'path': ['gc', sub, entry.name],
                    'reason': f'{sub}/{entry.name} JSON 损坏或 schema 校验失败（{exc}），已阻断 baselines 清理。',
                })

    # Root 2: ALL surviving runs (journal operations + managed/managed-apps `.before` backups)
    for run_info in sorted((surviving_runs or []), key=lambda r: r['run_id']):
        rid = run_info['run_id']
        run_dir = Path(run_info['dir']).resolve()
        journal = run_info['journal']
        ops = journal.get('operations', [])
        _scan_strings_for_baselines(ops, reachable_shas)
        for op in ops:
            if not isinstance(op, dict) or op.get('status') in ('planned', 'unchanged'):
                continue
            if not _is_managed_op(op, state_root):
                continue
            before = op.get('before')
            if not isinstance(before, dict) or not before.get('exists'):
                continue
            backup_raw = op.get('backup')
            if not isinstance(backup_raw, str) or not backup_raw:
                blockers.append({
                    'code': 'corrupt_retained_run_backup',
                    'path': ['gc', 'runs', rid],
                    'reason': f'存活运行 {rid} 的管理态变更缺少 .before 备份路径，已阻断 baselines 清理。',
                })
                continue
            backup_path = Path(backup_raw)
            if not backup_path.is_absolute():
                backup_path = run_dir / backup_path
            try:
                if backup_path.is_symlink() or not backup_path.is_file():
                    raise ValueError('backup file missing or symlink')
                if backup_path.parent.resolve() != run_dir:
                    raise ValueError('backup file escapes run directory')
                raw = backup_path.read_bytes()
                actual_sha = hashlib.sha256(raw).hexdigest()
                if actual_sha != before.get('sha256'):
                    raise ValueError('backup sha256 mismatch')
                doc = parse_json(raw)
                _scan_strings_for_baselines(doc, reachable_shas)
                root_fingerprints[f'baselines:run:{rid}:{backup_path.name}'] = actual_sha
            except (OSError, ValueError, TypeError) as exc:
                blockers.append({
                    'code': 'corrupt_retained_run_backup',
                    'path': ['gc', 'runs', rid],
                    'reason': f'存活运行 {rid} 的管理态 .before 备份校验失败（{exc}），已阻断 baselines 清理。',
                })

    # Root 3: resource-reviews/ defensive scan
    reviews_dir = state_root / 'resource-reviews'
    if reviews_dir.is_symlink():
        blockers.append({
            'code': 'symlink_resource_reviews_dir',
            'path': ['gc', 'resource-reviews'],
            'reason': 'resource-reviews 目录是符号链接，已阻断 baselines 清理。',
        })
    elif reviews_dir.exists() and not reviews_dir.is_dir():
        blockers.append({
            'code': 'invalid_resource_reviews_dir',
            'path': ['gc', 'resource-reviews'],
            'reason': 'resource-reviews 路径不是目录，已阻断 baselines 清理。',
        })
    elif reviews_dir.is_dir():
        review_fps = []
        try:
            def _raise_walk_err(exc):
                raise exc
            for parent, dirs, files in os.walk(reviews_dir, followlinks=False, onerror=_raise_walk_err):
                parent_path = Path(parent)
                dirs.sort()
                files.sort()
                for d in dirs:
                    if (parent_path / d).is_symlink():
                        raise ValueError(f'symlink directory in resource-reviews: {d}')
                for fn in files:
                    fpath = parent_path / fn
                    if is_macos_finder_ds_store(fpath):
                        continue
                    if fpath.is_symlink() or not fpath.is_file():
                        raise ValueError(f'symlink or non-regular file in resource-reviews: {fn}')
                    st = fpath.lstat()
                    rel = fpath.relative_to(reviews_dir).as_posix()
                    review_fps.append([rel, st.st_size, _file_sha256(fpath)])
                    if fpath.suffix.lower() in ('.json', '.yaml', '.yml', '.txt', '.md') and st.st_size <= MAX_REPORT_DECOMPRESS_BYTES:
                        txt = fpath.read_text(encoding='utf-8', errors='ignore')
                        for m in _BASELINE_TEXT_REF_RE.finditer(txt):
                            reachable_shas.add(m.group(1).lower())
            if review_fps:
                root_fingerprints['baselines:resource-reviews'] = fingerprint(review_fps)
        except (OSError, ValueError) as exc:
            blockers.append({
                'code': 'unreadable_resource_reviews',
                'path': ['gc', 'resource-reviews'],
                'reason': f'无法安全检查 resource-reviews 目录（{exc}），已阻断 baselines 清理。',
            })

    # Scan resource-baselines/
    baselines_dir = state_root / 'resource-baselines'
    if baselines_dir.is_symlink():
        blockers.append({
            'code': 'symlink_resource_baselines_dir',
            'path': ['gc', 'resource-baselines'],
            'reason': 'resource-baselines 目录是符号链接，已阻断 baselines 清理。',
        })
    elif baselines_dir.exists() and not baselines_dir.is_dir():
        blockers.append({
            'code': 'invalid_resource_baselines_dir',
            'path': ['gc', 'resource-baselines'],
            'reason': 'resource-baselines 路径不是目录，已阻断 baselines 清理。',
        })
    elif baselines_dir.is_dir():
        try:
            entries = sorted(baselines_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            blockers.append({
                'code': 'unreadable_resource_baselines_dir',
                'path': ['gc', 'resource-baselines'],
                'reason': f'无法读取 resource-baselines 目录（{exc}），已阻断 baselines 清理。',
            })
            entries = []
        for entry in entries:
            if is_macos_finder_ds_store(entry):
                continue
            if entry.is_symlink() or not entry.is_file() or not _BASELINE_BIN_RE.fullmatch(entry.name):
                overview['unknown_or_corrupt'] += 1
                warnings.append({
                    'code': 'unknown_baseline_entry',
                    'path': ['gc', 'resource-baselines', entry.name],
                    'reason': f'resource-baselines/{entry.name} 不是标准 64 位 SHA-256 .bin 文件或为符号链接，永久保护。',
                })
                continue
            overview['total'] += 1
            stem = entry.stem.lower()
            if stem in reachable_shas:
                overview['reachable'] += 1
                continue
            try:
                actual_sha = _file_sha256(entry)
                size = entry.lstat().st_size
            except OSError as exc:
                overview['unknown_or_corrupt'] += 1
                warnings.append({
                    'code': 'corrupt_resource_baseline',
                    'path': ['gc', 'resource-baselines', entry.name],
                    'reason': f'不可达资源基线 resource-baselines/{entry.name} 无法读取（{exc}），已保护不删。',
                })
                continue
            if actual_sha != stem:
                overview['unknown_or_corrupt'] += 1
                warnings.append({
                    'code': 'corrupt_resource_baseline',
                    'path': ['gc', 'resource-baselines', entry.name],
                    'reason': f'不可达资源基线 resource-baselines/{entry.name} 内容 SHA-256 与文件名不匹配，已保护不删，请人工核查。',
                })
                continue
            targets.append((f'resource-baselines/{entry.name}', str(entry.resolve()), size, stem))

    targets.sort(key=lambda item: item[0])
    total_orphan_bytes = sum(item[2] for item in targets)
    overview['orphans'] = len(targets)
    overview['orphan_bytes'] = total_orphan_bytes

    # Deduplicate blockers
    unique_blockers = []
    seen_blk = set()
    for blk in blockers:
        key = (blk.get('code'), tuple(blk.get('path', ())), blk.get('reason'))
        if key not in seen_blk:
            seen_blk.add(key)
            unique_blockers.append(blk)

    if selected and not unique_blockers and targets:
        targets_digest = fingerprint([[rel, size, sha] for rel, _, size, sha in targets])
        actions.append({
            'category': 'baselines',
            'action': 'delete_batch',
            'relative_path': 'resource-baselines',
            'path': str(baselines_dir.resolve()),
            'count': len(targets),
            'logical_bytes': total_orphan_bytes,
            'fingerprint': targets_digest,
            'sample_paths': [rel for rel, _, _, _ in targets[:5]],
        })

    return {
        'actions': actions,
        'targets': targets if (selected and not unique_blockers) else [],
        'overview': overview,
        'warnings': warnings,
        'blockers': unique_blockers if selected else [],
        'root_fingerprints': root_fingerprints,
    }


def _build_gc_plan_internal(
    state_root,
    *,
    keep_reports=DEFAULT_KEEP_REPORTS,
    max_report_age_days=DEFAULT_MAX_REPORT_AGE_DAYS,
    compress_reports=False,
    keep_runs=DEFAULT_KEEP_RUNS,
    include_unreferenced_sources=False,
    keep_releases=DEFAULT_KEEP_RELEASES,
    only=None,
    now=None,
    global_root=None,
    config_dir=None,
    machine_path=None,
):
    """Compute a strictly read-only GC plan plus internal non-persisted execution targets."""
    if keep_reports < 0 or max_report_age_days < 0 or keep_runs < 0 or keep_releases < 0:
        raise ValueError('保留数量和天数参数不能为负数。')
    selected_categories = normalize_only_categories(
        only,
        include_unreferenced_sources=include_unreferenced_sources,
    )
    selected_set = set(selected_categories)

    state_root = _check_no_symlink_ancestors(state_root)
    now_ts = time.time() if now is None else (now.timestamp() if isinstance(now, datetime) else float(now))

    storage = storage_summary(state_root, now=now_ts, stale_days=STALE_OTHER_DIR_DAYS)

    report_actions, kept_reports, report_warnings, report_blockers = _inspect_reports(
        state_root,
        keep_reports=keep_reports,
        max_report_age_days=max_report_age_days,
        compress_reports=compress_reports,
        now_ts=now_ts,
        selected='reports' in selected_set,
    )

    # Inspect residual .gc-trash first; any inspection error MUST block runs & trash writes
    # (only independent reports-only GC may downgrade it to a warning).
    trash_inspection_error = None
    try:
        trash_info = inspect_trash_transactions(state_root)
    except (OSError, ValueError, TypeError) as exc:
        trash_inspection_error = exc
        trash_info = {
            'resumable': [],
            'snapshots': [{'tx_id': '*', 'state': 'inspection_failed'}],
            'warnings': [],
            'blockers': [{
                'code': 'gc_trash_inspection_failed',
                'path': ['gc', '.gc-trash'],
                'reason': f'无法检查 .gc-trash 事务目录（{exc}），已阻断 runs 与 trash 清理。',
            }],
        }

    has_pending_trash = bool(trash_info['snapshots'] or trash_info['blockers'] or trash_inspection_error is not None)

    try:
        (
            run_actions,
            runs_overview,
            protected_runs,
            run_warnings,
            run_blockers,
            sources_blocked_reasons,
            runs_meta,
        ) = _inspect_runs(
            state_root,
            keep_runs=keep_runs,
            selected=('runs' in selected_set) and not has_pending_trash,
            global_root=global_root,
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        runs_fail_blk = {
            'code': 'runs_inspection_failed',
            'path': ['gc', 'runs'],
            'reason': f'runs 检查失败（{exc}），已 Fail-Closed 阻断 runs、sources 与 trash 清理。',
        }
        if 'runs' in selected_set or 'trash' in selected_set or 'sources' in selected_set or include_unreferenced_sources:
            run_actions = []
            runs_overview = {'total': 0, 'terminal': 0, 'retained': 0, 'protected_by_closure': [], 'broken_recovery_chains': [], 'non_terminal': [], 'corrupt': [], 'write_enabled': True, 'selected': 'runs' in selected_set, 'note': f'runs 检查异常（{exc}）'}
            protected_runs = []
            run_warnings = []
            run_blockers = [runs_fail_blk] if ('runs' in selected_set or 'trash' in selected_set) else []
            sources_blocked_reasons = [runs_fail_blk]
            runs_meta = {
                'live_required_by': {},
                'has_unreadable_runs': True,
                'runs_dir_lexical': state_root / 'runs',
                'runs_dir_resolved': state_root / 'runs',
                'managed_fps': {},
                'matched_managed_paths': set(),
                'surviving_runs': [],
            }
        else:
            run_actions = []
            runs_overview = {'total': 0, 'terminal': 0, 'retained': 0, 'protected_by_closure': [], 'broken_recovery_chains': [], 'non_terminal': [], 'corrupt': [], 'write_enabled': True, 'selected': False, 'note': f'非选中类别 runs 检查异常（{exc}）'}
            protected_runs = []
            run_warnings = [{
                'code': 'runs_inspection_failed',
                'path': ['gc', 'runs'],
                'reason': f'非选中类别 runs 只读检查异常（{exc}），已忽略以保证当前类别可用。',
            }]
            run_blockers = []
            sources_blocked_reasons = [runs_fail_blk]
            runs_meta = {
                'live_required_by': {},
                'has_unreadable_runs': True,
                'runs_dir_lexical': state_root / 'runs',
                'runs_dir_resolved': state_root / 'runs',
                'managed_fps': {},
                'matched_managed_paths': set(),
                'surviving_runs': [],
            }

    if 'runs' in selected_set and has_pending_trash:
        if trash_info['blockers']:
            for blk in trash_info['blockers']:
                run_blockers.append(blk)
        elif 'trash' in selected_set and trash_info['resumable']:
            # Default multi-category GC: defer new runs planning until residual trash tx is cleanly finished first
            run_warnings.append({
                'code': 'pending_gc_trash_defers_runs',
                'path': ['gc', 'runs'],
                'reason': '存在待收尾的 .gc-trash 事务；本次仅先续删残留事务，完成后再规划新的 runs 清理，避免跨事务冲突。',
            })
        else:
            # User explicitly asked --only runs while pending trash exists (or trash has conflicts/active tx)
            run_blockers.append({
                'code': 'pending_gc_trash_blocks_runs',
                'path': ['gc', 'runs'],
                'reason': '存在未完成的 .gc-trash 事务；请先运行 claude-config gc --only trash 完成或排查残留事务，再规划 runs 清理。',
            })

    trash_actions = []
    trash_blockers = list(trash_info['blockers']) if 'trash' in selected_set else []
    trash_warnings = list(trash_info['warnings'])
    if 'trash' not in selected_set and 'runs' not in selected_set and trash_info['blockers']:
        for blk in trash_info['blockers']:
            trash_warnings.append({'code': blk['code'], 'path': blk.get('path', []), 'reason': blk['reason']})

    has_resumable_source_or_release_trash = (
        'trash' in selected_set
        and any(
            e.get('category') in ('sources', 'releases')
            and e.get('reconciled') in ('ready_to_purge', 'partial_purge_in_trash')
            for tx in trash_info['resumable']
            for e in tx['entries']
        )
    )
    check_sources = include_unreferenced_sources or ('sources' in selected_set)
    source_actions = []
    source_warnings = []
    source_blockers = []
    reachability_roots = {}
    src_plan = None
    if check_sources or has_resumable_source_or_release_trash:
        sources_selected = ('sources' in selected_set) and not has_pending_trash
        if 'sources' in selected_set and has_pending_trash:
            if trash_info['blockers']:
                for blk in trash_info['blockers']:
                    source_blockers.append(blk)
            elif 'trash' in selected_set and trash_info['resumable']:
                source_warnings.append({
                    'code': 'pending_gc_trash_defers_sources',
                    'path': ['gc', 'sources'],
                    'reason': '存在待收尾的 .gc-trash 事务；本次仅先续删残留事务，完成后再规划新的 sources/releases 清理。',
                })
            else:
                source_blockers.append({
                    'code': 'pending_gc_trash_blocks_sources',
                    'path': ['gc', 'sources'],
                    'reason': '存在未完成的 .gc-trash 事务；请先运行 claude-config gc --only trash 完成或排查残留事务，再规划 sources 清理。',
                })
        src_plan = plan_sources_and_releases_gc(
            state_root,
            config_dir=config_dir,
            machine_path=machine_path,
            retained_runs=runs_meta.get('surviving_runs', []),
            keep_releases=keep_releases,
            now_ts=now_ts,
            upstream_blockers=sources_blocked_reasons,
            selected=sources_selected,
            require_config_dir=has_resumable_source_or_release_trash,
        )
        source_actions = src_plan['actions']
        reachability_roots = src_plan['root_fingerprints']
        if check_sources:
            sources_overview = src_plan['overview']
            source_warnings.extend(src_plan['warnings'])
            source_blockers.extend(src_plan['blockers'])
        else:
            sources_overview = {
                'checked': False,
                'checkouts': 0,
                'dirty_or_invalid': 0,
                'write_enabled': True,
                'note': '未启用源码清理；已对残留 .gc-trash 中的源码/发布事务执行可达性与租约保护检查。',
            }
    else:
        sources_overview = {
            'checked': False,
            'checkouts': 0,
            'dirty_or_invalid': 0,
            'write_enabled': True,
            'note': '未启用源码清理；可加 --include-unreferenced-sources 或 --only sources 启用完整可达性图检查。',
        }
    if sources_blocked_reasons:
        sources_overview['blocked_reasons'] = sources_blocked_reasons

    baseline_actions = []
    baseline_targets = []
    baseline_warnings = []
    baseline_blockers = []
    if 'baselines' in selected_set:
        bl_plan = _plan_baselines_gc(
            state_root,
            surviving_runs=runs_meta.get('surviving_runs', []),
            upstream_blockers=sources_blocked_reasons,
            selected=True,
            has_pending_trash=has_pending_trash,
            trash_blockers=trash_info['blockers'],
            trash_selected='trash' in selected_set,
            has_resumable_trash=bool(trash_info['resumable']),
        )
        baseline_actions = bl_plan['actions']
        baseline_targets = bl_plan['targets']
        baselines_overview = bl_plan['overview']
        baseline_warnings.extend(bl_plan['warnings'])
        baseline_blockers.extend(bl_plan['blockers'])
        reachability_roots.update(bl_plan['root_fingerprints'])
    else:
        baselines_overview = {
            'checked': False,
            'total': 0,
            'reachable': 0,
            'orphans': 0,
            'orphan_bytes': 0,
            'unknown_or_corrupt': 0,
            'write_enabled': True,
            'selected': False,
            'note': '未启用资源基线清理；可加 --only baselines 检查并清理不可达的 resource-baselines/*.bin。',
        }

    if 'trash' in selected_set:
        # Unified protection guard: compute transitive dependencies from ALL surviving runs,
        # reconciliations, global pending registry, and unmatched managed baselines into staged
        # runs in .gc-trash, and FORBID resume_purge if any protection root requires a staged run.
        def _staged_run_id(entry):
            if entry.get('reconciled') not in ('ready_to_purge', 'partial_purge_in_trash'):
                return None
            extracted = _extract_run_id_from_path(
                entry.get('original_path'),
                runs_meta['runs_dir_lexical'],
                runs_meta['runs_dir_resolved'],
            )
            if extracted is not None:
                return extracted
            if entry.get('category') == 'runs':
                return Path(entry['original_path']).name
            return None

        unmatched_managed = {
            path: fp
            for path, fp in runs_meta.get('managed_fps', {}).items()
            if path not in runs_meta.get('matched_managed_paths', set())
        }
        has_non_resumable_trash = any(
            snap.get('state') != 'resumable' for snap in trash_info['snapshots']
        )
        staged_deps_by_run_id = {}
        staged_required_roots = {k: list(v) for k, v in runs_meta['live_required_by'].items()}
        tx_entry_blockers = {}

        for tx in trash_info['resumable']:
            tx_dir = Path(tx['tx_dir'])
            tx_issues = []
            for entry in tx['entries']:
                staged_rid = _staged_run_id(entry)
                if staged_rid is None:
                    continue
                staged_journal = tx_dir / entry['trash_name'] / 'journal.json'
                if staged_journal.is_file() and not staged_journal.is_symlink():
                    try:
                        sj = _validate_gc_journal(
                            read_journal(staged_journal),
                            staged_journal,
                            expected_run_dir=runs_meta['runs_dir_resolved'] / staged_rid,
                        )
                        sproc = owner_status(sj.get('owner'))
                        # Check reconciliation at original run location if present
                        orig_journal = runs_meta['runs_dir_resolved'] / staged_rid / 'journal.json'
                        srec = None
                        try:
                            srec = reconciliation(orig_journal) if orig_journal.is_file() else None
                        except (OSError, ValueError, TypeError):
                            srec = None
                        is_non_terminal, _ = _is_run_protected_non_terminal(sj, sproc, srec)
                        if is_non_terminal:
                            tx_issues.append(f'{staged_rid} 为非终态或活跃 run（status={sj["status"]}, process={sproc}）')
                            staged_required_roots.setdefault(staged_rid, []).append('non-terminal-staged')
                        deps = set()
                        orig_r = sj.get('original_run')
                        if isinstance(orig_r, str) and _RUN_ID_RE.fullmatch(orig_r) and orig_r != staged_rid:
                            deps.add(orig_r)
                        for op in sj['operations']:
                            dep = _extract_run_id_from_path(
                                op.get('path'),
                                runs_meta['runs_dir_lexical'],
                                runs_meta['runs_dir_resolved'],
                            )
                            if dep is not None and dep != staged_rid:
                                deps.add(dep)
                            if sj['status'] == 'applied' and unmatched_managed:
                                op_path = op.get('path')
                                if isinstance(op_path, str):
                                    try:
                                        resolved_op = str(Path(op_path).resolve())
                                    except OSError:
                                        resolved_op = op_path
                                    expected_fp = unmatched_managed.get(resolved_op)
                                    op_result = op['after'] if 'after' in op else op.get('expected_after')
                                    if (
                                        expected_fp is not None
                                        and op.get('status') in ('applied', 'started', 'recovery_conflict')
                                        and op_result == expected_fp
                                    ):
                                        staged_required_roots.setdefault(staged_rid, []).append('managed-baseline')
                        staged_deps_by_run_id[staged_rid] = sorted(deps)
                    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                        staged_deps_by_run_id[staged_rid] = None
                        if entry.get('reconciled') == 'ready_to_purge' or unmatched_managed:
                            tx_issues.append(f'{staged_rid} 的 journal 无法通过校验（{exc}）')
                else:
                    staged_deps_by_run_id[staged_rid] = None
                    if entry.get('reconciled') == 'ready_to_purge' or unmatched_managed:
                        tx_issues.append(f'{staged_rid} 缺少可校验的 journal.json')
            if tx_issues:
                tx_entry_blockers[tx['tx_id']] = tx_issues

        # Expand required set transitively across staged runs; Fail-Closed if any required staged run is unreadable!
        required_staged = {}
        unreadable_required_staged = []
        queue_req = list(staged_required_roots.items())
        while queue_req:
            target_rid, holders = queue_req.pop(0)
            if target_rid in required_staged:
                continue
            required_staged[target_rid] = list(holders)
            if target_rid in staged_deps_by_run_id:
                sub_deps = staged_deps_by_run_id[target_rid]
                if sub_deps is None:
                    unreadable_required_staged.append(target_rid)
                else:
                    for dep in sub_deps:
                        if dep not in required_staged:
                            queue_req.append((dep, [f'staged:{target_rid}']))

        for tx in trash_info['resumable']:
            has_runs_in_tx = any(_staged_run_id(e) is not None for e in tx['entries'])
            has_src_or_rel_in_tx = any(
                e.get('category') in ('sources', 'releases')
                and e.get('reconciled') in ('ready_to_purge', 'partial_purge_in_trash')
                for e in tx['entries']
            )
            if has_runs_in_tx and runs_meta['has_unreadable_runs']:
                trash_blockers.append({
                    'code': 'unreadable_runs_block_trash_purge',
                    'path': ['gc', '.gc-trash', tx['tx_id']],
                    'reason': f"存在无法校验的 runs 记录，无法确认残留事务 .gc-trash/{tx['tx_id']} 是否仍被依赖，已阻断续删。",
                })
                continue
            if has_runs_in_tx and has_non_resumable_trash:
                trash_blockers.append({
                    'code': 'non_resumable_trash_blocks_run_purge',
                    'path': ['gc', '.gc-trash', tx['tx_id']],
                    'reason': f"存在冲突、活跃或损坏的 .gc-trash 事务，无法完整证明跨事务恢复依赖，已阻断 .gc-trash/{tx['tx_id']} 续删。",
                })
                continue
            if has_runs_in_tx and unreadable_required_staged:
                trash_blockers.append({
                    'code': 'unreadable_staged_dependency_blocks_purge',
                    'path': ['gc', '.gc-trash', tx['tx_id']],
                    'reason': (
                        f"受保护的暂存 run（{', '.join(unreadable_required_staged[:3])}）缺少可解析 journal，"
                        f"无法展开其传递依赖，已 Fail-Closed 阻断 .gc-trash/{tx['tx_id']} 续删。"
                    ),
                })
                continue
            if tx['tx_id'] in tx_entry_blockers:
                trash_blockers.append({
                    'code': 'unsafe_staged_run_blocks_purge',
                    'path': ['gc', '.gc-trash', tx['tx_id']],
                    'reason': f"残留事务 .gc-trash/{tx['tx_id']} 包含不可安全续删的 run（{'；'.join(tx_entry_blockers[tx['tx_id']][:3])}），已阻断续删。",
                })
                continue
            blocking_refs = []
            for entry in tx['entries']:
                staged_rid = _staged_run_id(entry)
                if staged_rid is not None and staged_rid in required_staged:
                    blocking_refs.append((staged_rid, required_staged[staged_rid]))
            if blocking_refs:
                detail = '；'.join(f"{rid} 被 {', '.join(holders[:3])} 依赖" for rid, holders in blocking_refs[:3])
                trash_blockers.append({
                    'code': 'trash_entry_required_by_existing_run',
                    'path': ['gc', '.gc-trash', tx['tx_id']],
                    'reason': (
                        f"残留事务 .gc-trash/{tx['tx_id']} 中的 run 仍受现存状态保护（{detail}）；"
                        '禁止永久续删，请先将对应目录恢复回 .state/runs/ 或人工确认后再处理。'
                    ),
                })
                continue
            # P0-2 guard: staged sources/releases MUST also pass reachability & lease checks before resume_purge!
            if has_src_or_rel_in_tx:
                if src_plan is None or src_plan['raw_blockers'] or has_non_resumable_trash:
                    trash_blockers.append({
                        'code': 'unreadable_reachability_blocks_trash_purge',
                        'path': ['gc', '.gc-trash', tx['tx_id']],
                        'reason': f"可达性根、租约或历史备份校验未通过，无法证明残留源码/发布事务 .gc-trash/{tx['tx_id']} 不再被引用，已阻断续删。",
                    })
                    continue
                protected_src_refs = []
                for entry in tx['entries']:
                    if entry.get('category') not in ('sources', 'releases') or entry.get('reconciled') not in ('ready_to_purge', 'partial_purge_in_trash'):
                        continue
                    rel_parts = Path(entry['relative_path']).parts
                    orig_resolved = str(Path(entry['original_path']).resolve())
                    if entry['category'] == 'sources':
                        if len(rel_parts) == 3 and rel_parts[2].startswith('.fetch-'):
                            if src_plan['active_leases'] or orig_resolved in src_plan['protected_staging_dirs']:
                                protected_src_refs.append(entry['relative_path'])
                        elif len(rel_parts) == 3:
                            slug_key = (rel_parts[1].lower(), rel_parts[2].lower())
                            if slug_key in src_plan['reachable_slugs'] or orig_resolved in src_plan['pinned_paths']:
                                protected_src_refs.append(entry['relative_path'])
                    elif entry['category'] == 'releases' and len(rel_parts) == 3:
                        rel_commit = rel_parts[2].removeprefix('baseline-').lower()
                        slug_key = (rel_parts[1].lower(), rel_commit)
                        rel_prefix = orig_resolved.rstrip('/') + '/'
                        rec_protected = any(
                            rp == orig_resolved or rp.startswith(rel_prefix)
                            for rp in src_plan['protected_release_records']
                        )
                        if slug_key in src_plan['reachable_slugs'] or rec_protected:
                            protected_src_refs.append(entry['relative_path'])
                if protected_src_refs:
                    trash_blockers.append({
                        'code': 'trash_entry_required_by_reachability',
                        'path': ['gc', '.gc-trash', tx['tx_id']],
                        'reason': (
                            f"残留事务 .gc-trash/{tx['tx_id']} 中的源码/发布记录现已被可达性根或租约引用"
                            f"（{', '.join(protected_src_refs[:3])}）；禁止永久续删，请人工核查恢复。"
                        ),
                    })
                    continue
            trash_actions.append({
                'category': 'gc_trash',
                'action': 'resume_purge',
                'relative_path': tx['relative_path'],
                'path': tx['tx_dir'],
                'tx_id': tx['tx_id'],
                'manifest_path': tx['manifest_path'],
                'logical_bytes': tx['logical_bytes'],
                'fingerprint': tx['fingerprint'],
            })
    elif trash_info['resumable']:
        for tx in trash_info['resumable']:
            trash_warnings.append({
                'code': 'pending_gc_trash_transaction',
                'path': ['gc', '.gc-trash', tx['tx_id']],
                'reason': (
                    f"存在待收尾的 GC 事务 .gc-trash/{tx['tx_id']}（{format_bytes(tx['logical_bytes'])}）；"
                    '可运行 claude-config gc --only trash 审阅并继续清理。'
                ),
            })

    actions = sorted(
        [*report_actions, *run_actions, *source_actions, *baseline_actions, *trash_actions],
        key=lambda row: (row['category'], row['action'], row['relative_path']),
    )
    blockers = []
    seen_blockers = set()
    for blk in (*report_blockers, *run_blockers, *source_blockers, *baseline_blockers, *trash_blockers):
        bkey = (blk.get('code'), tuple(blk.get('path', ())))
        if bkey not in seen_blockers:
            seen_blockers.add(bkey)
            blockers.append(blk)
    warnings = [*report_warnings, *run_warnings, *source_warnings, *baseline_warnings, *trash_warnings]
    for item in storage.get('other_directory_details', []):
        if item.get('stale'):
            warnings.append({
                'code': 'stale_other_directory',
                'path': ['gc', 'other_directories', item['name']],
                'reason': (
                    f"未分类目录 {item['name']} 已 {item['age_days']} 天未修改"
                    f"（{format_bytes(item['logical_bytes'])}，{item['files']} 个文件）；"
                    'GC 永不自动删除，请人工确认后手动移除。'
                ),
            })

    policy = {
        'only': selected_categories,
        'keep_reports': keep_reports,
        'max_report_age_days': max_report_age_days,
        'compress_reports': bool(compress_reports),
        'keep_runs': keep_runs,
        'include_unreferenced_sources': bool(include_unreferenced_sources),
        'keep_releases': keep_releases,
    }
    canonical_state_root = str(state_root.resolve())
    plan_identity = {
        'schema_version': 1,
        'state_root': canonical_state_root,
        'policy': policy,
        'actions': [
            {
                'category': row['category'],
                'action': row['action'],
                'relative_path': row['relative_path'],
                'fingerprint': row['fingerprint'],
            }
            for row in actions
        ],
        'reachability_roots': reachability_roots,
        'protected_runs': protected_runs,
        'pending_transactions': trash_info['snapshots'],
    }
    plan_id = fingerprint(plan_identity)

    checks = [
        {
            'name': 'gc_storage_inventory',
            'status': 'passed',
            'reason': f"已只读盘点状态目录（总计 {format_bytes(storage['total_logical_bytes'])}，自动删除关闭）。",
        }
    ]
    for warn in warnings:
        checks.append({
            'name': warn['code'],
            'status': 'warning',
            'path': warn.get('path', []),
            'reason': warn['reason'],
        })
    for blk in blockers:
        checks.append({
            'name': blk['code'],
            'status': 'blocked',
            'path': blk.get('path', []),
            'code': blk['code'],
            'reason': blk['reason'],
        })

    decisions = []
    results = []
    delete_bytes = 0
    compress_input_bytes = 0
    resume_purge_bytes = 0
    for row in actions:
        if row['action'] == 'delete' and row['category'] == 'reports':
            delete_bytes += row['logical_bytes']
            reason = f'报告同时超出最近 {keep_reports} 份与 {max_report_age_days} 天保留窗口，纳入显式清理计划。'
        elif row['action'] == 'compress':
            compress_input_bytes += row['logical_bytes']
            reason = f'报告位于保留窗口内且晚于最近 {DEFAULT_COMPRESS_AFTER_REPORTS} 份，计划无损压缩为 .json.gz（保留原修改时间）。'
        elif row['action'] == 'delete' and row['category'] == 'runs':
            delete_bytes += row['logical_bytes']
            reason = f'终态运行超出每 scope 最近 {keep_runs} 次保留窗口且未被恢复依赖闭包引用，纳入事务化清理计划。'
        elif row['action'] == 'delete' and row['category'] == 'sources':
            delete_bytes += row['logical_bytes']
            if row.get('staging_dir'):
                reason = '残留的 .fetch-* 暂存目录且当前无活跃租约保护，纳入事务化清理计划。'
            else:
                prov = row.get('provenance', 'legacy_verified_checkout')
                reason = f'不可达源码检出且已通过 6 项正向白名单门禁（{prov}），纳入事务化清理计划。'
        elif row['action'] == 'delete' and row['category'] == 'releases':
            delete_bytes += row['logical_bytes']
            reason = f'发布记录超出最近 {keep_releases} 个与 7 天宽限期且未被任何当前或历史可恢复配置引用，纳入事务化清理计划。'
        elif row['action'] == 'delete_batch' and row['category'] == 'baselines':
            delete_bytes += row['logical_bytes']
            samples = ', '.join(row.get('sample_paths', [])[:3])
            sample_note = f'（样例：{samples}）' if samples else ''
            reason = (
                f"共 {row['count']} 个不可达资源基线 .bin 文件（{format_bytes(row['logical_bytes'])}）"
                f"未被当前管理态、存活 runs 或 resource-reviews 引用，且 SHA-256 与文件名一致，纳入批次清理计划{sample_note}。"
            )
        elif row['action'] == 'resume_purge':
            resume_purge_bytes += row['logical_bytes']
            reason = f"已完成 4 象限崩溃对账且持有进程已退出，纳入显式续删计划（.gc-trash/{row['tx_id']}）。"
        else:
            delete_bytes += row['logical_bytes']
            reason = '纳入显式清理计划。'
        before_summary = {'logical_bytes': row['logical_bytes'], 'sha256': row['fingerprint']}
        if row['action'] == 'delete_batch':
            before_summary['count'] = row['count']
            before_summary['sample_paths'] = row.get('sample_paths', [])
        decisions.append({
            'path': ['gc', row['category'], row['relative_path']],
            'before_exists': True,
            'before': before_summary,
            'incoming_exists': False,
            'incoming': None,
            'after_exists': row['action'] == 'compress',
            'after': {'compressed': True} if row['action'] == 'compress' else None,
            'action': row['action'],
            'policy': 'explicit-retention-gc',
            'policy_origin': 'run_default',
            'reason': reason,
        })
        result_entry = {
            'path': row['path'],
            'owner': f"gc:{row['category']}",
            'action': row['action'],
            'status': 'planned',
        }
        if row['action'] == 'delete_batch':
            result_entry['planned_count'] = row['count']
        results.append(result_entry)

    report_delete_count = sum(1 for row in actions if row['category'] == 'reports' and row['action'] == 'delete')
    compress_count = sum(1 for row in actions if row['action'] == 'compress')
    run_delete_count = sum(1 for row in actions if row['category'] == 'runs' and row['action'] == 'delete')
    source_delete_count = sum(1 for row in actions if row['category'] == 'sources' and row['action'] == 'delete')
    release_delete_count = sum(1 for row in actions if row['category'] == 'releases' and row['action'] == 'delete')
    baseline_delete_count = sum(row.get('count', 0) for row in actions if row['category'] == 'baselines' and row['action'] == 'delete_batch')
    resume_count = sum(1 for row in actions if row['action'] == 'resume_purge')

    plan = {
        'operation': 'gc',
        'plan_id': plan_id,
        'ready': not blockers,
        'checks': checks,
        'decisions': decisions,
        'blockers': blockers,
        'results': results,
        'scope': [['gc', cat] for cat in selected_categories],
        'storage': storage,
        'gc': {
            'policy': policy,
            'phase': '1A+1B+1C+1D+2-baselines',
            'write_enabled_categories': sorted(GC_WRITE_ENABLED_CATEGORIES),
            'actions': actions,
            'counts': {
                'delete': report_delete_count + run_delete_count + source_delete_count + release_delete_count + baseline_delete_count,
                'delete_reports': report_delete_count,
                'delete_runs': run_delete_count,
                'delete_sources': source_delete_count,
                'delete_releases': release_delete_count,
                'delete_baselines': baseline_delete_count,
                'compress': compress_count,
                'resume_purge': resume_count,
                'kept_reports': len(kept_reports),
                'retained_runs': runs_overview['retained'],
            },
            'estimated_delete_bytes': delete_bytes,
            'compress_input_bytes': compress_input_bytes,
            'resume_purge_bytes': resume_purge_bytes,
            'reclaimed_bytes': 0,
            'runs_overview': runs_overview,
            'sources_overview': sources_overview,
            'baselines_overview': baselines_overview,
            'pending_transactions': trash_info['snapshots'],
            'warnings': warnings,
        },
    }
    return plan, {'baseline_targets': baseline_targets}


def build_gc_plan(
    state_root,
    *,
    keep_reports=DEFAULT_KEEP_REPORTS,
    max_report_age_days=DEFAULT_MAX_REPORT_AGE_DAYS,
    compress_reports=False,
    keep_runs=DEFAULT_KEEP_RUNS,
    include_unreferenced_sources=False,
    keep_releases=DEFAULT_KEEP_RELEASES,
    only=None,
    now=None,
    global_root=None,
    config_dir=None,
    machine_path=None,
):
    """Compute a strictly read-only GC plan with action-bound canonical plan_id."""
    plan, _ = _build_gc_plan_internal(
        state_root,
        keep_reports=keep_reports,
        max_report_age_days=max_report_age_days,
        compress_reports=compress_reports,
        keep_runs=keep_runs,
        include_unreferenced_sources=include_unreferenced_sources,
        keep_releases=keep_releases,
        only=only,
        now=now,
        global_root=global_root,
        config_dir=config_dir,
        machine_path=machine_path,
    )
    return plan


def _compress_report_atomic(
    path,
    expected_sha256,
    reports_dir,
    *,
    on_gz_replaced=None,
    on_orig_unlinked=None,
    on_synced=None,
):
    """Losslessly compress a report .json into .json.gz preserving exact timestamps.

    Separates filesystem mutations (os.replace / unlink) from directory fsync callbacks
    so fsync failures never hide an already-published .gz or already-unlinked .json.
    """
    path = Path(path)
    _ensure_within(reports_dir, path)
    st = path.lstat()
    if st.st_size > MAX_REPORT_DECOMPRESS_BYTES:
        raise PlanStale('Report grew beyond safe 64 MiB compression limit', path=path)
    actual_sha = _file_sha256(path)
    if actual_sha != expected_sha256:
        raise PlanStale('Report content changed before compression', path=path, expected=expected_sha256, actual=actual_sha)

    gz_path = path.with_name(path.name + '.gz')
    if gz_path.exists() or gz_path.is_symlink():
        raise PlanStale('Compressed report destination already exists', path=gz_path)

    created_tmp = None
    replaced = False
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.gz.tmp.', dir=str(reports_dir))
        created_tmp = Path(tmp_name)
        os.chmod(created_tmp, 0o600)
        with os.fdopen(fd, 'wb') as raw_out:
            with gzip.GzipFile(filename='', mode='wb', fileobj=raw_out, mtime=0) as gz_out:
                with path.open('rb') as src:
                    for chunk in iter(lambda: src.read(65536), b''):
                        gz_out.write(chunk)
            raw_out.flush()
            os.fsync(raw_out.fileno())
        verified_sha, _ = _gzip_decompressed_sha256(created_tmp)
        if verified_sha != expected_sha256:
            raise ValueError('Compressed report integrity verification failed')
        os.utime(created_tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(created_tmp, gz_path)
        replaced = True
        if on_gz_replaced is not None:
            on_gz_replaced(gz_path)
        sync_directory(reports_dir)
        gz_size = gz_path.lstat().st_size
        saved = max(0, st.st_size - gz_size)
        path.unlink()
        if on_orig_unlinked is not None:
            on_orig_unlinked(gz_path, saved)
        sync_directory(reports_dir)
        if on_synced is not None:
            on_synced(gz_path)
        return gz_path, saved
    finally:
        if created_tmp is not None and not replaced and created_tmp.exists():
            try:
                created_tmp.unlink()
            except OSError:
                pass


def _order_runs_dependents_first(run_actions):
    """Order run deletions so dependent runs (e.g. rollback B) are staged before their dependencies (A)."""
    by_id = {row['run_id']: row for row in run_actions}
    ordered = []
    visited = set()
    visiting = set()

    # If B depends on A, we want B BEFORE A in staging order.
    # Build reverse edges: A -> [B] so visiting A emits B first, or emit after visiting dependents.
    dependents = {rid: [] for rid in by_id}
    for rid, row in by_id.items():
        for dep in row.get('depends_on') or ():
            if dep in dependents:
                dependents[dep].append(rid)

    def visit(rid):
        if rid in visited or rid in visiting:
            return
        visiting.add(rid)
        for child in sorted(dependents.get(rid, ())):
            visit(child)
        visiting.remove(rid)
        visited.add(rid)
        ordered.append(by_id[rid])

    for rid in sorted(by_id):
        visit(rid)
    return ordered


def execute_gc_plan(
    state_root,
    *,
    expect_plan_id,
    keep_reports=DEFAULT_KEEP_REPORTS,
    max_report_age_days=DEFAULT_MAX_REPORT_AGE_DAYS,
    compress_reports=False,
    keep_runs=DEFAULT_KEEP_RUNS,
    include_unreferenced_sources=False,
    keep_releases=DEFAULT_KEEP_RELEASES,
    only=None,
    now=None,
    out=None,
    global_root=None,
    config_dir=None,
    machine_path=None,
):
    """Acquire locks in fixed order (global -> state execution -> storage LOCK_EX), re-verify plan_id, and execute GC."""
    plan_id_matches('0' * 64, expect_plan_id, strict_format=True)
    state_root = _check_no_symlink_ancestors(state_root)
    if not state_root.is_dir():
        _private_path(state_root)

    locks_dir = private_dir(state_root / 'locks')
    if global_root is None:
        global_root = private_dir(Path('/tmp').resolve() / ('claude-config-execution-' + str(os.getuid())))
    else:
        global_root = private_dir(Path(global_root))

    with interruption_handlers(), lock(global_root / 'execution.lock'), lock(locks_dir / 'execution.lock'), storage_lock(state_root, exclusive=True):
        plan, internal = _build_gc_plan_internal(
            state_root,
            keep_reports=keep_reports,
            max_report_age_days=max_report_age_days,
            compress_reports=compress_reports,
            keep_runs=keep_runs,
            include_unreferenced_sources=include_unreferenced_sources,
            keep_releases=keep_releases,
            only=only,
            now=now,
            global_root=global_root,
            config_dir=config_dir,
            machine_path=machine_path,
        )
        if not plan_id_matches(plan['plan_id'], expect_plan_id):
            raise PlanStale(
                '审阅后的 GC 计划已变化；请重新运行 claude-config gc 生成最新计划。',
                expected=expect_plan_id,
                actual=plan['plan_id'],
                phase='expect_plan_id',
            )
        if plan['blockers']:
            if out is not None:
                out.clear()
                out.update(plan)
            raise ValueError('GC preflight blockers prevent execution')

        results = []
        plan['results'] = results
        plan['gc']['reclaimed_bytes'] = 0
        plan['gc']['executed'] = {
            'deleted': 0,
            'deleted_reports': 0,
            'deleted_runs': 0,
            'deleted_sources': 0,
            'deleted_releases': 0,
            'deleted_baselines': 0,
            'compressed': 0,
            'resumed_purges': 0,
        }
        plan['gc']['trash_transactions'] = []
        if out is not None:
            out.clear()
            out.update(plan)

        report_actions = [row for row in plan['gc']['actions'] if row['category'] == 'reports']
        run_actions = [row for row in plan['gc']['actions'] if row['category'] == 'runs']
        baseline_actions = [row for row in plan['gc']['actions'] if row['category'] == 'baselines']
        source_actions = [row for row in plan['gc']['actions'] if row['category'] in ('sources', 'releases')]
        trash_actions = [row for row in plan['gc']['actions'] if row['category'] == 'gc_trash']

        for row in plan['gc']['actions']:
            if row['category'] not in GC_WRITE_ENABLED_CATEGORIES:
                raise ValueError(f"Unsupported GC write category: {row['category']}")

        # 1. Reports (file-level delete / lossless compress; record mutation BEFORE sync_directory)
        reports_dir = state_root / 'reports'
        for row in report_actions:
            target = Path(row['path'])
            if row['action'] == 'delete':
                _ensure_within(reports_dir, target)
                actual_sha = _file_sha256(target)
                if actual_sha != row['fingerprint']:
                    raise PlanStale(
                        'Report changed during GC execution',
                        path=target,
                        expected=row['fingerprint'],
                        actual=actual_sha,
                        phase='execution',
                    )
                size = target.lstat().st_size
                target.unlink()
                res_row = {
                    'path': str(target),
                    'owner': 'gc:reports',
                    'action': 'delete',
                    'status': 'applied',
                    'durability': 'unconfirmed',
                }
                results.append(res_row)
                plan['gc']['reclaimed_bytes'] += size
                plan['gc']['executed']['deleted'] += 1
                plan['gc']['executed']['deleted_reports'] += 1
                try:
                    sync_directory(reports_dir)
                except OSError:
                    res_row['durability'] = 'sync_failed'
                    raise
                res_row.pop('durability', None)
            elif row['action'] == 'compress':
                comp_holder = {'row': None}

                def _on_gz_replaced(gz_path, _holder=comp_holder):
                    res_row = {
                        'path': str(gz_path),
                        'owner': 'gc:reports',
                        'action': 'compress',
                        'status': 'started',
                        'durability': 'unconfirmed',
                    }
                    results.append(res_row)
                    _holder['row'] = res_row

                def _on_orig_unlinked(gz_path, saved, _holder=comp_holder):
                    res_row = _holder['row']
                    if res_row is not None:
                        res_row['status'] = 'applied'
                        res_row['durability'] = 'unconfirmed'
                    plan['gc']['reclaimed_bytes'] += saved
                    plan['gc']['executed']['compressed'] += 1

                def _on_compress_synced(_gz_path, _holder=comp_holder):
                    res_row = _holder['row']
                    if res_row is not None:
                        res_row.pop('durability', None)

                try:
                    _compress_report_atomic(
                        target,
                        row['fingerprint'],
                        reports_dir,
                        on_gz_replaced=_on_gz_replaced,
                        on_orig_unlinked=_on_orig_unlinked,
                        on_synced=_on_compress_synced,
                    )
                except PlanStale as exc:
                    exc.detail['phase'] = 'execution'
                    raise
                except OSError:
                    res_row = comp_holder['row']
                    if res_row is not None and res_row.get('durability') == 'unconfirmed':
                        res_row['durability'] = 'sync_failed'
                    raise
            else:
                raise ValueError(f"Unsupported report GC action: {row['action']}")

        # 2. Residual .gc-trash transactions FIRST (never allow new runs tx to collide with old tx)
        for row in trash_actions:
            tx_record = {
                'tx_id': row['tx_id'],
                'manifest_path': row['manifest_path'],
                'status': 'resuming',
            }
            plan['gc']['trash_transactions'].append(tx_record)
            resumed_rows = {}

            def on_resumed_started(entry, _rows=resumed_rows):
                res_row = {
                    'path': entry['original_path'],
                    'owner': 'gc:gc_trash',
                    'action': 'resume_purge',
                    'status': 'started',
                    'durability': 'unconfirmed',
                }
                results.append(res_row)
                _rows[entry['trash_name']] = res_row

            def on_resumed_partial(entry, removed_bytes, rem_bytes, _still_exists, _rows=resumed_rows):
                if removed_bytes > 0:
                    plan['gc']['reclaimed_bytes'] += removed_bytes
                res_row = _rows.get(entry['trash_name'])
                if res_row is not None:
                    res_row['durability'] = 'partial_delete_unknown' if rem_bytes is None else 'partial_delete'

            def on_resumed_entry(entry, purged_bytes, _rows=resumed_rows):
                plan['gc']['reclaimed_bytes'] += purged_bytes
                plan['gc']['executed']['resumed_purges'] += 1
                res_row = _rows.get(entry['trash_name'])
                if res_row is None:
                    res_row = {
                        'path': entry['original_path'],
                        'owner': 'gc:gc_trash',
                        'action': 'resume_purge',
                        'status': 'applied',
                        'durability': 'unconfirmed',
                    }
                    results.append(res_row)
                    _rows[entry['trash_name']] = res_row
                else:
                    res_row['status'] = 'applied'
                    res_row['durability'] = 'unconfirmed'

            def on_resumed_synced(entry, _rows=resumed_rows):
                res_row = _rows.get(entry['trash_name'])
                if res_row is not None:
                    res_row.pop('durability', None)

            try:
                resume_trash_transaction(
                    state_root,
                    row['tx_id'],
                    row['fingerprint'],
                    on_entry_started=on_resumed_started,
                    on_entry_partial=on_resumed_partial,
                    on_entry_purged=on_resumed_entry,
                    on_entry_synced=on_resumed_synced,
                )
            except OSError:
                for res_row in resumed_rows.values():
                    if res_row.get('durability') == 'unconfirmed':
                        res_row['durability'] = 'sync_failed'
                raise
            tx_record['status'] = 'completed'

        # 3. Runs (topologically ordered dependents-first; transactional WAL staging + purge)
        if run_actions:
            ordered_run_actions = _order_runs_dependents_first(run_actions)
            runs_dir = state_root / 'runs'
            tx = TrashTransaction(state_root, plan['plan_id'], ordered_run_actions)
            manifest_path = tx.begin()
            tx_record = {
                'tx_id': tx.tx_id,
                'manifest_path': str(manifest_path),
                'status': 'staging',
            }
            plan['gc']['trash_transactions'].append(tx_record)

            def verify_run_before_stage(orig, entry):
                _ensure_within(runs_dir, orig)
                actual_fp, _, _ = directory_content_sha256(orig)
                if actual_fp != entry['content_fingerprint']:
                    raise PlanStale(
                        'Run directory changed during GC execution',
                        path=orig,
                        expected=entry['content_fingerprint'],
                        actual=actual_fp,
                        phase='execution',
                    )

            row_by_trash_name = {}
            for idx, row in enumerate(ordered_run_actions):
                def _on_renamed(entry, _trash_path, _row=row):
                    res_row = {
                        'path': _row['path'],
                        'owner': 'gc:runs',
                        'action': 'delete',
                        'status': 'started',
                        'durability': 'unconfirmed',
                    }
                    results.append(res_row)
                    row_by_trash_name[entry['trash_name']] = res_row

                def _on_staged_synced(entry, _trash_path):
                    res_row = row_by_trash_name.get(entry['trash_name'])
                    if res_row is not None:
                        res_row.pop('durability', None)

                try:
                    tx.stage_entry(
                        idx,
                        verify_fn=verify_run_before_stage,
                        on_renamed=_on_renamed,
                        on_synced=_on_staged_synced,
                    )
                except OSError:
                    entry = tx.manifest['entries'][idx]
                    res_row = row_by_trash_name.get(entry['trash_name'])
                    if res_row is not None and res_row.get('durability') == 'unconfirmed':
                        res_row['durability'] = 'sync_failed'
                    raise

            tx_record['status'] = 'purging'

            def on_run_purged(entry):
                res_row = row_by_trash_name.get(entry['trash_name'])
                if res_row is not None:
                    res_row['status'] = 'applied'
                    res_row['durability'] = 'unconfirmed'
                plan['gc']['reclaimed_bytes'] += entry['logical_bytes']
                plan['gc']['executed']['deleted'] += 1
                plan['gc']['executed']['deleted_runs'] += 1

            def on_run_purge_partial(entry, removed_bytes, rem_bytes, _still_exists):
                if removed_bytes > 0:
                    plan['gc']['reclaimed_bytes'] += removed_bytes
                res_row = row_by_trash_name.get(entry['trash_name'])
                if res_row is not None:
                    res_row['durability'] = 'partial_delete_unknown' if rem_bytes is None else 'partial_delete'

            def on_run_purge_synced(entry):
                res_row = row_by_trash_name.get(entry['trash_name'])
                if res_row is not None:
                    res_row.pop('durability', None)

            try:
                tx.purge_staged(
                    on_deleted=on_run_purged,
                    on_synced=on_run_purge_synced,
                    on_partial=on_run_purge_partial,
                )
            except OSError:
                for res_row in row_by_trash_name.values():
                    if res_row.get('durability') == 'unconfirmed':
                        res_row['durability'] = 'sync_failed'
                raise
            tx_record['status'] = 'completed'

        # 4. Sources & Releases (executed AFTER runs; transactional WAL staging + full re-verification under LOCK_EX)
        if source_actions:
            sources_dir = state_root / 'sources'
            releases_dir = state_root / 'releases'
            tx_src = TrashTransaction(state_root, plan['plan_id'], source_actions)
            manifest_path = tx_src.begin()
            tx_src_record = {
                'tx_id': tx_src.tx_id,
                'manifest_path': str(manifest_path),
                'status': 'staging',
            }
            plan['gc']['trash_transactions'].append(tx_src_record)
            action_by_trash = {
                entry['trash_name']: row
                for entry, row in zip(tx_src.manifest['entries'], source_actions)
            }

            def verify_source_or_release_before_stage(orig, entry):
                row = action_by_trash[entry['trash_name']]
                if row['category'] == 'sources':
                    _ensure_within(sources_dir, orig)
                    if row.get('staging_dir'):
                        actual_fp, _, _ = directory_content_sha256(orig)
                    else:
                        try:
                            verified = verify_disposable_checkout(orig, row['slug'], row['commit'], expected_repo=row.get('repo'))
                        except (OSError, ValueError, subprocess.SubprocessError) as exc:
                            raise PlanStale(
                                f'Source checkout failed re-verification before deletion ({exc})',
                                path=orig,
                                expected=entry['content_fingerprint'],
                                actual=None,
                                phase='execution',
                            ) from exc
                        actual_fp = verified['fingerprint']
                else:
                    _ensure_within(releases_dir, orig)
                    actual_fp, _, _ = directory_content_sha256(orig)
                if actual_fp != entry['content_fingerprint']:
                    raise PlanStale(
                        f"{row['category']} directory changed during GC execution",
                        path=orig,
                        expected=entry['content_fingerprint'],
                        actual=actual_fp,
                        phase='execution',
                    )

            src_rows = {}
            for idx, row in enumerate(source_actions):
                def _on_src_renamed(entry, _trash_path, _row=row):
                    res_row = {
                        'path': _row['path'],
                        'owner': f"gc:{_row['category']}",
                        'action': 'delete',
                        'status': 'started',
                        'durability': 'unconfirmed',
                    }
                    results.append(res_row)
                    src_rows[entry['trash_name']] = res_row

                def _on_src_staged_synced(entry, _trash_path):
                    res_row = src_rows.get(entry['trash_name'])
                    if res_row is not None:
                        res_row.pop('durability', None)

                try:
                    tx_src.stage_entry(
                        idx,
                        verify_fn=verify_source_or_release_before_stage,
                        on_renamed=_on_src_renamed,
                        on_synced=_on_src_staged_synced,
                    )
                except OSError:
                    entry = tx_src.manifest['entries'][idx]
                    res_row = src_rows.get(entry['trash_name'])
                    if res_row is not None and res_row.get('durability') == 'unconfirmed':
                        res_row['durability'] = 'sync_failed'
                    raise

            tx_src_record['status'] = 'purging'

            def on_src_purged(entry):
                res_row = src_rows.get(entry['trash_name'])
                if res_row is not None:
                    res_row['status'] = 'applied'
                    res_row['durability'] = 'unconfirmed'
                plan['gc']['reclaimed_bytes'] += entry['logical_bytes']
                plan['gc']['executed']['deleted'] += 1
                if entry['category'] == 'sources':
                    plan['gc']['executed']['deleted_sources'] += 1
                else:
                    plan['gc']['executed']['deleted_releases'] += 1

            def on_src_purge_partial(entry, removed_bytes, rem_bytes, _still_exists):
                if removed_bytes > 0:
                    plan['gc']['reclaimed_bytes'] += removed_bytes
                res_row = src_rows.get(entry['trash_name'])
                if res_row is not None:
                    res_row['durability'] = 'partial_delete_unknown' if rem_bytes is None else 'partial_delete'

            def on_src_purge_synced(entry):
                res_row = src_rows.get(entry['trash_name'])
                if res_row is not None:
                    res_row.pop('durability', None)

            try:
                tx_src.purge_staged(
                    on_deleted=on_src_purged,
                    on_synced=on_src_purge_synced,
                    on_partial=on_src_purge_partial,
                )
            except OSError:
                for res_row in src_rows.values():
                    if res_row.get('durability') == 'unconfirmed':
                        res_row['durability'] = 'sync_failed'
                raise
            tx_src_record['status'] = 'completed'

        # 5. Baselines (batched content-addressed .bin deletion; per-file verify before unlink + single final fsync)
        if baseline_actions:
            baselines_dir = state_root / 'resource-baselines'
            baseline_targets = internal.get('baseline_targets') or []
            row = baseline_actions[0]
            res_row = None
            for _rel_path, abs_path, expected_size, expected_sha in baseline_targets:
                target = Path(abs_path)
                _ensure_within(baselines_dir, target)
                if target.is_symlink() or not target.is_file():
                    raise PlanStale(
                        'Resource baseline target disappeared or became symlink during GC execution',
                        path=target,
                        expected=expected_sha,
                        actual=None,
                        phase='execution',
                    )
                actual_sha = _file_sha256(target)
                if actual_sha != expected_sha:
                    raise PlanStale(
                        'Resource baseline file changed during GC execution',
                        path=target,
                        expected=expected_sha,
                        actual=actual_sha,
                        phase='execution',
                    )
                target.unlink()
                if res_row is None:
                    res_row = {
                        'path': row['path'],
                        'owner': 'gc:baselines',
                        'action': 'delete_batch',
                        'status': 'started',
                        'durability': 'unconfirmed',
                        'planned_count': row['count'],
                        'deleted_count': 0,
                    }
                    results.append(res_row)
                res_row['deleted_count'] += 1
                plan['gc']['reclaimed_bytes'] += expected_size
                plan['gc']['executed']['deleted'] += 1
                plan['gc']['executed']['deleted_baselines'] += 1
            if res_row is not None:
                try:
                    sync_directory(baselines_dir)
                except OSError:
                    res_row['durability'] = 'sync_failed'
                    raise
                res_row['status'] = 'applied'
                res_row.pop('durability', None)

        return plan
