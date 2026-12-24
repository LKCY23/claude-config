"""Transactional .gc-trash/<tx_id>/manifest.json staging, purge, and 4-quadrant crash recovery.

Every manifest state transition uses `transaction.atomic_write()` (write tmp -> fsync(tmp)
-> os.replace -> fsync(parent)) so directory renames and manifest updates maintain strict
crash-recovery invariants.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import uuid

from .journal import current_owner, owner_status, validate_owner
from .merge import fingerprint
from .schema import closed
from .transaction import PlanStale, atomic_write, private_dir, sync_directory

_TX_ID_RE = re.compile(r'^[0-9a-f]{32}$')
_RUN_ID_RE = re.compile(r'^[0-9a-f]{32}$')
_COMMIT_RE = re.compile(r'^[0-9a-f]{40}$')
_RELEASE_DIR_RE = re.compile(r'^baseline-[0-9a-f]{40}$')
_TRASH_NAME_RE = re.compile(r'^[0-9]{4,}-(\.fetch-[A-Za-z0-9._-]{1,115}|[A-Za-z0-9][A-Za-z0-9._-]{0,122})$')
_VALID_TRASH_CATEGORIES = frozenset(('runs', 'sources', 'releases'))
_VALID_ENTRY_STATES = frozenset(('planned', 'moving', 'staged', 'deleting', 'deleted'))
_VALID_TX_STATUSES = frozenset(('staging', 'purging', 'completed'))
_MANIFEST_KEYS = ('schema_version', 'kind', 'tx_id', 'plan_id', 'created_at', 'owner', 'status', 'entries')
_ENTRY_KEYS = ('category', 'original_path', 'relative_path', 'trash_name', 'logical_bytes', 'content_fingerprint', 'state')
_DS_STORE_MAGIC = b'\x00\x00\x00\x01Bud1'
_DS_STORE_MIN_BYTES = 36
_DS_STORE_MAX_BYTES = 4 * 1024 * 1024


def is_macos_finder_ds_store(path):
    """Return True strictly for a regular, non-symlink macOS Finder .DS_Store (Bud1 allocator header).

    Uses O_NOFOLLOW | O_NONBLOCK + fstat(fd) to prevent lstat->open symlink TOCTOU and FIFO blocking.
    """
    p = Path(path)
    if p.name != '.DS_Store':
        return False
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(p, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        if st.st_size < _DS_STORE_MIN_BYTES or st.st_size > _DS_STORE_MAX_BYTES:
            return False
        header = os.read(fd, 20)
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if len(header) != 20 or header[:8] != _DS_STORE_MAGIC:
        return False
    offset1, alloc_size, offset2 = struct.unpack('>III', header[8:20])
    if offset1 != offset2 or offset1 < 32 or alloc_size < 16:
        return False
    if 4 + offset1 + alloc_size > st.st_size:
        return False
    return True


def _unlink_finder_ds_store(path):
    """Re-verify strict Bud1 Finder .DS_Store immediately before unlinking; return True if removed or absent."""
    p = Path(path)
    if p.name != '.DS_Store' or not is_macos_finder_ds_store(p):
        return False
    try:
        p.unlink()
    except FileNotFoundError:
        return True
    return True


def _file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _raise_walk_error(exc):
    raise exc


def directory_content_sha256(root):
    """Compute a deterministic recursive SHA-256 fingerprint of all files and subdirs under root.

    Refuses any symlink, unreadable subdirectory, or non-regular file inside root.
    Returns (digest_hex, file_count, total_logical_bytes).
    """
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f'Expected non-symlink directory: {root}')
    entries = []
    file_count = 0
    total_bytes = 0
    for parent, directories, files in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        parent_path = Path(parent)
        directories.sort()
        files.sort()
        for d in directories:
            child = parent_path / d
            if child.is_symlink():
                raise ValueError(f'Refusing symlink directory inside target: {child}')
            rel = child.relative_to(root).as_posix()
            entries.append(['dir', rel])
        for name in files:
            item = parent_path / name
            if item.is_symlink():
                raise ValueError(f'Refusing symlink file inside target: {item}')
            if not item.is_file():
                raise ValueError(f'Refusing non-regular entry inside target: {item}')
            st = item.lstat()
            rel = item.relative_to(root).as_posix()
            entries.append(['file', rel, st.st_size, _file_sha256(item)])
            file_count += 1
            total_bytes += st.st_size
    entries.sort()
    return fingerprint(entries), file_count, total_bytes


def _verify_no_symlinks_tree(root):
    root = Path(root)
    if root.is_symlink():
        raise ValueError(f'Refusing symlink in trash: {root}')
    if not root.is_dir():
        return
    for parent, directories, files in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        parent_path = Path(parent)
        for name in (*directories, *files):
            if (parent_path / name).is_symlink():
                raise ValueError(f'Refusing symlink inside trash tree: {parent_path / name}')


def _safe_rmtree(trash_path, tx_dir, *, allow_internal_symlinks=False):
    trash_path = Path(trash_path)
    tx_dir_resolved = Path(tx_dir).resolve()
    if trash_path.is_symlink():
        raise ValueError(f'Refusing symlink trash target: {trash_path}')
    if not trash_path.exists():
        return
    resolved = trash_path.resolve()
    if not resolved.is_relative_to(tx_dir_resolved) or resolved == tx_dir_resolved:
        raise ValueError(f'Trash target escapes transaction directory: {trash_path}')
    if allow_internal_symlinks:
        git_dir = trash_path / '.git'
        if git_dir.is_symlink():
            raise ValueError(f'Refusing symlink .git inside trash target: {git_dir}')
    else:
        _verify_no_symlinks_tree(trash_path)
    shutil.rmtree(trash_path)


def _partial_source_tree_fingerprint(root):
    """Deterministic fingerprint for a partially-purged source checkout that may contain tracked symlinks."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f'Expected non-symlink directory: {root}')
    if (root / '.git').is_symlink():
        raise ValueError(f'Refusing symlink .git in trash: {root}')
    entries = []
    total_bytes = 0
    for parent, directories, files in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        parent_path = Path(parent)
        directories.sort()
        files.sort()
        for d in directories:
            child = parent_path / d
            rel = child.relative_to(root).as_posix()
            if child.is_symlink():
                entries.append(['symlink', rel, os.readlink(child)])
            else:
                entries.append(['dir', rel])
        for name in files:
            item = parent_path / name
            rel = item.relative_to(root).as_posix()
            if item.is_symlink():
                entries.append(['symlink', rel, os.readlink(item)])
            elif item.is_file():
                st = item.lstat()
                entries.append(['file', rel, st.st_size, _file_sha256(item)])
                total_bytes += st.st_size
    entries.sort()
    return fingerprint(entries), total_bytes


