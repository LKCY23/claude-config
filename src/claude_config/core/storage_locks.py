"""Unified storage coordination lock, full-lifecycle leases, and source provenance markers.

Locking protocol (fixed order to prevent deadlock):
  global_root/execution.lock -> state_root/locks/execution.lock -> state_root/locks/storage.lock

- Everyday operations (`prepare_git` rename publish, `fetch-baseline` release write,
  `data pull`, `data publish` local repo mutations, and all lease file create/update/revoke)
  acquire `storage.lock` in shared mode (`LOCK_SH`). Multiple everyday operations proceed
  concurrently while strictly excluding `gc --write`.
- `gc --write` acquires `storage.lock` in exclusive mode (`LOCK_EX`) while re-verifying
  `plan_id`, inspecting leases/reachability, and staging removals.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import uuid

from .gc_trash import is_macos_finder_ds_store
from .journal import current_owner, owner_status, validate_owner
from .merge import fingerprint
from .schema import closed
from .transaction import atomic_write, private_dir, sync_directory

DEFAULT_PREVIEW_LEASE_HOURS = 24
SOURCE_MARKER_REL = '.git/claude-config-source.json'
STAGING_MARKER_NAME = '.claude-config-staging.json'

_LEASE_ID_RE = re.compile(r'^[0-9a-f]{32}$')
_COMMIT_RE = re.compile(r'^[0-9a-f]{40}$')
_REPO_RE = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')
_VALID_LEASE_KINDS = frozenset(('active-operation', 'staged-preview-pin'))
_LEASE_ALLOWED_KEYS = (
    'schema_version', 'kind', 'lease_id', 'operation',
    'created_at', 'updated_at', 'owner',
    'repos_commits', 'staging_dirs', 'release_records', 'expires_at',
)
_LEASE_REQUIRED_KEYS = (
    'schema_version', 'kind', 'lease_id', 'operation',
    'created_at', 'owner', 'repos_commits',
)
_MARKER_KEYS = (
    'schema_version', 'kind', 'repo', 'commit', 'transport', 'created_at',
    'checkout_mode', 'sparse_paths',
)
_VALID_CHECKOUT_MODES = frozenset(('full', 'sparse'))
_STAGING_MARKER_KEYS = ('schema_version', 'kind', 'repo', 'commit', 'owner', 'lease_id', 'created_at')

_ACTIVE_LEASE: ContextVar['StorageLease | None'] = ContextVar('claude_config_active_storage_lease', default=None)


def current_storage_lease():
    """Return the active StorageLease bound in the current execution context, if any."""
    return _ACTIVE_LEASE.get()


def _parse_iso_utc(raw):
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _encode_json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')


_SYSTEM_SYMLINK_ALIASES = frozenset((Path('/var'), Path('/tmp'), Path('/etc')))


def _check_no_symlink_ancestors(state_root):
    """Reject '..' traversal and user-level symlink ancestors while allowing macOS /var, /tmp, /etc."""
    raw_path = Path(state_root).expanduser()
    if '..' in raw_path.parts:
        raise ValueError(f'State directory cannot contain parent traversal: {state_root}')
    path = raw_path.absolute()
    chain = [path, *path.parents]
    for ancestor in reversed(chain):
        if ancestor == Path(ancestor.anchor):
            continue
        if ancestor in _SYSTEM_SYMLINK_ALIASES:
            continue
        if ancestor.is_symlink():
            raise ValueError(f'State directory or ancestor cannot be a symlink: {ancestor}')
    return path


def _check_safe_dir(path, label):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f'{label} cannot be a symlink: {path}')
    if path.exists() and not path.is_dir():
        raise ValueError(f'{label} must be a directory: {path}')
    return path


def _normalize_commit_entry(repo, commit):
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
        raise ValueError(f'Invalid repository identifier in lease: {repo!r}')
    if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit.lower()):
        raise ValueError(f'Invalid commit SHA in lease: {commit!r}')
    return {'repo': repo, 'commit': commit.lower()}


def _canonical_path_str(path):
    p = Path(path).expanduser().absolute()
    if '..' in p.parts:
        raise ValueError(f'Path cannot contain parent traversal: {path}')
    return str(p.resolve())


@contextmanager
def storage_lock(state_root, *, exclusive=False, nonblocking=False):
    """Acquire <state_root>/locks/storage.lock via fcntl.flock (LOCK_SH or LOCK_EX)."""
    root = _check_safe_dir(_check_no_symlink_ancestors(state_root), 'State root')
    locks_dir = _check_safe_dir(root / 'locks', 'Locks directory')
    private_dir(locks_dir)
    lock_path = locks_dir / 'storage.lock'
    if lock_path.is_symlink():
        raise ValueError(f'Storage lock cannot be a symlink: {lock_path}')
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.chmod(lock_path, 0o600)
    except OSError:
        pass
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    if nonblocking:
        mode |= fcntl.LOCK_NB
    try:
        fcntl.flock(fd, mode)
        try:
            yield lock_path
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def source_checkout_lock(state_root, repo, commit):
    """Acquire per-checkout exclusive lock <state_root>/locks/sources/<slug>-<commit>.lock.

    Always acquire `storage_lock(state_root, exclusive=False)` BEFORE this lock to maintain
    a strict global lock ordering. Lock files never live inside the checkout directory.
    """
    entry = _normalize_commit_entry(repo, commit)
    root = _check_safe_dir(_check_no_symlink_ancestors(state_root), 'State root')
    locks_dir = _check_safe_dir(root / 'locks', 'Locks directory')
    private_dir(locks_dir)
    sources_locks = _check_safe_dir(locks_dir / 'sources', 'Sources locks directory')
    private_dir(sources_locks)
    slug = entry['repo'].replace('/', '--').lower()
    lock_path = sources_locks / f'{slug}-{entry["commit"]}.lock'
    if lock_path.is_symlink():
        raise ValueError(f'Source checkout lock cannot be a symlink: {lock_path}')
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.chmod(lock_path, 0o600)
    except OSError:
        pass
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield lock_path
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def validate_lease(value, expected_lease_id):
    """Strictly validate a storage lease JSON document; raise ValueError on any defect."""
    if not isinstance(value, dict):
        raise ValueError('Storage lease must be a JSON object')
    closed(value, _LEASE_ALLOWED_KEYS, _LEASE_REQUIRED_KEYS, 'storage lease')
    sv = value.get('schema_version')
    if type(sv) is not int or sv != 1:
        raise ValueError(f'Unsupported storage lease schema_version: {sv!r}')
    kind = value.get('kind')
    if not isinstance(kind, str) or kind not in _VALID_LEASE_KINDS:
        raise ValueError(f'Unsupported storage lease kind: {kind!r}')
    lease_id = value.get('lease_id')
    if not isinstance(lease_id, str) or not _LEASE_ID_RE.fullmatch(lease_id) or lease_id != expected_lease_id:
        raise ValueError('Storage lease_id disagrees with filename')
    op = value.get('operation')
    if not isinstance(op, str) or not op.strip():
        raise ValueError('Storage lease operation must be a non-empty string')
    created_at = value.get('created_at')
    if not isinstance(created_at, str) or not created_at:
        raise ValueError('Storage lease created_at is invalid')
    _parse_iso_utc(created_at)
    if 'updated_at' in value and value['updated_at'] is not None:
        if not isinstance(value['updated_at'], str) or not value['updated_at']:
            raise ValueError('Storage lease updated_at is invalid')
        _parse_iso_utc(value['updated_at'])
    validate_owner(value.get('owner'))
    expires_at = value.get('expires_at')
    if kind == 'staged-preview-pin':
        if not isinstance(expires_at, str) or not expires_at:
            raise ValueError('staged-preview-pin lease must define expires_at')
        _parse_iso_utc(expires_at)
    elif expires_at is not None:
        if not isinstance(expires_at, str) or not expires_at:
            raise ValueError('Invalid lease expires_at')
        _parse_iso_utc(expires_at)

    repos_commits = value.get('repos_commits')
    if not isinstance(repos_commits, list):
        raise ValueError('Storage lease repos_commits must be a list')
    for row in repos_commits:
        if not isinstance(row, dict):
            raise ValueError('Storage lease commit entry must be an object')
        closed(row, ('repo', 'commit'), ('repo', 'commit'), 'storage lease commit')
        _normalize_commit_entry(row['repo'], row['commit'])

    for list_key in ('staging_dirs', 'release_records'):
        if list_key in value:
            items = value[list_key]
            if not isinstance(items, list):
                raise ValueError(f'Storage lease {list_key} must be a list')
            for item in items:
                if (
                    not isinstance(item, str)
                    or not item
                    or '\x00' in item
                    or not Path(item).is_absolute()
                    or '..' in Path(item).parts
                ):
                    raise ValueError(f'Invalid path in storage lease {list_key}: {item!r}')
    return value


class StorageLease:
    """Full-lifecycle operation lease under <state_root>/locks/leases/<uuid>.json.

    All create/update/convert/release writes occur under `storage_lock(state_root, exclusive=False)`
    so `gc --write` (holding `LOCK_EX`) never races against a concurrent lease creation.
    """

    def __init__(self, state_root, operation, *, repos_commits=(), staging_dirs=(), release_records=()):
        self.state_root = Path(state_root).expanduser().absolute()
        self.operation = str(operation)
        self.lease_id = uuid.uuid4().hex
        self.leases_dir = self.state_root / 'locks' / 'leases'
        self.path = self.leases_dir / f'{self.lease_id}.json'
        self._commits = {}
        for repo, commit in repos_commits:
            entry = _normalize_commit_entry(repo, commit)
            self._commits[(entry['repo'].lower(), entry['commit'])] = entry
        self._staging_dirs = sorted({_canonical_path_str(p) for p in staging_dirs})
        self._release_records = sorted({_canonical_path_str(p) for p in release_records})
        self._kind = 'active-operation'
        self._expires_at = None
        self._created_at = datetime.now(timezone.utc).isoformat()
        self._keep_on_exit = False
        self._active = False
        self._ctx_token = None

    def _document(self):
        now_iso = datetime.now(timezone.utc).isoformat()
        doc = {
            'schema_version': 1,
            'kind': self._kind,
            'lease_id': self.lease_id,
            'operation': self.operation,
            'created_at': self._created_at,
            'updated_at': now_iso,
            'owner': current_owner(),
            'repos_commits': [self._commits[k] for k in sorted(self._commits)],
            'staging_dirs': list(self._staging_dirs),
            'release_records': list(self._release_records),
        }
        if self._expires_at is not None:
            doc['expires_at'] = self._expires_at
        return doc

    def _persist(self):
        with storage_lock(self.state_root, exclusive=False):
            _check_safe_dir(self.leases_dir, 'Leases directory')
            private_dir(self.leases_dir)
            if self.path.is_symlink():
                raise ValueError(f'Lease file cannot be a symlink: {self.path}')
            atomic_write(self.path, _encode_json(self._document()), 0o600)

    def acquire(self):
        self._persist()
        self._active = True
        return self

    def add_commit(self, repo, commit):
        entry = _normalize_commit_entry(repo, commit)
        key = (entry['repo'].lower(), entry['commit'])
        if key not in self._commits:
            self._commits[key] = entry
            if self._active:
                self._persist()

    def add_staging_dir(self, path):
        canon = _canonical_path_str(path)
        if canon not in self._staging_dirs:
            self._staging_dirs.append(canon)
            self._staging_dirs.sort()
            if self._active:
                self._persist()

    def add_release_record(self, path):
        canon = _canonical_path_str(path)
        if canon not in self._release_records:
            self._release_records.append(canon)
            self._release_records.sort()
            if self._active:
                self._persist()

    def convert_to_preview_pin(self, *, hours=DEFAULT_PREVIEW_LEASE_HOURS):
        if type(hours) not in (int, float) or not math.isfinite(hours) or hours <= 0:
            raise ValueError('Preview lease TTL hours must be a positive finite number')
        prev_kind = self._kind
        prev_expires = self._expires_at
        self._kind = 'staged-preview-pin'
        self._expires_at = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
        try:
            self._persist()
        except BaseException:
            self._kind = prev_kind
            self._expires_at = prev_expires
            raise
        self._keep_on_exit = True
        return self.path

    def release(self):
        if not self._active:
            return
        self._active = False
        try:
            with storage_lock(self.state_root, exclusive=False):
                _check_safe_dir(self.leases_dir, 'Leases directory')
                if self.path.exists() and not self.path.is_symlink():
                    self.path.unlink()
                    if self.leases_dir.is_dir():
                        sync_directory(self.leases_dir)
        except (OSError, ValueError):
            pass

    def __enter__(self):
        self.acquire()
        self._ctx_token = _ACTIVE_LEASE.set(self)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._ctx_token is not None:
            _ACTIVE_LEASE.reset(self._ctx_token)
            self._ctx_token = None
        if exc_type is not None or not self._keep_on_exit:
            self.release()
        else:
            self._active = False
        return False


def issue_preview_pin_lease(
    state_root,
    operation,
    *,
    repos_commits=(),
    release_records=(),
    hours=DEFAULT_PREVIEW_LEASE_HOURS,
):
    """Issue a standalone 24h staged-preview-pin lease under storage.lock (LOCK_SH)."""
    lease = StorageLease(
        state_root,
        operation,
        repos_commits=repos_commits,
        release_records=release_records,
    )
    lease.convert_to_preview_pin(hours=hours)
    return lease.lease_id, lease.path


def revoke_preview_pin_leases(
    state_root,
    *,
    operation=None,
    operations=None,
    repos_commits=None,
    release_records=None,
):
    """Remove valid staged-preview-pin leases ONLY when ALL protected commits & records are persisted."""
    state_root = _check_no_symlink_ancestors(state_root)
    leases_dir = state_root / 'locks' / 'leases'
    if leases_dir.is_symlink() or not leases_dir.is_dir():
        return 0
    target_commits = {
        (repo.lower(), commit.lower())
        for repo, commit in (repos_commits or ())
    }
    target_records = {_canonical_path_str(p) for p in (release_records or ())}
    if not target_commits and not target_records:
        return 0
    allowed_ops = None
    if operations is not None:
        allowed_ops = set(operations)
    elif operation is not None:
        allowed_ops = {operation}

    removed = 0
    with storage_lock(state_root, exclusive=False):
        if leases_dir.is_symlink() or not leases_dir.is_dir():
            return 0
        for entry in sorted(leases_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_file() or not entry.name.endswith('.json'):
                continue
            lid = entry.stem
            if not _LEASE_ID_RE.fullmatch(lid):
                continue
            try:
                doc = validate_lease(json.loads(entry.read_bytes()), lid)
            except (OSError, ValueError, TypeError):
                # Never auto-delete corrupt leases; let GC fail-closed and alert the user.
                continue
            if doc['kind'] != 'staged-preview-pin':
                continue
            if allowed_ops is not None and doc['operation'] not in allowed_ops:
                continue
            lease_commits = {(r['repo'].lower(), r['commit'].lower()) for r in doc['repos_commits']}
            lease_records = set(doc.get('release_records') or ())
            has_targets = bool(lease_commits or lease_records)
            commits_covered = (not lease_commits) or (lease_commits <= target_commits)
            records_covered = (not lease_records) or (lease_records <= target_records)
            if has_targets and commits_covered and records_covered:
                try:
                    entry.unlink()
                    removed += 1
                except OSError:
                    pass
        if removed:
            sync_directory(leases_dir)
    return removed


def inspect_leases(state_root, *, now=None):
    """Strictly read-only Fail-Closed inspection of <state_root>/locks/leases/*.json."""
    now_dt = (
        datetime.now(timezone.utc)
        if now is None
        else (now.astimezone(timezone.utc) if isinstance(now, datetime) else datetime.fromtimestamp(float(now), tz=timezone.utc))
    )

    result = {
        'protected_commits': set(),
        'protected_staging_dirs': set(),
        'protected_release_records': set(),
        'active_leases': [],
        'preview_leases': [],
        'expired_leases': [],
        'blockers': [],
        'snapshots': [],
    }

    try:
        state_root = _check_no_symlink_ancestors(state_root)
    except ValueError as exc:
        result['blockers'].append({
            'code': 'symlink_state_root',
            'path': ['gc', 'locks'],
            'reason': f'状态目录或其祖先包含符号链接（{exc}），已 Fail-Closed 阻断 sources 与 releases 清理。',
        })
        return result

    locks_dir = state_root / 'locks'
    try:
        locks_st = os.lstat(locks_dir)
    except FileNotFoundError:
        return result
    except OSError as exc:
        result['blockers'].append({
            'code': 'unreadable_locks_dir',
            'path': ['gc', 'locks'],
            'reason': f'无法检查 locks 目录（{exc}），已 Fail-Closed 阻断 sources 与 releases 清理。',
        })
        return result

    if stat.S_ISLNK(locks_st.st_mode):
        result['blockers'].append({
            'code': 'symlink_locks_dir',
            'path': ['gc', 'locks'],
            'reason': 'locks 目录是符号链接，已 Fail-Closed 阻断 sources 与 releases 清理。',
        })
        return result
    if not stat.S_ISDIR(locks_st.st_mode):
        result['blockers'].append({
            'code': 'corrupt_locks_dir',
            'path': ['gc', 'locks'],
            'reason': 'locks 路径不是目录，已 Fail-Closed 阻断 sources 与 releases 清理。',
        })
        return result

    leases_dir = locks_dir / 'leases'
    try:
        leases_st = os.lstat(leases_dir)
    except FileNotFoundError:
        return result
    except OSError as exc:
        result['blockers'].append({
            'code': 'unreadable_leases_dir',
            'path': ['gc', 'locks', 'leases'],
            'reason': f'无法访问 locks/leases 目录（{exc}），已 Fail-Closed 阻断 sources 与 releases 清理。',
        })
        return result

    if stat.S_ISLNK(leases_st.st_mode):
        result['blockers'].append({
            'code': 'symlink_leases_dir',
            'path': ['gc', 'locks', 'leases'],
            'reason': 'locks/leases 目录是符号链接，已 Fail-Closed 阻断 sources 与 releases 清理。',
        })
        return result
    if not stat.S_ISDIR(leases_st.st_mode):
        result['blockers'].append({
            'code': 'corrupt_leases_dir',
            'path': ['gc', 'locks', 'leases'],
            'reason': 'locks/leases 不是目录，已 Fail-Closed 阻断 sources 与 releases 清理。',
        })
        return result

    try:
        entries = sorted(leases_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        result['blockers'].append({
            'code': 'unreadable_leases_dir',
            'path': ['gc', 'locks', 'leases'],
            'reason': f'无法读取 locks/leases 目录（{exc}），已 Fail-Closed 阻断 sources 与 releases 清理。',
        })
        return result

    for entry in entries:
        if is_macos_finder_ds_store(entry):
            continue
        if entry.is_symlink() or not entry.is_file() or not entry.name.endswith('.json') or not _LEASE_ID_RE.fullmatch(entry.stem):
            result['blockers'].append({
                'code': 'corrupt_storage_lease',
                'path': ['gc', 'locks', 'leases', entry.name],
                'reason': f'发现非标准或符号链接租约文件 locks/leases/{entry.name}，无法确定受保护提交，已 Fail-Closed 阻断 sources 与 releases 清理。',
            })
            result['snapshots'].append({'file': entry.name, 'state': 'corrupt'})
            continue

        try:
            raw = entry.read_bytes()
            doc = validate_lease(json.loads(raw), entry.stem)
        except (OSError, ValueError, TypeError) as exc:
            result['blockers'].append({
                'code': 'corrupt_storage_lease',
                'path': ['gc', 'locks', 'leases', entry.name],
                'reason': f'租约文件 locks/leases/{entry.name} 损坏（{exc}），已 Fail-Closed 阻断 sources 与 releases 清理。',
            })
            result['snapshots'].append({'file': entry.name, 'state': 'corrupt'})
            continue

        doc_fp = fingerprint(doc)
        if doc['kind'] == 'active-operation':
            proc = owner_status(doc['owner'])
            if proc in ('active', 'unknown'):
                for row in doc['repos_commits']:
                    result['protected_commits'].add((row['repo'].lower(), row['commit'].lower()))
                for path in doc.get('staging_dirs') or ():
                    result['protected_staging_dirs'].add(path)
                for path in doc.get('release_records') or ():
                    result['protected_release_records'].add(path)
                result['active_leases'].append({
                    'lease_id': doc['lease_id'],
                    'operation': doc['operation'],
                    'process': proc,
                    'repos_commits': doc['repos_commits'],
                })
                result['snapshots'].append({'lease_id': doc['lease_id'], 'kind': doc['kind'], 'state': proc, 'fp': doc_fp})
            else:
                result['expired_leases'].append({
                    'lease_id': doc['lease_id'],
                    'kind': doc['kind'],
                    'path': str(entry),
                    'operation': doc['operation'],
                })
                result['snapshots'].append({'lease_id': doc['lease_id'], 'kind': doc['kind'], 'state': 'exited', 'fp': doc_fp})
        else:
            expires_dt = _parse_iso_utc(doc['expires_at'])
            if expires_dt > now_dt:
                for row in doc['repos_commits']:
                    result['protected_commits'].add((row['repo'].lower(), row['commit'].lower()))
                for path in doc.get('staging_dirs') or ():
                    result['protected_staging_dirs'].add(path)
                for path in doc.get('release_records') or ():
                    result['protected_release_records'].add(path)
                result['preview_leases'].append({
                    'lease_id': doc['lease_id'],
                    'operation': doc['operation'],
                    'expires_at': doc['expires_at'],
                    'repos_commits': doc['repos_commits'],
                })
                result['snapshots'].append({'lease_id': doc['lease_id'], 'kind': doc['kind'], 'state': 'active', 'fp': doc_fp})
            else:
                result['expired_leases'].append({
                    'lease_id': doc['lease_id'],
                    'kind': doc['kind'],
                    'path': str(entry),
                    'operation': doc['operation'],
                    'expires_at': doc['expires_at'],
                })
                result['snapshots'].append({'lease_id': doc['lease_id'], 'kind': doc['kind'], 'state': 'expired', 'fp': doc_fp})

    return result


def write_source_marker(checkout_dir, repo, commit, *, transport=None, checkout_mode='full', sparse_paths=None):
    """Write tool provenance marker inside <checkout_dir>/.git/claude-config-source.json."""
    from .sparse_checkout import normalize_sparse_paths

    checkout_dir = Path(checkout_dir)
    if checkout_dir.is_symlink() or not checkout_dir.is_dir():
        raise ValueError(f'Prepared checkout cannot be a symlink or non-directory: {checkout_dir}')
    git_dir = checkout_dir / '.git'
    if git_dir.is_symlink() or not git_dir.is_dir():
        raise ValueError(f'Prepared checkout is missing .git directory: {checkout_dir}')
    entry = _normalize_commit_entry(repo, commit)
    if transport is not None and (not isinstance(transport, str) or not transport.strip()):
        raise ValueError(f'Invalid source marker transport: {transport!r}')
    if checkout_mode not in _VALID_CHECKOUT_MODES:
        raise ValueError(f'Invalid source marker checkout_mode: {checkout_mode!r}')
    marker_path = git_dir / 'claude-config-source.json'
    if marker_path.is_symlink():
        raise ValueError(f'Source marker cannot be a symlink: {marker_path}')
    doc = {
        'schema_version': 1,
        'kind': 'claude-config-prepared-source',
        'repo': entry['repo'],
        'commit': entry['commit'],
        'transport': transport,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'checkout_mode': checkout_mode,
    }
    if checkout_mode == 'sparse':
        normalized = normalize_sparse_paths(sparse_paths)
        if not normalized:
            raise ValueError('Sparse source marker requires at least one valid relative path')
        doc['sparse_paths'] = list(normalized)
    elif sparse_paths is not None:
        raise ValueError('Full source marker cannot specify sparse_paths')
    atomic_write(marker_path, _encode_json(doc), 0o600)
    return marker_path


def read_source_marker(checkout_dir):
    """Read and validate <checkout_dir>/.git/claude-config-source.json, returning None if absent."""
    from .sparse_checkout import normalize_sparse_paths

    checkout_dir = Path(checkout_dir)
    if checkout_dir.is_symlink() or not checkout_dir.is_dir():
        raise ValueError(f'Prepared checkout cannot be a symlink or non-directory: {checkout_dir}')
    git_dir = checkout_dir / '.git'
    if git_dir.is_symlink():
        raise ValueError(f'Prepared checkout .git cannot be a symlink: {git_dir}')
    if not git_dir.is_dir():
        raise ValueError(f'Prepared checkout is missing .git directory: {checkout_dir}')
    marker_path = git_dir / 'claude-config-source.json'
    if marker_path.is_symlink():
        raise ValueError('Source provenance marker cannot be a symlink')
    if not marker_path.exists():
        return None
    if not marker_path.is_file():
        raise ValueError('Source provenance marker must be a regular file')
    doc = json.loads(marker_path.read_bytes())
    if not isinstance(doc, dict):
        raise ValueError('Source provenance marker must be a JSON object')
    closed(doc, _MARKER_KEYS, ('schema_version', 'kind', 'repo', 'commit', 'created_at'), 'source provenance marker')
    if type(doc.get('schema_version')) is not int or doc['schema_version'] != 1:
        raise ValueError('Unsupported source provenance marker version')
    if doc.get('kind') != 'claude-config-prepared-source':
        raise ValueError('Invalid source provenance marker kind')
    _normalize_commit_entry(doc['repo'], doc['commit'])
    transport = doc.get('transport')
    if transport is not None and (not isinstance(transport, str) or not transport.strip()):
        raise ValueError('Invalid source provenance marker transport')
    created_at = doc.get('created_at')
    if not isinstance(created_at, str) or not created_at:
        raise ValueError('Invalid source provenance marker created_at')
    _parse_iso_utc(created_at)
    mode = doc.get('checkout_mode', 'full')
    if not isinstance(mode, str) or mode not in _VALID_CHECKOUT_MODES:
        raise ValueError(f'Invalid source provenance marker checkout_mode: {mode!r}')
    if mode == 'sparse':
        raw_paths = doc.get('sparse_paths')
        if not isinstance(raw_paths, list) or not raw_paths or not all(isinstance(p, str) for p in raw_paths):
            raise ValueError('Sparse source provenance marker requires a non-empty sparse_paths list')
        try:
            normalized = normalize_sparse_paths(raw_paths)
        except Exception as exc:
            raise ValueError(f'Invalid sparse_paths in source provenance marker: {exc}') from exc
        if not normalized or list(normalized) != raw_paths:
            raise ValueError('Sparse source provenance marker sparse_paths are not normalized')
    elif 'sparse_paths' in doc and doc['sparse_paths'] is not None:
        raise ValueError('Full source provenance marker cannot specify sparse_paths')
    return doc


def write_staging_marker(stage_dir, repo, commit, *, lease_id=None, owner=None):
    """Write tool provenance marker inside a `.fetch-*` staging directory."""
    stage_dir = Path(stage_dir)
    if stage_dir.is_symlink() or not stage_dir.is_dir():
        raise ValueError(f'Staging directory cannot be a symlink or non-directory: {stage_dir}')
    entry = _normalize_commit_entry(repo, commit)
    if lease_id is not None and (not isinstance(lease_id, str) or not _LEASE_ID_RE.fullmatch(lease_id)):
        raise ValueError(f'Invalid staging marker lease_id: {lease_id!r}')
    owner_doc = current_owner() if owner is None else owner
    validate_owner(owner_doc)
    marker_path = stage_dir / STAGING_MARKER_NAME
    if marker_path.is_symlink():
        raise ValueError(f'Staging marker cannot be a symlink: {marker_path}')
    doc = {
        'schema_version': 1,
        'kind': 'claude-config-fetch-staging',
        'repo': entry['repo'],
        'commit': entry['commit'],
        'owner': owner_doc,
        'lease_id': lease_id,
        'created_at': datetime.now(timezone.utc).isoformat(),
    }
    atomic_write(marker_path, _encode_json(doc), 0o600)
    return marker_path


def read_staging_marker(stage_dir):
    """Read and strictly validate `<stage_dir>/.claude-config-staging.json`, returning None if absent."""
    stage_dir = Path(stage_dir)
    if stage_dir.is_symlink() or not stage_dir.is_dir():
        raise ValueError(f'Staging directory cannot be a symlink or non-directory: {stage_dir}')
    marker_path = stage_dir / STAGING_MARKER_NAME
    if marker_path.is_symlink():
        raise ValueError('Staging provenance marker cannot be a symlink')
    if not marker_path.exists():
        return None
    if not marker_path.is_file():
        raise ValueError('Staging provenance marker must be a regular file')
    doc = json.loads(marker_path.read_bytes())
    if not isinstance(doc, dict):
        raise ValueError('Staging provenance marker must be a JSON object')
    closed(
        doc,
        _STAGING_MARKER_KEYS,
        ('schema_version', 'kind', 'repo', 'commit', 'owner', 'created_at'),
        'staging provenance marker',
    )
    if type(doc.get('schema_version')) is not int or doc['schema_version'] != 1:
        raise ValueError('Unsupported staging provenance marker version')
    if doc.get('kind') != 'claude-config-fetch-staging':
        raise ValueError('Invalid staging provenance marker kind')
    _normalize_commit_entry(doc['repo'], doc['commit'])
    validate_owner(doc.get('owner'))
    lease_id = doc.get('lease_id')
    if lease_id is not None and (not isinstance(lease_id, str) or not _LEASE_ID_RE.fullmatch(lease_id)):
        raise ValueError('Invalid staging provenance marker lease_id')
    created_at = doc.get('created_at')
    if not isinstance(created_at, str) or not created_at:
        raise ValueError('Invalid staging provenance marker created_at')
    _parse_iso_utc(created_at)
    return doc
