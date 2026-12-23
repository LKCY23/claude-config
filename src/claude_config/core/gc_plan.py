"""Controlled garbage-collection planning and execution for private .state storage.

Phase 1A+1B scope:
- Read-only storage summary, runs anomaly overview, optional read-only sources
  inspection (always using `git --no-optional-locks`), and stale other-directory
  warnings.
- Action-bound canonical `plan_id` contract across all categories.
- Locked `--write --expect-plan-id` execution for `reports` (retention delete
  and lossless `.json.gz` compression preserving original timestamps).
- `runs` deletion (Phase 1C) and `sources`/`releases` deletion (Phase 1D) are
  explicitly gated until their transitive-closure, backup-reachability, and
  coordination-lock protocols land.
"""
from datetime import datetime, timezone
import gzip
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from .diagnostics import STALE_OTHER_DIR_DAYS, format_bytes, storage_summary
from .journal import owner_status, read_journal, reconciliation
from .merge import fingerprint
from .reporting import (
    MAX_REPORT_DECOMPRESS_BYTES,
    _private_path,
    report_id_from_path,
)
from .transaction import (
    PlanStale,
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

GC_PHASE_1B_WRITE_CATEGORIES = frozenset(('reports',))
_COMMIT_RE = re.compile(r'^[0-9a-f]{40}$')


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


def _inspect_reports(state_root, *, keep_reports, max_report_age_days, compress_reports, now_ts):
    reports_dir = state_root / 'reports'
    actions = []
    warnings = []
    blockers = []
    kept = []

    if reports_dir.is_symlink():
        blockers.append({
            'code': 'symlink_reports_dir',
            'path': ['gc', 'reports'],
            'reason': 'reports 目录是符号链接，已阻断报告清理。',
        })
        return actions, kept, warnings, blockers

    if not reports_dir.is_dir():
        return actions, kept, warnings, blockers

    by_id = {}
    for entry in sorted(reports_dir.iterdir(), key=lambda p: p.name):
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

        if keep_by_count or keep_by_age:
            kept.append({
                'report_id': rec['report_id'],
                'relative_path': f'reports/{primary.name}',
                'logical_bytes': rec['size'],
                'compressed': primary.name.endswith('.json.gz'),
            })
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


def _inspect_runs_readonly(state_root):
    """Read-only Phase 1A inventory of runs to surface non-terminal runs and protect identity."""
    runs_dir = state_root / 'runs'
    overview = {
        'total': 0,
        'terminal': 0,
        'non_terminal': [],
        'corrupt': [],
        'write_enabled': False,
        'note': 'Phase 1C 启用 runs 清理；当前仅只读盘点与异常提醒。',
    }
    protected_snapshot = []
    warnings = []

    if runs_dir.is_symlink():
        warnings.append({
            'code': 'symlink_runs_dir',
            'path': ['gc', 'runs'],
            'reason': 'runs 目录是符号链接，已跳过检查。',
        })
        return overview, protected_snapshot, warnings
    if not runs_dir.is_dir():
        return overview, protected_snapshot, warnings

    for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        overview['total'] += 1
        journal_path = entry / 'journal.json'
        try:
            journal = read_journal(journal_path)
            journal_sha = _file_sha256(journal_path)
        except (OSError, ValueError) as exc:
            overview['corrupt'].append({'run_id': entry.name, 'reason': str(exc)})
            protected_snapshot.append({'run_id': entry.name, 'state': 'corrupt'})
            warnings.append({
                'code': 'corrupt_run_journal',
                'path': ['gc', 'runs', entry.name],
                'reason': f'运行记录 {entry.name} 无法读取或校验失败，永久受保护，请人工检查。',
            })
            continue

        status = journal.get('status')
        proc = owner_status(journal.get('owner'))
        remaining = [
            row for row in journal.get('operations', [])
            if row.get('status') in ('started', 'applied', 'recovery_conflict')
        ]
        reconciled = None
        try:
            reconciled = reconciliation(journal_path)
        except (OSError, ValueError):
            reconciled = None

        is_non_terminal = (
            status in ('running', 'interrupted')
            or proc == 'active'
            or (status == 'failed' and bool(remaining) and reconciled is None)
        )
        if is_non_terminal:
            item = {
                'run_id': entry.name,
                'status': status,
                'process': proc,
                'remaining': len(remaining),
                'updated_at': journal.get('updated_at', journal.get('created_at')),
                'hint': f'claude-config runs --run {entry.name}',
            }
            overview['non_terminal'].append(item)
            protected_snapshot.append({'run_id': entry.name, 'status': status, 'journal_sha256': journal_sha})
            warnings.append({
                'code': 'non_terminal_run_protected',
                'path': ['gc', 'runs', entry.name],
                'reason': f'受保护的非终态运行 {entry.name}（status={status}, process={proc}, remaining={len(remaining)}）；请运行 claude-config runs --run {entry.name} 排查。',
            })
        else:
            overview['terminal'] += 1

    return overview, protected_snapshot, warnings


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


def _snapshot_pending_transactions(state_root):
    trash_root = state_root / '.gc-trash'
    if trash_root.is_symlink() or not trash_root.is_dir():
        return []
    snapshots = []
    for entry in sorted(trash_root.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        manifest = entry / 'manifest.json'
        if manifest.is_file() and not manifest.is_symlink():
            snapshots.append({'tx_id': entry.name, 'manifest_sha256': _file_sha256(manifest)})
        else:
            snapshots.append({'tx_id': entry.name, 'manifest_sha256': None})
    return snapshots


def build_gc_plan(
    state_root,
    *,
    keep_reports=DEFAULT_KEEP_REPORTS,
    max_report_age_days=DEFAULT_MAX_REPORT_AGE_DAYS,
    compress_reports=False,
    keep_runs=DEFAULT_KEEP_RUNS,
    include_unreferenced_sources=False,
    keep_releases=DEFAULT_KEEP_RELEASES,
    now=None,
):
    """Compute a strictly read-only GC plan with action-bound canonical plan_id."""
    if keep_reports < 0 or max_report_age_days < 0 or keep_runs < 0 or keep_releases < 0:
        raise ValueError('保留数量和天数参数不能为负数。')
    state_root = _check_no_symlink_ancestors(state_root)
    now_ts = time.time() if now is None else (now.timestamp() if isinstance(now, datetime) else float(now))

    storage = storage_summary(state_root, now=now_ts, stale_days=STALE_OTHER_DIR_DAYS)
    report_actions, kept_reports, report_warnings, report_blockers = _inspect_reports(
        state_root,
        keep_reports=keep_reports,
        max_report_age_days=max_report_age_days,
        compress_reports=compress_reports,
        now_ts=now_ts,
    )
    runs_overview, protected_runs, run_warnings = _inspect_runs_readonly(state_root)
    sources_overview = (
        _inspect_sources_readonly(state_root)
        if include_unreferenced_sources
        else {
            'checked': False,
            'checkouts': 0,
            'dirty_or_invalid': 0,
            'write_enabled': False,
            'note': '未启用源码清理；可加 --include-unreferenced-sources 进行只读检查（实际清理将于 Phase 1D 开放）。',
        }
    )
    pending_transactions = _snapshot_pending_transactions(state_root)

    actions = sorted(report_actions, key=lambda row: (row['category'], row['action'], row['relative_path']))
    warnings = [*report_warnings, *run_warnings]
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
        'keep_reports': keep_reports,
        'max_report_age_days': max_report_age_days,
        'compress_reports': bool(compress_reports),
        'keep_runs': keep_runs,
        'include_unreferenced_sources': bool(include_unreferenced_sources),
        'keep_releases': keep_releases,
    }
    canonical_state_root = str(state_root.resolve()) if state_root.exists() else str(state_root)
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
        'reachability_roots': {},
        'protected_runs': protected_runs,
        'pending_transactions': pending_transactions,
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
    for blk in report_blockers:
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
    for row in actions:
        if row['action'] == 'delete':
            delete_bytes += row['logical_bytes']
            reason = f'报告同时超出最近 {keep_reports} 份与 {max_report_age_days} 天保留窗口，纳入显式清理计划。'
        else:
            compress_input_bytes += row['logical_bytes']
            reason = f'报告位于保留窗口内且晚于最近 {DEFAULT_COMPRESS_AFTER_REPORTS} 份，计划无损压缩为 .json.gz（保留原修改时间）。'
        decisions.append({
            'path': ['gc', row['category'], row['relative_path']],
            'before_exists': True,
            'before': {'logical_bytes': row['logical_bytes'], 'sha256': row['fingerprint']},
            'incoming_exists': False,
            'incoming': None,
            'after_exists': row['action'] != 'delete',
            'after': None if row['action'] == 'delete' else {'compressed': True},
            'action': row['action'],
            'policy': 'explicit-retention-gc',
            'policy_origin': 'run_default',
            'reason': reason,
        })
        results.append({
            'path': row['path'],
            'owner': f"gc:{row['category']}",
            'action': row['action'],
            'status': 'planned',
        })

    delete_count = sum(1 for row in actions if row['action'] == 'delete')
    compress_count = sum(1 for row in actions if row['action'] == 'compress')

    return {
        'operation': 'gc',
        'plan_id': plan_id,
        'ready': not report_blockers,
        'checks': checks,
        'decisions': decisions,
        'blockers': report_blockers,
        'results': results,
        'scope': [['gc', 'reports']],
        'storage': storage,
        'gc': {
            'policy': policy,
            'phase': '1A+1B',
            'write_enabled_categories': sorted(GC_PHASE_1B_WRITE_CATEGORIES),
            'actions': actions,
            'counts': {
                'delete': delete_count,
                'compress': compress_count,
                'kept_reports': len(kept_reports),
            },
            'estimated_delete_bytes': delete_bytes,
            'compress_input_bytes': compress_input_bytes,
            'reclaimed_bytes': 0,
            'runs_overview': runs_overview,
            'sources_overview': sources_overview,
            'pending_transactions': pending_transactions,
            'warnings': warnings,
        },
    }


def _compress_report_atomic(path, expected_sha256, reports_dir):
    """Losslessly compress a report .json into .json.gz preserving exact timestamps."""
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
        sync_directory(reports_dir)
        gz_size = gz_path.lstat().st_size
        path.unlink()
        sync_directory(reports_dir)
        return gz_path, max(0, st.st_size - gz_size)
    finally:
        if created_tmp is not None and not replaced and created_tmp.exists():
            try:
                created_tmp.unlink()
            except OSError:
                pass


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
    now=None,
    out=None,
):
    """Acquire execution locks, re-verify canonical plan_id, and execute Phase 1B report actions.

    If `out` dict is provided, `plan_id`, `results`, `reclaimed_bytes`, and `executed`
    are updated incrementally on every step so mid-execution I/O errors, drift, or
    interruptions never lose already-applied actions.
    """
    state_root = _check_no_symlink_ancestors(state_root)
    if not state_root.is_dir():
        _private_path(state_root)
    plan_id_matches('0' * 64, expect_plan_id, strict_format=True)

    locks_dir = private_dir(state_root / 'locks')
    global_root = private_dir(Path('/tmp').resolve() / ('claude-config-execution-' + str(os.getuid())))

    with interruption_handlers(), lock(global_root / 'execution.lock'), lock(locks_dir / 'execution.lock'):
        plan = build_gc_plan(
            state_root,
            keep_reports=keep_reports,
            max_report_age_days=max_report_age_days,
            compress_reports=compress_reports,
            keep_runs=keep_runs,
            include_unreferenced_sources=include_unreferenced_sources,
            keep_releases=keep_releases,
            now=now,
        )
        if not plan_id_matches(plan['plan_id'], expect_plan_id):
            raise PlanStale(
                '审阅后的 GC 计划已变化；请重新运行 claude-config gc 生成最新计划。',
                expected=expect_plan_id,
                actual=plan['plan_id'],
                phase='expect_plan_id',
            )
        if plan['blockers']:
            raise ValueError('GC preflight blockers prevent execution')

        reports_dir = state_root / 'reports'
        results = []
        plan['results'] = results
        plan['gc']['reclaimed_bytes'] = 0
        plan['gc']['executed'] = {'deleted': 0, 'compressed': 0}
        if out is not None:
            out.clear()
            out.update(plan)

        for row in plan['gc']['actions']:
            if row['category'] not in GC_PHASE_1B_WRITE_CATEGORIES:
                raise ValueError(f"Unsupported GC write category in Phase 1B: {row['category']}")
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
                sync_directory(reports_dir)
                plan['gc']['reclaimed_bytes'] += size
                plan['gc']['executed']['deleted'] += 1
                results.append({
                    'path': str(target),
                    'owner': 'gc:reports',
                    'action': 'delete',
                    'status': 'applied',
                })
            elif row['action'] == 'compress':
                try:
                    gz_path, saved = _compress_report_atomic(target, row['fingerprint'], reports_dir)
                except PlanStale as exc:
                    exc.detail['phase'] = 'execution'
                    raise
                plan['gc']['reclaimed_bytes'] += saved
                plan['gc']['executed']['compressed'] += 1
                results.append({
                    'path': str(gz_path),
                    'owner': 'gc:reports',
                    'action': 'compress',
                    'status': 'applied',
                })
            else:
                raise ValueError(f"Unsupported GC action: {row['action']}")

        return plan