def _inspect_remaining_tree(trash_path, *, allow_source_symlinks=False):
    """Inspect a trash target after a failed or interrupted rmtree().

    Returns (still_exists, remaining_bytes_or_none, remaining_fp_or_none, fully_readable).
    When the tree cannot be completely read (e.g. PermissionError), remaining_bytes is None
    and fully_readable is False so callers never invent fake reclaimed bytes.
    """
    trash_path = Path(trash_path)
    if trash_path.is_symlink():
        return True, None, None, False
    if not trash_path.exists():
        return False, 0, None, True
    try:
        if allow_source_symlinks:
            fp, total_bytes = _partial_source_tree_fingerprint(trash_path)
            return True, total_bytes, fp, True
        fp, _, total_bytes = directory_content_sha256(trash_path)
        return True, total_bytes, fp, True
    except (OSError, ValueError):
        return True, None, None, False


def _verify_trash_entry_before_rmtree(trash_path, entry, expected_fp, *, is_partial=False):
    """Re-verify exact trash directory content right before irreversible rmtree().

    Raises PlanStale (leaving manifest and trash directory intact) if any unreviewed
    file was added or modified after staging/preview.
    """
    trash_path = Path(trash_path)
    if trash_path.is_symlink():
        raise PlanStale(
            'GC trash target became a symlink before purge',
            path=trash_path,
            expected=expected_fp,
            actual=None,
            phase='execution',
        )
    if not trash_path.exists():
        return
    rel_parts = PurePosixPath(entry['relative_path']).parts
    is_source_checkout = (
        entry.get('category') == 'sources'
        and len(rel_parts) == 3
        and _COMMIT_RE.fullmatch(rel_parts[2]) is not None
    )
    try:
        if is_partial:
            if is_source_checkout:
                actual_fp, _ = _partial_source_tree_fingerprint(trash_path)
            else:
                _verify_no_symlinks_tree(trash_path)
                actual_fp, _, _ = directory_content_sha256(trash_path)
        elif is_source_checkout:
            from .gc_reachability import verify_disposable_checkout
            actual_fp = verify_disposable_checkout(trash_path, rel_parts[1], rel_parts[2])['fingerprint']
        else:
            actual_fp, _, _ = directory_content_sha256(trash_path)
    except (OSError, ValueError) as exc:
        raise PlanStale(
            f'GC trash target failed pre-purge verification ({exc})',
            path=trash_path,
            expected=expected_fp,
            actual=None,
            phase='execution',
        ) from exc
    if actual_fp != expected_fp:
        raise PlanStale(
            'GC trash target changed before irreversible deletion; preserving manifest and contents.',
            path=trash_path,
            expected=expected_fp,
            actual=actual_fp,
            phase='execution',
        )


def _encode_manifest(manifest):
    return (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')


def validate_manifest(value, tx_id, state_root):
    if not isinstance(value, dict):
        raise ValueError('GC trash manifest must be a JSON object')
    closed(value, _MANIFEST_KEYS, _MANIFEST_KEYS, 'GC trash manifest')
    sv = value.get('schema_version')
    if type(sv) is not int or sv != 1 or value.get('kind') != 'gc-trash-transaction':
        raise ValueError('Unsupported GC trash manifest schema')
    if value.get('tx_id') != tx_id:
        raise ValueError('GC trash manifest tx_id disagrees with directory name')
    status = value.get('status')
    if not isinstance(status, str) or status not in _VALID_TX_STATUSES:
        raise ValueError('Invalid GC trash manifest status')
    if not isinstance(value.get('plan_id'), str) or not re.fullmatch(r'[0-9a-f]{64}', value['plan_id']):
        raise ValueError('Invalid GC trash manifest plan_id')
    created_at = value.get('created_at')
    if not isinstance(created_at, str) or not created_at:
        raise ValueError('Invalid GC trash manifest created_at')
    datetime.fromisoformat(created_at)
    validate_owner(value.get('owner'))
    entries = value.get('entries')
    if not isinstance(entries, list):
        raise ValueError('GC trash manifest entries must be a list')
    state_path = Path(state_root)
    state_resolved = state_path.resolve()
    seen_trash = set()
    seen_rel = set()
    seen_orig = set()
    for row in entries:
        if not isinstance(row, dict):
            raise ValueError('GC trash manifest entry must be an object')
        closed(row, _ENTRY_KEYS, _ENTRY_KEYS, 'GC trash manifest entry')
        category = row.get('category')
        if not isinstance(category, str) or category not in _VALID_TRASH_CATEGORIES:
            raise ValueError(f'Invalid GC trash entry category: {category!r}')
        rel = row.get('relative_path')
        if not isinstance(rel, str) or not rel or rel.startswith('/') or '\\' in rel:
            raise ValueError(f'Invalid GC trash entry relative_path: {rel!r}')
        rel_parts = PurePosixPath(rel).parts
        if (
            len(rel_parts) < 2
            or any(part in ('', '.', '..') for part in rel_parts)
            or '/'.join(rel_parts) != rel
            or rel_parts[0] != category
        ):
            raise ValueError(f'GC trash relative_path disagrees with category: {rel!r}')
        if category == 'runs' and (len(rel_parts) != 2 or not _RUN_ID_RE.fullmatch(rel_parts[1])):
            raise ValueError(f'Invalid GC trash runs relative_path: {rel!r}')
        if category == 'sources':
            if len(rel_parts) != 3 or (not _COMMIT_RE.fullmatch(rel_parts[2]) and not rel_parts[2].startswith('.fetch-')):
                raise ValueError(f'Invalid GC trash sources relative_path: {rel!r}')
        if category == 'releases':
            if len(rel_parts) != 3 or not _RELEASE_DIR_RE.fullmatch(rel_parts[2]):
                raise ValueError(f'Invalid GC trash releases relative_path: {rel!r}')
        rel_key = rel.lower()
        if rel_key in seen_rel:
            raise ValueError(f'Duplicate GC trash entry relative_path: {rel}')
        seen_rel.add(rel_key)

        trash_name = row.get('trash_name')
        match = _TRASH_NAME_RE.fullmatch(trash_name) if isinstance(trash_name, str) else None
        if match is None or trash_name == 'manifest.json' or match.group(1) != rel_parts[-1]:
            raise ValueError(f'GC trash entry trash_name disagrees with relative_path: {trash_name!r}')
        trash_key = trash_name.lower()
        if trash_key in seen_trash:
            raise ValueError(f'Duplicate GC trash entry name: {trash_name}')
        seen_trash.add(trash_key)

        row_state = row.get('state')
        if not isinstance(row_state, str) or row_state not in _VALID_ENTRY_STATES:
            raise ValueError(f"Invalid GC trash entry state: {row_state!r}")
        orig = row.get('original_path')
        if not isinstance(orig, str) or not Path(orig).is_absolute():
            raise ValueError('GC trash original_path must be absolute')
        orig_path = Path(orig)
        if '..' in orig_path.parts or orig_path.name != rel_parts[-1]:
            raise ValueError('GC trash original_path disagrees with relative_path')
        expected_resolved = state_resolved.joinpath(*rel_parts)
        expected_lexical = state_path.joinpath(*rel_parts)
        if orig_path != expected_resolved and orig_path != expected_lexical:
            raise ValueError('GC trash original_path does not match state_root / relative_path')
        # Ensure no intermediate component between state_root and original_path is a symlink
        cur = state_resolved
        for part in rel_parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f'GC trash original_path traverses symlink: {cur}')
        orig_key = str(expected_resolved).lower()
        if orig_key in seen_orig:
            raise ValueError(f'Duplicate GC trash entry original_path: {orig}')
        seen_orig.add(orig_key)

        logical_bytes = row.get('logical_bytes')
        if type(logical_bytes) is not int or logical_bytes < 0:
            raise ValueError('Invalid GC trash logical_bytes')
        if not isinstance(row.get('content_fingerprint'), str) or not re.fullmatch(r'[0-9a-f]{64}', row['content_fingerprint']):
            raise ValueError('Invalid GC trash content_fingerprint')
    return value


def inspect_trash_transactions(state_root):
    """Inspect .state/.gc-trash/* and perform 4-quadrant crash-recovery reconciliation.

    Never mutates or deletes anything. Returns:
      {
        'resumable': [...],   # Valid exited transactions with zero conflicts -> eligible for explicit resume_purge
        'snapshots': [...],   # Compact snapshots for plan_identity
        'warnings': [...],    # Unknown dirs, active tx, conflicts, invalid manifests
        'blockers': [...],    # Only if .gc-trash itself is a symlink
      }
    """
    state_root = Path(state_root)
    trash_root = state_root / '.gc-trash'
    resumable = []
    snapshots = []
    warnings = []
    blockers = []

    if trash_root.is_symlink():
        blockers.append({
            'code': 'symlink_gc_trash_dir',
            'path': ['gc', '.gc-trash'],
            'reason': '.gc-trash 目录是符号链接，已阻断事务清理。',
        })
        return {'resumable': resumable, 'snapshots': snapshots, 'warnings': warnings, 'blockers': blockers}

    if not trash_root.is_dir():
        return {'resumable': resumable, 'snapshots': snapshots, 'warnings': warnings, 'blockers': blockers}

    try:
        tx_entries = sorted(trash_root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        blockers.append({
            'code': 'gc_trash_unreadable',
            'path': ['gc', '.gc-trash'],
            'reason': f'无法读取 .gc-trash 目录（{exc}），已阻断 runs 与 trash 清理。',
        })
        return {'resumable': resumable, 'snapshots': snapshots, 'warnings': warnings, 'blockers': blockers}

    for tx_dir in tx_entries:
        if is_macos_finder_ds_store(tx_dir):
            continue
        if tx_dir.is_symlink() or not tx_dir.is_dir() or not _TX_ID_RE.fullmatch(tx_dir.name):
            snapshots.append({'tx_id': tx_dir.name, 'state': 'unknown'})
            warnings.append({
                'code': 'unknown_gc_trash_entry',
                'path': ['gc', '.gc-trash', tx_dir.name],
                'reason': f'发现非标准 .gc-trash 条目 {tx_dir.name}（无有效事务 ID 或为符号链接）；拒绝自动清理，请人工检查。',
            })
            continue

        manifest_path = tx_dir / 'manifest.json'
        if manifest_path.is_symlink() or not manifest_path.is_file():
            snapshots.append({'tx_id': tx_dir.name, 'state': 'missing_manifest'})
            warnings.append({
                'code': 'invalid_gc_trash_manifest',
                'path': ['gc', '.gc-trash', tx_dir.name],
                'reason': f'GC 事务目录 .gc-trash/{tx_dir.name} 缺少有效 manifest.json；拒绝自动清理，请人工检查。',
            })
            continue

        try:
            manifest_sha = _file_sha256(manifest_path)
            manifest = validate_manifest(json.loads(manifest_path.read_bytes()), tx_dir.name, state_root)
        except (OSError, ValueError) as exc:
            snapshots.append({'tx_id': tx_dir.name, 'state': 'corrupt_manifest'})
            warnings.append({
                'code': 'invalid_gc_trash_manifest',
                'path': ['gc', '.gc-trash', tx_dir.name],
                'reason': f'GC 事务清单 .gc-trash/{tx_dir.name}/manifest.json 损坏（{exc}）；拒绝自动清理，请人工检查。',
            })
            continue

        proc = owner_status(manifest['owner'])
        if proc != 'exited':
            snapshots.append({'tx_id': tx_dir.name, 'manifest_sha256': manifest_sha, 'state': f'owner_{proc}'})
            warnings.append({
                'code': 'active_gc_trash_transaction',
                'path': ['gc', '.gc-trash', tx_dir.name],
                'reason': f'GC 事务 .gc-trash/{tx_dir.name} 的持有进程状态为 {proc}，跳过清理。',
            })
            continue

        expected_children = {'manifest.json'} | {row['trash_name'] for row in manifest['entries']}
        try:
            children = sorted(tx_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            snapshots.append({'tx_id': tx_dir.name, 'manifest_sha256': manifest_sha, 'state': 'unreadable'})
            blockers.append({
                'code': 'gc_trash_unreadable',
                'path': ['gc', '.gc-trash', tx_dir.name],
                'reason': f'无法读取 GC 事务目录 .gc-trash/{tx_dir.name}（{exc}），已阻断 runs 与 trash 清理。',
            })
            continue
        unexpected = [
            p.name for p in children
            if p.name not in expected_children and not is_macos_finder_ds_store(p)
        ]
        if unexpected:
            snapshots.append({'tx_id': tx_dir.name, 'manifest_sha256': manifest_sha, 'state': 'conflict_unexpected_files'})
            warnings.append({
                'code': 'gc_trash_conflict',
                'path': ['gc', '.gc-trash', tx_dir.name],
                'reason': f'GC 事务目录 .gc-trash/{tx_dir.name} 包含清单外文件（{", ".join(unexpected[:3])}）；禁止自动清理，请人工核查。',
            })
            continue

        reconciled_entries = []
        tx_conflicts = []
        purge_bytes = 0
        for row in manifest['entries']:
            orig = Path(row['original_path'])
            trash = tx_dir / row['trash_name']
            state = row['state']

            if orig.is_symlink() or trash.is_symlink():
                tx_conflicts.append((row['trash_name'], 'symlink_detected'))
                continue

            orig_exists = orig.exists()
            trash_exists = trash.exists()

            if orig_exists and not trash_exists:
                # Quadrant 1: never moved
                reconciled_entries.append({**row, 'reconciled': 'untouched'})
            elif not orig_exists and trash_exists:
                # Quadrant 2: moved to trash
                rel_parts = PurePosixPath(row['relative_path']).parts
                is_source_checkout = (
                    row.get('category') == 'sources'
                    and len(rel_parts) == 3
                    and _COMMIT_RE.fullmatch(rel_parts[2]) is not None
                )
                if state in ('moving', 'staged'):
                    try:
                        if is_source_checkout:
                            from .gc_reachability import verify_disposable_checkout
                            verified = verify_disposable_checkout(trash, rel_parts[1], rel_parts[2])
                            actual_fp = verified['fingerprint']
                            actual_bytes = verified['logical_bytes']
                        else:
                            actual_fp, _, actual_bytes = directory_content_sha256(trash)
                    except (OSError, ValueError) as exc:
                        tx_conflicts.append((row['trash_name'], f'trash_unreadable:{exc}'))
                        continue
                    if actual_fp != row['content_fingerprint']:
                        tx_conflicts.append((row['trash_name'], 'fingerprint_mismatch_in_trash'))
                        continue
                    purge_bytes += actual_bytes
                    reconciled_entries.append({
                        **row,
                        'reconciled': 'ready_to_purge',
                        'current_bytes': actual_bytes,
                        'current_content_fingerprint': actual_fp,
                    })
                elif state == 'deleting':
                    try:
                        if is_source_checkout:
                            actual_fp, actual_bytes = _partial_source_tree_fingerprint(trash)
                        else:
                            _verify_no_symlinks_tree(trash)
                            actual_fp, _, actual_bytes = directory_content_sha256(trash)
                    except (OSError, ValueError) as exc:
                        tx_conflicts.append((row['trash_name'], f'partial_trash_unsafe:{exc}'))
                        continue
                    if actual_bytes > row['logical_bytes']:
                        tx_conflicts.append((row['trash_name'], 'partial_trash_size_increased'))
                        continue
                    purge_bytes += actual_bytes
                    reconciled_entries.append({
                        **row,
                        'reconciled': 'partial_purge_in_trash',
                        'current_bytes': actual_bytes,
                        'current_content_fingerprint': actual_fp,
                    })
                else:
                    tx_conflicts.append((row['trash_name'], f'unexpected_trash_in_state_{state}'))
            elif orig_exists and trash_exists:
                # Quadrant 3: both exist -> conflict!
                tx_conflicts.append((row['trash_name'], 'both_original_and_trash_exist'))
            else:
                # Quadrant 4: neither exists
                if state in ('deleting', 'deleted'):
                    reconciled_entries.append({**row, 'reconciled': 'already_purged'})
                else:
                    tx_conflicts.append((row['trash_name'], f'missing_both_in_state_{state}'))

        if tx_conflicts:
            detail = '; '.join(f'{name}:{reason}' for name, reason in tx_conflicts[:3])
            snapshots.append({'tx_id': tx_dir.name, 'manifest_sha256': manifest_sha, 'state': 'conflict', 'conflicts': tx_conflicts})
            warnings.append({
                'code': 'gc_trash_conflict',
                'path': ['gc', '.gc-trash', tx_dir.name],
                'reason': f'GC 事务 .gc-trash/{tx_dir.name} 对账冲突（{detail}）；禁止自动处理，请人工核查。',
            })
            continue

        reconciled_fp = fingerprint({
            'manifest_sha256': manifest_sha,
            'entries': [
                {
                    'trash_name': e['trash_name'],
                    'reconciled': e['reconciled'],
                    'content_fingerprint': e['content_fingerprint'],
                    'current_content_fingerprint': e.get('current_content_fingerprint'),
                    'current_bytes': e.get('current_bytes', 0),
                }
                for e in reconciled_entries
            ],
        })
        snapshots.append({
            'tx_id': tx_dir.name,
            'manifest_sha256': manifest_sha,
            'state': 'resumable',
            'fingerprint': reconciled_fp,
        })
        resumable.append({
            'tx_id': tx_dir.name,
            'tx_dir': str(tx_dir),
            'manifest_path': str(manifest_path),
            'manifest_sha256': manifest_sha,
            'relative_path': f'.gc-trash/{tx_dir.name}',
            'categories': sorted({e.get('category', 'unknown') for e in reconciled_entries}),
            'entries': reconciled_entries,
            'logical_bytes': purge_bytes,
            'fingerprint': reconciled_fp,
        })

    return {
        'resumable': resumable,
        'snapshots': snapshots,
        'warnings': warnings,
        'blockers': blockers,
    }


class TrashTransaction:
    """Write-ahead transactional directory deletion via .state/.gc-trash/<tx_id>/manifest.json."""

    def __init__(self, state_root, plan_id, targets):
        self.state_root = Path(state_root)
        self.trash_root = self.state_root / '.gc-trash'
        self.tx_id = uuid.uuid4().hex
        self.tx_dir = self.trash_root / self.tx_id
        self.manifest_path = self.tx_dir / 'manifest.json'
        self.manifest = {
            'schema_version': 1,
            'kind': 'gc-trash-transaction',
            'tx_id': self.tx_id,
            'plan_id': plan_id,
            'created_at': datetime.now(timezone.utc).isoformat(),
            'owner': current_owner(),
            'status': 'staging',
            'entries': [
                {
                    'category': item['category'],
                    'original_path': str(Path(item['path']).resolve()),
                    'relative_path': item['relative_path'],
                    'trash_name': f"{idx:04d}-{Path(item['path']).name}",
                    'logical_bytes': item['logical_bytes'],
                    'content_fingerprint': item['fingerprint'],
                    'state': 'planned',
                }
                for idx, item in enumerate(targets, 1)
            ],
        }

    def _save_manifest(self):
        atomic_write(self.manifest_path, _encode_manifest(self.manifest), 0o600)

    def begin(self):
        private_dir(self.trash_root)
        private_dir(self.tx_dir)
        self._save_manifest()
        sync_directory(self.trash_root)
        return self.manifest_path

    def stage_entry(self, index, *, verify_fn=None, on_renamed=None, on_synced=None):
        entry = self.manifest['entries'][index]
        orig = Path(entry['original_path'])
        trash_path = self.tx_dir / entry['trash_name']
        if verify_fn is not None:
            verify_fn(orig, entry)
        entry['state'] = 'moving'
        self._save_manifest()
        os.rename(orig, trash_path)
        if on_renamed is not None:
            on_renamed(entry, trash_path)
        sync_directory(orig.parent)
        sync_directory(self.tx_dir)
        entry['state'] = 'staged'
        self._save_manifest()
        if on_synced is not None:
            on_synced(entry, trash_path)
        return trash_path

    def purge_staged(self, *, on_deleted=None, on_synced=None, on_partial=None):
        self.manifest['status'] = 'purging'
        self._save_manifest()
        for entry in self.manifest['entries']:
            if entry['state'] not in ('staged', 'deleting'):
                continue
            trash_path = self.tx_dir / entry['trash_name']
            before_bytes = entry.get('logical_bytes', 0)
            before_fp = entry.get('content_fingerprint')
            _verify_trash_entry_before_rmtree(trash_path, entry, before_fp, is_partial=False)
            entry['state'] = 'deleting'
            self._save_manifest()
            _verify_trash_entry_before_rmtree(trash_path, entry, before_fp, is_partial=False)
            is_src = entry.get('category') == 'sources'
            try:
                _safe_rmtree(
                    trash_path,
                    self.tx_dir,
                    allow_internal_symlinks=is_src,
                )
            except BaseException:
                still_exists, rem_bytes, rem_fp, readable = _inspect_remaining_tree(
                    trash_path,
                    allow_source_symlinks=is_src,
                )
                if readable:
                    removed_bytes = max(0, before_bytes - rem_bytes) if (not still_exists or rem_fp != before_fp) else 0
                else:
                    removed_bytes = 0
                if on_partial is not None:
                    on_partial(entry, removed_bytes, rem_bytes, still_exists)
                raise
            if on_deleted is not None:
                on_deleted(entry)
            sync_directory(self.tx_dir)
            entry['state'] = 'deleted'
            self._save_manifest()
            if on_synced is not None:
                on_synced(entry)
        if all(e['state'] == 'deleted' for e in self.manifest['entries']):
            leftover = [p for p in self.tx_dir.iterdir() if p.name != 'manifest.json']
            non_ds = [p for p in leftover if not is_macos_finder_ds_store(p)]
            if not non_ds and all(_unlink_finder_ds_store(ds_file) for ds_file in leftover):
                self.manifest['status'] = 'completed'
                self.manifest_path.unlink()
                self.tx_dir.rmdir()
                sync_directory(self.trash_root)


def resume_trash_transaction(
    state_root,
    tx_id,
    expected_fingerprint,
    *,
    on_entry_started=None,
    on_entry_partial=None,
    on_entry_purged=None,
    on_entry_synced=None,
):
    """Verify a reconciled residual .gc-trash/<tx_id> transaction under lock and complete its purge."""
    inspected = inspect_trash_transactions(state_root)
    match = next((row for row in inspected['resumable'] if row['tx_id'] == tx_id), None)
    if match is None or match['fingerprint'] != expected_fingerprint:
        raise PlanStale(
            f'残留 GC 事务 {tx_id} 状态已变化或存在冲突，已停止续删。',
            path=Path(state_root) / '.gc-trash' / tx_id,
            expected=expected_fingerprint,
            actual=match['fingerprint'] if match else None,
            phase='execution',
        )

    tx_dir = Path(match['tx_dir'])
    manifest_path = Path(match['manifest_path'])
    trash_root = Path(state_root) / '.gc-trash'
    manifest = json.loads(manifest_path.read_bytes())
    manifest['owner'] = current_owner()
    manifest['status'] = 'purging'
    atomic_write(manifest_path, _encode_manifest(manifest), 0o600)

    reconciled_by_name = {e['trash_name']: e for e in match['entries']}
    reclaimed = 0
    for entry in manifest['entries']:
        rec = reconciled_by_name[entry['trash_name']]
        status = rec['reconciled']
        if status in ('ready_to_purge', 'partial_purge_in_trash'):
            trash_path = tx_dir / entry['trash_name']
            before_bytes = rec.get('current_bytes', 0)
            before_fp = rec.get('current_content_fingerprint')
            is_partial = status == 'partial_purge_in_trash'
            _verify_trash_entry_before_rmtree(trash_path, entry, before_fp, is_partial=is_partial)
            entry['state'] = 'deleting'
            atomic_write(manifest_path, _encode_manifest(manifest), 0o600)
            _verify_trash_entry_before_rmtree(trash_path, entry, before_fp, is_partial=is_partial)
            if on_entry_started is not None:
                on_entry_started(entry)
            is_src = entry.get('category') == 'sources'
            try:
                _safe_rmtree(
                    trash_path,
                    tx_dir,
                    allow_internal_symlinks=is_src,
                )
            except BaseException:
                still_exists, rem_bytes, rem_fp, readable = _inspect_remaining_tree(
                    trash_path,
                    allow_source_symlinks=is_src,
                )
                if readable:
                    removed_bytes = max(0, before_bytes - rem_bytes) if (not still_exists or rem_fp != before_fp) else 0
                else:
                    removed_bytes = 0
                if on_entry_partial is not None:
                    on_entry_partial(entry, removed_bytes, rem_bytes, still_exists)
                raise
            purged_bytes = before_bytes
            reclaimed += purged_bytes
            if on_entry_purged is not None:
                on_entry_purged(entry, purged_bytes)
            sync_directory(tx_dir)
            entry['state'] = 'deleted'
            atomic_write(manifest_path, _encode_manifest(manifest), 0o600)
            if on_entry_synced is not None:
                on_entry_synced(entry)
        elif status == 'already_purged':
            entry['state'] = 'deleted'
            atomic_write(manifest_path, _encode_manifest(manifest), 0o600)

    # Remove transaction dir once no staged/deleting/partial trash remains
    leftover = [p for p in tx_dir.iterdir() if p.name != 'manifest.json']
    non_ds = [p for p in leftover if not is_macos_finder_ds_store(p)]
    if not non_ds and all(_unlink_finder_ds_store(ds_file) for ds_file in leftover):
        manifest_path.unlink()
        tx_dir.rmdir()
        sync_directory(trash_root)
    return reclaimed
