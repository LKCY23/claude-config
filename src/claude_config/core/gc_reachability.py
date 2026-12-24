"""Phase 1D-2: 9-root Fail-Closed reachability graph and positive-allowlist source checkout gate.

Never mutates `.git/index` (every Git call uses `--no-optional-locks --literal-pathspecs`).
Any unreadable, tampered, symlinked, or missing required root fails closed and blocks
ALL `sources` and `releases` deletions.
"""
from datetime import datetime, timezone
import errno
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess

from .baseline import validate_record
from .catalog_schema import validate_catalog
from .gc_trash import is_macos_finder_ds_store
from .journal import owner_status
from .merge import fingerprint
from .native import parse_json, parse_yaml
from .plugin_locks import validate_local_pins, validate_locks
from .schema import (
    AGENTS,
    COMMIT,
    PLUGIN_LOCK_SUFFIX,
    SchemaError,
    profile_yaml_files,
    validate_catalogs,
    validate_machine,
    validate_machine_profiles,
    within,
)
from .sparse_checkout import build_no_cone_rules
from .storage_locks import inspect_leases, read_source_marker, read_staging_marker

_COMMIT_RE = re.compile(r'^[0-9a-f]{40}$')
_RELEASE_DIR_RE = re.compile(r'^baseline-([0-9a-f]{40})$')
_ORIGIN_URL_RE = re.compile(
    r'^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$'
)
_ALLOWED_GIT_TOP_FILES = frozenset((
    'HEAD', 'FETCH_HEAD', 'config', 'description', 'index',
    'packed-refs', 'shallow', 'claude-config-source.json',
))
_ALLOWED_GIT_TOP_DIRS = frozenset(('hooks', 'info', 'logs', 'objects', 'refs', 'branches'))
_ALLOWED_GIT_INFO_FILES = frozenset(('exclude', 'attributes', 'refs'))
_ALLOWED_GIT_REFS_DIRS = frozenset(('heads', 'tags'))
_ALLOWED_GIT_OBJECTS_INFO_FILES = frozenset(('packs', 'commit-graph'))
_LOOSE_OBJ_DIR_RE = re.compile(r'^[0-9a-f]{2}$')
_LOOSE_OBJ_FILE_RE = re.compile(r'^[0-9a-f]{38}$')
_PACK_FILE_RE = re.compile(r'^(?:pack-[0-9a-f]{40}\.(?:pack|idx|rev|bitmap|mtimes)|multi-pack-index)$')
_PROMISOR_FILE_RE = re.compile(r'^pack-([0-9a-f]{40})\.promisor$')
_ALLOWED_GIT_CONFIG_KEYS = frozenset((
    'core.repositoryformatversion',
    'core.filemode',
    'core.bare',
    'core.logallrefupdates',
    'core.ignorecase',
    'core.precomposeunicode',
    'core.symlinks',
    'core.autocrlf',
    'core.fscache',
    'remote.origin.url',
    'remote.origin.fetch',
    'extensions.objectformat',
    'gc.auto',
))
_ALLOWED_SPARSE_LOCAL_CONFIG_KV = {
    'extensions.worktreeconfig': 'true',
    'remote.origin.promisor': 'true',
    'remote.origin.partialclonefilter': 'blob:none',
}
_REQUIRED_SPARSE_WORKTREE_KV = {
    'core.sparsecheckout': 'true',
    'core.sparsecheckoutcone': 'false',
}
DEFAULT_RELEASE_GRACE_DAYS = 7


def git_readonly(root, *args, text=True, input=None):
    """Run Git in strict read-only mode so `.git/index` is never refreshed or locked."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_NO_LAZY_FETCH'] = '1'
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
        input=input,
        capture_output=True,
        text=text,
        timeout=20,
    )


def parse_origin_repo(remote_url):
    match = _ORIGIN_URL_RE.fullmatch((remote_url or '').strip())
    return match.group(1) if match else None


def _file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _file_sha256_and_git_blob_oid(path, expected_size):
    """Stream a file once to compute both content SHA-256 and exact Git blob SHA-1 OID."""
    sha256 = hashlib.sha256()
    git_sha1 = hashlib.sha1(f'blob {expected_size}\0'.encode('ascii'))
    total = 0
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            sha256.update(chunk)
            git_sha1.update(chunk)
            total += len(chunk)
    if total != expected_size:
        raise ValueError(f'File size changed during hashing: {path}')
    return sha256.hexdigest(), git_sha1.hexdigest()


def _raise_walk_error(exc):
    raise exc


def _total_dir_stats(root, *, reject_git_symlinks=True):
    """Return (file_count, total_logical_bytes) across entire tree without following symlinks."""
    root = Path(root)
    files_count = 0
    total_bytes = 0
    for parent, dirs, files in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        parent_path = Path(parent)
        rel_parent = parent_path.relative_to(root).parts
        in_git = bool(rel_parent) and rel_parent[0] == '.git'
        for d in dirs:
            child = parent_path / d
            if child.is_symlink() and (in_git or d == '.git') and reject_git_symlinks:
                raise ValueError(f'Refusing symlink inside .git: {child}')
        for name in files:
            item = parent_path / name
            st = item.lstat()
            if stat.S_ISLNK(st.st_mode):
                if in_git and reject_git_symlinks:
                    raise ValueError(f'Refusing symlink inside .git: {item}')
                continue
            if stat.S_ISREG(st.st_mode):
                files_count += 1
                total_bytes += st.st_size
    return files_count, total_bytes


def verify_disposable_checkout(checkout_dir, expected_slug, expected_commit, *, expected_repo=None):
    """Positive-allowlist verification that a checkout directory is 100% safe to dispose.

    Checks all 6 gates:
      1. Path/symlink/commit format integrity
      2. Read-only Git identity (toplevel, HEAD, detached HEAD, single remote origin matching slug)
      3. Clean working tree + `--ignored` empty + `ls-files -v` all uppercase `H`
      4. `for-each-ref` completely empty + single worktree
      5. Provenance marker validation (managed or legacy verified)
      6. Full non-.git byte-level SHA-256 + Git blob OID verification (catches equal-length + restored mtime edits)

    Returns dict on pass, or raises ValueError(reason) on any failure.
    """
    checkout_path = Path(checkout_dir)
    if checkout_path.is_symlink() or not checkout_path.is_dir():
        raise ValueError('checkout is missing, a symlink, or not a directory')
    if not _COMMIT_RE.fullmatch(expected_commit):
        raise ValueError(f'commit directory name is not a 40-hex SHA: {expected_commit}')
    git_dir = checkout_path / '.git'
    if git_dir.is_symlink() or not git_dir.is_dir():
        raise ValueError('.git is missing, a symlink, or not a regular git directory')

    resolved_root = checkout_path.resolve()

    # Gate 2: Repo identity & detached HEAD
    rev = git_readonly(resolved_root, 'rev-parse', '--show-toplevel', 'HEAD', 'HEAD^{tree}')
    if rev.returncode != 0:
        raise ValueError('git rev-parse failed')
    lines = rev.stdout.splitlines()
    if len(lines) != 3:
        raise ValueError('unexpected git rev-parse output')
    toplevel, head_sha, tree_sha = lines[0].strip(), lines[1].strip(), lines[2].strip()
    if Path(toplevel).resolve() != resolved_root:
        raise ValueError('git toplevel disagrees with checkout directory')
    if head_sha != expected_commit:
        raise ValueError(f'HEAD ({head_sha}) disagrees with directory commit ({expected_commit})')

    sym_ref = git_readonly(resolved_root, 'symbolic-ref', '-q', 'HEAD')
    if sym_ref.returncode == 0:
        raise ValueError(f'checkout is on a local branch ({sym_ref.stdout.strip()}), not detached HEAD')

    remotes_res = git_readonly(resolved_root, 'remote')
    if remotes_res.returncode != 0:
        raise ValueError('git remote inspection failed')
    remotes = [r.strip() for r in remotes_res.stdout.splitlines() if r.strip()]
    if remotes != ['origin']:
        raise ValueError(f'unexpected git remotes: {remotes!r}')

    url_res = git_readonly(resolved_root, 'remote', 'get-url', '--all', 'origin')
    if url_res.returncode != 0:
        raise ValueError('git remote get-url origin failed')
    fetch_urls = [u.strip() for u in url_res.stdout.splitlines() if u.strip()]
    if len(fetch_urls) != 1:
        raise ValueError(f'unexpected origin URLs: {fetch_urls!r}')
    origin_url = fetch_urls[0]
    push_res = git_readonly(resolved_root, 'remote', 'get-url', '--push', '--all', 'origin')
    if push_res.returncode != 0:
        raise ValueError('git remote get-url --push origin failed')
    push_urls = [u.strip() for u in push_res.stdout.splitlines() if u.strip()]
    if push_urls != [origin_url]:
        raise ValueError(f'unexpected origin push URLs: {push_urls!r}')
    repo = parse_origin_repo(origin_url)
    if repo is None:
        raise ValueError(f'unrecognized origin URL: {origin_url!r}')
    if repo.replace('/', '--').lower() != expected_slug.lower():
        raise ValueError(f'origin repo ({repo}) disagrees with directory slug ({expected_slug})')
    if expected_repo is not None and repo.lower() != expected_repo.lower():
        raise ValueError(f'origin repo ({repo}) disagrees with expected repo ({expected_repo})')

    # Gate 5 (early read): Provenance marker (determines full vs managed sparse mode)
    marker = read_source_marker(resolved_root)
    if marker is not None:
        if marker['repo'].lower() != repo.lower() or marker['commit'].lower() != expected_commit.lower():
            raise ValueError('source provenance marker disagrees with checkout identity')
        provenance = 'managed_source_marker'
        is_sparse = marker.get('checkout_mode') == 'sparse'
    else:
        provenance = 'legacy_verified_checkout'
        is_sparse = False

    # Gate 3: Status (--ignored) empty + ls-files -v (H only for full; H/S for managed sparse)
    st_res = git_readonly(resolved_root, 'status', '--porcelain', '-z', '--untracked-files=all', '--ignored', text=False)
    if st_res.returncode != 0:
        raise ValueError('git status failed')
    if st_res.stdout:
        tokens = [tok for tok in st_res.stdout.split(b'\0') if tok]
        only_finder_ds_store = bool(tokens)
        for tok in tokens:
            if len(tok) < 4 or tok[:2] not in (b'??', b'!!') or tok[2:3] != b' ':
                only_finder_ds_store = False
                break
            try:
                rel_str = tok[3:].decode('utf-8')
            except UnicodeDecodeError:
                only_finder_ds_store = False
                break
            if not is_macos_finder_ds_store(resolved_root / rel_str):
                only_finder_ds_store = False
                break
        if only_finder_ds_store:
            raise ValueError('working tree contains only macOS Finder .DS_Store (remove manually if confirmed safe, then re-run gc)')
        raise ValueError('working tree has modified, untracked, or ignored files')

    ls_v = git_readonly(resolved_root, 'ls-files', '-v', '-z', text=False)
    if ls_v.returncode != 0:
        raise ValueError('git ls-files -v failed')
    actual_h = set()
    actual_s = set()
    for entry in ls_v.stdout.split(b'\0'):
        if not entry:
            continue
        if len(entry) < 3 or entry[1:2] != b' ':
            raise ValueError('malformed git ls-files -v entry')
        flag = entry[:1]
        rel = entry[2:].decode('utf-8')
        if flag == b'H':
            actual_h.add(rel)
        elif is_sparse and flag == b'S':
            actual_s.add(rel)
        else:
            raise ValueError('index contains hidden flag (skip-worktree / assume-unchanged / non-H)')

    # Gate 4: Positive refs & worktree allowlist
    refs_res = git_readonly(resolved_root, 'for-each-ref', '--format=%(refname)')
    if refs_res.returncode != 0:
        raise ValueError('git for-each-ref failed')
    refs = [r.strip() for r in refs_res.stdout.splitlines() if r.strip()]
    if refs:
        raise ValueError(f'checkout contains unexpected refs: {", ".join(refs[:3])}')

    wt_res = git_readonly(resolved_root, 'worktree', 'list', '--porcelain')
    if wt_res.returncode != 0:
        raise ValueError('git worktree list failed')
    worktrees = [
        Path(line.removeprefix('worktree ')).resolve()
        for line in wt_res.stdout.splitlines()
        if line.startswith('worktree ')
    ]
    if worktrees != [resolved_root]:
        raise ValueError('checkout has additional linked worktrees')

    # Reject in-progress git operations or detached-HEAD local commits preserved in ORIG_HEAD / reflog
    for special_name in (
        'ORIG_HEAD',
        'MERGE_HEAD',
        'CHERRY_PICK_HEAD',
        'REVERT_HEAD',
        'BISECT_HEAD',
        'rebase-merge',
        'rebase-apply',
    ):
        special_path = git_dir / special_name
        if special_path.is_symlink() or special_path.exists():
            raise ValueError(f'checkout contains residual git state ({special_name})')

    head_log = git_dir / 'logs' / 'HEAD'
    if head_log.is_symlink():
        raise ValueError('checkout .git/logs/HEAD is a symlink')
    if head_log.is_file():
        zero_sha = '0' * 40
        for raw_line in head_log.read_text(encoding='utf-8', errors='replace').splitlines():
            parts = raw_line.split()
            if len(parts) < 2:
                raise ValueError('checkout .git/logs/HEAD is malformed')
            old_sha, new_sha = parts[0], parts[1]
            if old_sha not in (zero_sha, expected_commit) or new_sha != expected_commit:
                raise ValueError('checkout reflog references additional local commits')

    # Positive allowlist for `.git/` layout & hooks + deterministic metadata fingerprint
    allowed_top_files = (
        _ALLOWED_GIT_TOP_FILES | {'config.worktree'} if is_sparse else _ALLOWED_GIT_TOP_FILES
    )
    allowed_info_files = (
        _ALLOWED_GIT_INFO_FILES | {'sparse-checkout'} if is_sparse else _ALLOWED_GIT_INFO_FILES
    )
    git_meta_entries = []
    for item in sorted(git_dir.iterdir(), key=lambda p: p.name):
        if item.is_symlink():
            raise ValueError(f'checkout .git contains symlink: {item.name}')
        if item.is_dir():
            if item.name not in _ALLOWED_GIT_TOP_DIRS:
                raise ValueError(f'checkout .git contains unexpected directory: {item.name}')
            git_meta_entries.append(['dir', item.name])
        elif item.is_file():
            if item.name not in allowed_top_files:
                raise ValueError(f'checkout .git contains unexpected file: {item.name}')
            if item.name != 'index':
                git_meta_entries.append(['file', item.name, _file_sha256(item)])
            else:
                git_meta_entries.append(['file', 'index'])
        else:
            raise ValueError(f'checkout .git contains non-regular entry: {item.name}')

    hooks_dir = git_dir / 'hooks'
    if hooks_dir.is_dir():
        for hook in sorted(hooks_dir.iterdir(), key=lambda p: p.name):
            if hook.is_symlink() or not hook.is_file():
                raise ValueError(f'checkout .git/hooks contains non-file entry: {hook.name}')
            if not hook.name.endswith('.sample'):
                raise ValueError(f'checkout contains local git hook: .git/hooks/{hook.name}')
            git_meta_entries.append(['hook', hook.name, _file_sha256(hook)])

    info_dir = git_dir / 'info'
    if info_dir.is_dir():
        for info_item in sorted(info_dir.iterdir(), key=lambda p: p.name):
            if info_item.is_symlink() or not info_item.is_file():
                raise ValueError(f'checkout .git/info contains non-file entry: {info_item.name}')
            if info_item.name not in allowed_info_files:
                raise ValueError(f'checkout .git/info contains unexpected file: {info_item.name}')
            git_meta_entries.append(['info', info_item.name, _file_sha256(info_item)])

    branches_dir = git_dir / 'branches'
    if branches_dir.is_dir() and any(branches_dir.iterdir()):
        raise ValueError('checkout .git/branches is non-empty')

    logs_dir = git_dir / 'logs'
    if logs_dir.is_dir():
        for log_item in sorted(logs_dir.iterdir(), key=lambda p: p.name):
            if log_item.is_symlink():
                raise ValueError(f'checkout .git/logs contains symlink: {log_item.name}')
            if log_item.name == 'HEAD' and log_item.is_file():
                git_meta_entries.append(['log', 'HEAD', _file_sha256(log_item)])
            elif log_item.name == 'refs' and log_item.is_dir():
                for _p, _ds, fs in os.walk(log_item, followlinks=False, onerror=_raise_walk_error):
                    if fs:
                        raise ValueError('checkout .git/logs/refs contains unexpected reflogs')
            else:
                raise ValueError(f'checkout .git/logs contains unexpected entry: {log_item.name}')

    # Positive allowlist for `.git/config` local keys (strictly tightened; no blanket extensions.*)
    cfg_res = git_readonly(resolved_root, 'config', '--local', '--list', '--null')
    if cfg_res.returncode != 0:
        raise ValueError('git config --local --list failed')
    for raw_cfg in cfg_res.stdout.split('\0'):
        if not raw_cfg:
            continue
        if '\n' in raw_cfg:
            cfg_key, cfg_val = raw_cfg.split('\n', 1)
        else:
            cfg_key, cfg_val = raw_cfg, ''
        cfg_key = cfg_key.strip().lower()
        cfg_val_norm = cfg_val.strip().lower()
        if cfg_key in _ALLOWED_GIT_CONFIG_KEYS:
            continue
        if is_sparse and cfg_key in _ALLOWED_SPARSE_LOCAL_CONFIG_KV:
            if cfg_val_norm != _ALLOWED_SPARSE_LOCAL_CONFIG_KV[cfg_key]:
                raise ValueError(f'checkout .git/config has unexpected value for {cfg_key}: {cfg_val!r}')
            continue
        raise ValueError(f'checkout .git/config contains unexpected local setting: {cfg_key}')

    # Strict allowlist for `.git/config.worktree` in sparse mode
    if is_sparse:
        wt_cfg_file = git_dir / 'config.worktree'
        if wt_cfg_file.is_symlink() or not wt_cfg_file.is_file():
            raise ValueError('sparse checkout is missing regular .git/config.worktree')
        wt_cfg_res = git_readonly(resolved_root, 'config', '--worktree', '--list', '--null')
        if wt_cfg_res.returncode != 0:
            raise ValueError('git config --worktree --list failed')
        seen_wt_kv = {}
        for raw_cfg in wt_cfg_res.stdout.split('\0'):
            if not raw_cfg:
                continue
            if '\n' in raw_cfg:
                k, v = raw_cfg.split('\n', 1)
            else:
                k, v = raw_cfg, ''
            k_norm = k.strip().lower()
            v_norm = v.strip().lower()
            if k_norm not in _REQUIRED_SPARSE_WORKTREE_KV or v_norm != _REQUIRED_SPARSE_WORKTREE_KV[k_norm]:
                raise ValueError(f'sparse checkout .git/config.worktree contains unexpected setting: {k_norm}={v_norm!r}')
            seen_wt_kv[k_norm] = v_norm
        if seen_wt_kv != _REQUIRED_SPARSE_WORKTREE_KV:
            raise ValueError('sparse checkout .git/config.worktree does not match required --no-cone configuration')

    # Positive allowlist for `.git/refs/` (no files, no symlinks, only empty heads/tags directories)
    refs_dir = git_dir / 'refs'
    if refs_dir.is_symlink():
        raise ValueError('checkout .git/refs is a symlink')
    if refs_dir.is_dir():
        for ref_item in sorted(refs_dir.iterdir(), key=lambda p: p.name):
            if ref_item.is_symlink() or not ref_item.is_dir():
                raise ValueError(f'checkout .git/refs contains unexpected entry: {ref_item.name}')
            if ref_item.name not in _ALLOWED_GIT_REFS_DIRS:
                raise ValueError(f'checkout .git/refs contains unexpected directory: {ref_item.name}')
            if any(ref_item.iterdir()):
                raise ValueError(f'checkout .git/refs/{ref_item.name} is non-empty')
            git_meta_entries.append(['refs_dir', ref_item.name])

    # Positive allowlist & full content hashing for `.git/objects/` (reject alternates, arbitrary files, symlinks)
    objects_dir = git_dir / 'objects'
    if objects_dir.is_symlink() or not objects_dir.is_dir():
        raise ValueError('checkout .git/objects is missing or a symlink')
    for obj_top in sorted(objects_dir.iterdir(), key=lambda p: p.name):
        if obj_top.is_symlink() or not obj_top.is_dir():
            raise ValueError(f'checkout .git/objects contains unexpected entry: {obj_top.name}')
        if _LOOSE_OBJ_DIR_RE.fullmatch(obj_top.name):
            for leaf in sorted(obj_top.iterdir(), key=lambda p: p.name):
                st = leaf.lstat()
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise ValueError(f'checkout .git/objects/{obj_top.name} contains non-regular entry: {leaf.name}')
                if not _LOOSE_OBJ_FILE_RE.fullmatch(leaf.name):
                    raise ValueError(f'checkout .git/objects/{obj_top.name} contains non-object file: {leaf.name}')
                git_meta_entries.append(['object', f'{obj_top.name}/{leaf.name}', st.st_size, _file_sha256(leaf)])
        elif obj_top.name == 'pack':
            for leaf in sorted(obj_top.iterdir(), key=lambda p: p.name):
                st = leaf.lstat()
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise ValueError(f'checkout .git/objects/pack contains non-regular entry: {leaf.name}')
                promisor_m = _PROMISOR_FILE_RE.fullmatch(leaf.name) if is_sparse else None
                if promisor_m is not None:
                    pack_sha = promisor_m.group(1)
                    pair_pack = obj_top / f'pack-{pack_sha}.pack'
                    pair_idx = obj_top / f'pack-{pack_sha}.idx'
                    if (
                        pair_pack.is_symlink() or not pair_pack.is_file()
                        or pair_idx.is_symlink() or not pair_idx.is_file()
                    ):
                        raise ValueError(f'checkout .git/objects/pack/{leaf.name} is missing paired .pack/.idx')
                elif not _PACK_FILE_RE.fullmatch(leaf.name):
                    raise ValueError(f'checkout .git/objects/pack contains unexpected file: {leaf.name}')
                git_meta_entries.append(['object', f'pack/{leaf.name}', st.st_size, _file_sha256(leaf)])
        elif obj_top.name == 'info':
            for leaf in sorted(obj_top.iterdir(), key=lambda p: p.name):
                st = leaf.lstat()
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise ValueError(f'checkout .git/objects/info contains non-regular entry: {leaf.name}')
                if leaf.name not in _ALLOWED_GIT_OBJECTS_INFO_FILES:
                    raise ValueError(f'checkout .git/objects/info contains unexpected file: {leaf.name}')
                git_meta_entries.append(['object', f'info/{leaf.name}', st.st_size, _file_sha256(leaf)])
        else:
            raise ValueError(f'checkout .git/objects contains unexpected directory: {obj_top.name}')

    # Reject dangling/unreachable local Git objects not reachable from fixed HEAD (offline!)
    if is_sparse:
        rev_objs_res = git_readonly(resolved_root, 'rev-list', '--objects', '--missing=allow-promisor', 'HEAD')
    else:
        rev_objs_res = git_readonly(resolved_root, 'rev-list', '--objects', 'HEAD')
    if rev_objs_res.returncode != 0:
        raise ValueError('git rev-list --objects HEAD failed')
    reachable_oids = {line.split()[0] for line in rev_objs_res.stdout.splitlines() if line.strip()}
    all_objs_res = git_readonly(resolved_root, 'cat-file', '--batch-all-objects', '--batch-check=%(objectname)')
    if all_objs_res.returncode != 0:
        raise ValueError('git cat-file --batch-all-objects failed')
    all_oids = {line.strip() for line in all_objs_res.stdout.splitlines() if line.strip()}
    if all_oids - reachable_oids:
        raise ValueError('checkout contains unreachable/dangling local git objects')

    # Gate 6: Full tracked stage + sparse rules/H/S bidirectional verification + disk byte SHA-256 & Git blob OID check
    stage_res = git_readonly(resolved_root, 'ls-files', '--stage', '-z', text=False)
    if stage_res.returncode != 0:
        raise ValueError('git ls-files --stage failed')
    stage_digest = hashlib.sha256(stage_res.stdout).hexdigest()
    tracked_regular = {}
    tracked_symlinks = {}
    tracked_submodules = set()
    for raw_row in stage_res.stdout.split(b'\0'):
        if not raw_row:
            continue
        meta_bytes, path_bytes = raw_row.split(b'\t', 1)
        mode, oid, stage_num = meta_bytes.decode('ascii').split()
        if stage_num != '0':
            raise ValueError('checkout contains unmerged index stage')
        rel_posix = path_bytes.decode('utf-8')
        if mode == '120000':
            tracked_symlinks[rel_posix] = oid
        elif mode == '160000':
            tracked_submodules.add(rel_posix)
        else:
            tracked_regular[rel_posix] = oid

    all_tracked_paths = set(tracked_regular) | set(tracked_symlinks) | tracked_submodules
    if (actual_h | actual_s) != all_tracked_paths:
        raise ValueError('git ls-files -v entries disagree with staged index entries')

    if is_sparse:
        sparse_file = git_dir / 'info' / 'sparse-checkout'
        if sparse_file.is_symlink() or not sparse_file.is_file():
            raise ValueError('sparse checkout is missing regular .git/info/sparse-checkout')
        try:
            expected_rules = build_no_cone_rules(marker['sparse_paths'], all_tracked_paths)
        except SchemaError as exc:
            raise ValueError(f'sparse checkout marker paths invalid for commit tree: {exc}') from exc
        if sparse_file.read_bytes() != expected_rules:
            raise ValueError('checkout .git/info/sparse-checkout disagrees with source provenance marker')
        check_input = b''.join(p.encode('utf-8') + b'\0' for p in sorted(all_tracked_paths))
        rules_res = git_readonly(
            resolved_root,
            'sparse-checkout', 'check-rules', '-z',
            text=False,
            input=check_input,
        )
        if rules_res.returncode != 0:
            raise ValueError('git sparse-checkout check-rules failed')
        expected_h = {p.decode('utf-8') for p in rules_res.stdout.split(b'\0') if p}
        expected_s = all_tracked_paths - expected_h
        if actual_h != expected_h or actual_s != expected_s:
            raise ValueError('sparse checkout index H/S flags disagree with sparse-checkout rules')
        # Block excluded-path smuggling: NO skip-worktree path may exist on disk!
        for rel in sorted(actual_s):
            excluded_path = resolved_root / rel
            try:
                os.lstat(excluded_path)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                    continue
                raise ValueError(f'cannot verify absence of excluded sparse path: {rel}') from exc
            raise ValueError(f'excluded sparse path unexpectedly exists on disk: {rel}')
        expected_regular = {k: v for k, v in tracked_regular.items() if k in actual_h}
        expected_symlinks = {k: v for k, v in tracked_symlinks.items() if k in actual_h}
        expected_submodules = tracked_submodules & actual_h
        allowed_sparse_dirs = set()
        for rel in actual_h:
            parts = rel.split('/')
            for idx in range(1, len(parts)):
                allowed_sparse_dirs.add('/'.join(parts[:idx]))
    else:
        expected_regular = tracked_regular
        expected_symlinks = tracked_symlinks
        expected_submodules = tracked_submodules
        allowed_sparse_dirs = None

    disk_entries = []
    seen_regular = set()
    seen_symlinks = set()

    for parent, dirs, files in os.walk(resolved_root, followlinks=False, onerror=_raise_walk_error):
        parent_path = Path(parent)
        dirs.sort()
        files.sort()
        if parent_path == resolved_root and '.git' in dirs:
            dirs.remove('.git')
        # Check directories (skip empty gitlink dirs for uninitialized submodules; reject unexpected symlink dirs)
        kept_dirs = []
        for d in dirs:
            child = parent_path / d
            rel = child.relative_to(resolved_root).as_posix()
            if child.is_symlink():
                if rel not in expected_symlinks:
                    raise ValueError(f'unexpected symlink directory in working tree: {rel}')
                target_bytes = os.readlink(child).encode('utf-8')
                blob_oid = hashlib.sha1(f'blob {len(target_bytes)}\0'.encode('ascii') + target_bytes).hexdigest()
                if blob_oid != expected_symlinks[rel]:
                    raise ValueError(f'tracked symlink target differs from Git blob: {rel}')
                seen_symlinks.add(rel)
                disk_entries.append(['symlink', rel, hashlib.sha256(target_bytes).hexdigest()])
                continue
            if rel in expected_submodules:
                # Submodule mount point: refuse if populated (could hold unreferenced or modified nested checkout)
                if any(child.iterdir()):
                    raise ValueError(f'checkout contains populated submodule directory: {rel}')
                disk_entries.append(['submodule', rel])
                continue
            if allowed_sparse_dirs is not None and rel not in allowed_sparse_dirs:
                raise ValueError(f'unexpected directory in sparse checkout: {rel}')
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for name in files:
            item = parent_path / name
            rel = item.relative_to(resolved_root).as_posix()
            st = item.lstat()
            if stat.S_ISLNK(st.st_mode):
                if rel not in expected_symlinks:
                    raise ValueError(f'unexpected untracked symlink in working tree: {rel}')
                target_bytes = os.readlink(item).encode('utf-8')
                blob_oid = hashlib.sha1(f'blob {len(target_bytes)}\0'.encode('ascii') + target_bytes).hexdigest()
                if blob_oid != expected_symlinks[rel]:
                    raise ValueError(f'tracked symlink target differs from Git blob: {rel}')
                seen_symlinks.add(rel)
                disk_entries.append(['symlink', rel, hashlib.sha256(target_bytes).hexdigest()])
            elif stat.S_ISREG(st.st_mode):
                if rel not in expected_regular:
                    raise ValueError(f'untracked file on disk: {rel}')
                file_sha, blob_oid = _file_sha256_and_git_blob_oid(item, st.st_size)
                if blob_oid != expected_regular[rel]:
                    raise ValueError(f'working tree file bytes differ from Git blob: {rel}')
                seen_regular.add(rel)
                disk_entries.append(['file', rel, st.st_size, file_sha])
            else:
                raise ValueError(f'non-regular filesystem entry in working tree: {rel}')

    if seen_regular != set(expected_regular) or seen_symlinks != set(expected_symlinks):
        raise ValueError('working tree is missing tracked files')

    disk_entries.sort()
    files_count, total_bytes = _total_dir_stats(resolved_root, reject_git_symlinks=True)

    content_fp = fingerprint({
        'repo': repo.lower(),
        'commit': expected_commit,
        'origin_url': origin_url,
        'head_tree': tree_sha,
        'stage_sha256': stage_digest,
        'git_metadata': git_meta_entries,
        'working_tree': disk_entries,
    })

    return {
        'repo': repo,
        'commit': expected_commit,
        'origin_url': origin_url,
        'provenance': provenance,
        'fingerprint': content_fp,
        'files': files_count,
        'logical_bytes': total_bytes,
        'has_tracked_symlinks': bool(tracked_symlinks),
    }


def _scan_strings_for_sources(value, sources_lexical, sources_resolved, pinned_paths, reachable, reachable_slugs):
    """Recursively scan parsed JSON/YAML docs for any path pointing under .state/sources/."""
    if isinstance(value, str):
        if '/sources/' in value or value.startswith('sources/'):
            candidate = Path(value)
            for base in (sources_lexical, sources_resolved):
                try:
                    rel = candidate.relative_to(base)
                except ValueError:
                    try:
                        rel = candidate.resolve().relative_to(base)
                    except (ValueError, OSError):
                        continue
                if len(rel.parts) >= 2 and _COMMIT_RE.fullmatch(rel.parts[1]):
                    checkout = (sources_resolved / rel.parts[0] / rel.parts[1]).resolve()
                    pinned_paths.add(str(checkout))
                    slug = rel.parts[0]
                    commit_lower = rel.parts[1].lower()
                    reachable_slugs.add((slug.lower(), commit_lower))
                    if '--' in slug:
                        owner, _, name = slug.partition('--')
                        if owner and name:
                            reachable.add((f'{owner}/{name}'.lower(), commit_lower))
                    break
    elif isinstance(value, dict):
        for k, v in value.items():
            _scan_strings_for_sources(k, sources_lexical, sources_resolved, pinned_paths, reachable, reachable_slugs)
            _scan_strings_for_sources(v, sources_lexical, sources_resolved, pinned_paths, reachable, reachable_slugs)
    elif isinstance(value, list):
        for item in value:
            _scan_strings_for_sources(item, sources_lexical, sources_resolved, pinned_paths, reachable, reachable_slugs)


def _add_catalogs_doc(
    doc,
    *,
    machine_roots,
    catalog_entries,
    reachable,
    requires_expansion=True,
    alias_catalog_map=None,
):
    for alias, entry in doc['catalogs'].items():
        repo = entry['repo']
        commit = entry['commit'].lower()
        path = entry['path']
        reachable.add((repo.lower(), commit))
        if alias_catalog_map is not None:
            alias_catalog_map.setdefault(alias, set()).add((repo, path))
        hint = machine_roots.get(alias) if machine_roots else None
        if hint == 'auto':
            hint = None
        catalog_entries.append({
            'alias': alias,
            'repo': repo,
            'commit': commit,
            'path': path,
            'checkout_hint': hint,
            'requires_expansion': requires_expansion,
        })


def _collect_managed_resource_refs(doc, *, source_label, managed_resource_refs):
    """Extract (alias, catalog_commit) pins from managed/*.json `resources` entries."""
    resources = doc.get('resources') if isinstance(doc, dict) else None
    if not isinstance(resources, dict):
        return
    for ref, rec in resources.items():
        if not isinstance(ref, str) or '@' not in ref or not isinstance(rec, dict):
            continue
        alias = ref.split('@', 1)[1]
        cat_commit = rec.get('catalog_commit')
        if isinstance(cat_commit, str) and _COMMIT_RE.fullmatch(cat_commit.lower()):
            managed_resource_refs.append((source_label, alias, cat_commit.lower()))


def _add_locks_doc(doc, *, reachable, catalog_entries):
    for pin in doc.get('plugins', {}).values():
        cat = pin['catalog']
        src = pin['source']
        reachable.add((cat['repo'].lower(), cat['commit'].lower()))
        reachable.add((src['repo'].lower(), src['commit'].lower()))
        catalog_entries.append({
            'alias': None,
            'repo': cat['repo'],
            'commit': cat['commit'].lower(),
            'path': cat['path'],
            'checkout_hint': None,
            'requires_expansion': False,
        })


def _add_local_pins_doc(doc, *, reachable, catalog_entries):
    for entry in doc.get('profiles', {}).values():
        _add_locks_doc({'plugins': entry.get('plugins', {})}, reachable=reachable, catalog_entries=catalog_entries)


def _classify_config_backup_path(op_path_str, config_dir, machine_path, state_root, *, owner=None):
    if owner == 'catalog-baseline-selection':
        return 'catalogs'
    if owner == 'catalog-prepared-root':
        return 'machine'
    p = Path(op_path_str)
    name = p.name
    parent_name = p.parent.name
    if name == 'catalogs.yaml':
        return 'catalogs'
    if name == 'machine.yaml' or (machine_path is not None and p.resolve() == Path(machine_path).resolve()):
        return 'machine'
    if parent_name == 'machines' and name.endswith('.yaml'):
        return 'machine_profile'
    if name.endswith(PLUGIN_LOCK_SUFFIX):
        return 'plugin_lock'
    if name == 'local-pins.yaml':
        return 'local_pins'
    if parent_name == 'managed' and name.endswith('.json'):
        return 'managed'
    if parent_name == 'managed-apps' and name.endswith('.json'):
        return 'managed_apps'
    return None


def _verify_and_expand_catalog(
    entry,
    *,
    state_root,
    release_sha_index,
    reachable,
    blockers,
    expanded_cache,
):
    """Root 9: Git-object-level verification and two-level external dependency expansion."""
    repo = entry['repo']
    commit = entry['commit'].lower()
    rel_cat_dir = entry['path']
    alias = entry['alias']
    requires_expansion = entry['requires_expansion']

    if entry.get('checkout_hint'):
        checkout = Path(entry['checkout_hint']).expanduser().absolute()
    else:
        checkout = state_root / 'sources' / repo.replace('/', '--') / commit

    cache_key = (str(checkout.resolve()) if checkout.exists() else str(checkout), repo.lower(), commit, rel_cat_dir, alias)
    if cache_key in expanded_cache:
        return
    expanded_cache.add(cache_key)

    if checkout.is_symlink():
        blockers.append({
            'code': 'symlink_reachable_catalog',
            'path': ['gc', 'sources', repo, commit],
            'reason': f'可达 catalog checkout 是符号链接（{checkout}），已 Fail-Closed 阻断 sources 与 releases 清理。',
        })
        return

    if not checkout.is_dir():
        if requires_expansion:
            blockers.append({
                'code': 'missing_required_catalog_checkout',
                'path': ['gc', 'sources', repo, commit],
                'reason': f'缺少必需的 catalog checkout（{repo}@{commit[:8]}），无法展开其 external 依赖，已 Fail-Closed 阻断 sources 与 releases 清理。',
            })
        return

    try:
        resolved_checkout = checkout.resolve()
        rev = git_readonly(resolved_checkout, 'rev-parse', '--show-toplevel', 'HEAD')
        if rev.returncode != 0:
            raise ValueError('git rev-parse failed')
        lines = rev.stdout.splitlines()
        if len(lines) != 2 or Path(lines[0].strip()).resolve() != resolved_checkout:
            raise ValueError('catalog checkout is not a git repository root')
        if lines[1].strip() != commit:
            raise ValueError(f'catalog checkout HEAD ({lines[1].strip()}) disagrees with pinned commit ({commit})')

        url_res = git_readonly(resolved_checkout, 'remote', 'get-url', 'origin')
        if url_res.returncode != 0:
            raise ValueError('cannot inspect catalog origin remote')
        origin_repo = parse_origin_repo(url_res.stdout.strip())
        if origin_repo is None or origin_repo.lower() != repo.lower():
            raise ValueError(f'catalog checkout origin ({origin_repo}) disagrees with declared repo ({repo})')

        cat_dir = within(resolved_checkout, rel_cat_dir)
        cat_file = cat_dir / 'catalog.json'
        if cat_file.is_symlink() or not cat_file.is_file():
            raise ValueError('catalog.json is missing or a symlink')
        disk_bytes = cat_file.read_bytes()
        rel_posix = cat_file.relative_to(resolved_checkout).as_posix()

        obj_res = git_readonly(resolved_checkout, 'show', f'{commit}:{rel_posix}', text=False)
        if obj_res.returncode != 0:
            raise ValueError(f'git show {commit}:{rel_posix} failed')
        if disk_bytes != obj_res.stdout:
            raise ValueError('workspace catalog.json differs from pinned Git object')

        if alias is not None:
            expected_sha = release_sha_index.get((repo.lower(), commit, alias))
            if expected_sha is not None and hashlib.sha256(disk_bytes).hexdigest() != expected_sha:
                raise ValueError('catalog.json SHA-256 differs from baseline release record')

        doc = parse_json(disk_bytes)
        validate_catalog(doc)
        if alias is not None and doc.get('name') != alias:
            raise ValueError(f"catalog name ({doc.get('name')!r}) disagrees with alias ({alias!r})")

        for item in doc.get('resources', {}).values():
            src = item.get('source') or {}
            if src.get('kind') == 'external' and src.get('repo') and src.get('commit'):
                reachable.add((src['repo'].lower(), src['commit'].lower()))
    except (OSError, ValueError, SchemaError, TypeError) as exc:
        blockers.append({
            'code': 'invalid_reachable_catalog',
            'path': ['gc', 'sources', repo, commit],
            'reason': f'可达 catalog {repo}@{commit[:8]} 校验失败（{exc}），已 Fail-Closed 阻断 sources 与 releases 清理。',
        })


def _max_dir_mtime(directory):
    latest = 0.0
    for parent, _dirs, files in os.walk(directory, followlinks=False, onerror=_raise_walk_error):
        parent_path = Path(parent)
        try:
            st_p = parent_path.lstat()
            if st_p.st_mtime > latest:
                latest = st_p.st_mtime
        except OSError:
            pass
        for name in files:
            item = parent_path / name
            st = item.lstat()
            if st.st_mtime > latest:
                latest = st.st_mtime
    return latest


def plan_sources_and_releases_gc(
    state_root,
    *,
    config_dir=None,
    machine_path=None,
    retained_runs=None,
    keep_releases=2,
    release_grace_days=DEFAULT_RELEASE_GRACE_DAYS,
    now_ts=None,
    upstream_blockers=(),
    selected=False,
    require_config_dir=False,
):
    """Build the 9-root Fail-Closed reachability graph and plan disposable sources/releases/staging deletions."""
    from .gc_trash import directory_content_sha256

    state_root = Path(state_root).expanduser().absolute()
    now_ts = datetime.now(timezone.utc).timestamp() if now_ts is None else float(now_ts)
    sources_lexical = state_root / 'sources'
    sources_resolved = sources_lexical if sources_lexical.is_symlink() else sources_lexical.resolve()

    reachable = set()          # set[(repo_lower, commit_lower)]
    reachable_slugs = set()    # set[(slug_lower, commit_lower)]
    pinned_paths = set()       # set[str(resolved_checkout_path)]
    catalog_entries = []       # list[dict]
    alias_catalog_map = {}     # alias -> set[(repo, path)]
    managed_resource_refs = [] # list[(source_label, alias, catalog_commit)]
    root_fingerprints = {}
    blockers = list(upstream_blockers)
    warnings = []
    actions = []
    protected_dirty_or_invalid = []
    overview = {
        'checked': True,
        'write_enabled': True,
        'selected': bool(selected),
        'checkouts': 0,
        'reachable_commits': 0,
        'disposable_checkouts': 0,
        'disposable_releases': 0,
        'disposable_staging_dirs': 0,
        'dirty_or_invalid': 0,
        'dirty_or_invalid_details': protected_dirty_or_invalid,
        'active_leases': 0,
        'preview_leases': 0,
        'note': 'Phase 1D 9 类可达性根 + 正向白名单门禁检查。',
    }

    # Resolve machine_path & config_dir
    machine_doc = None
    machine_roots = {}
    if machine_path is not None:
        mpath = Path(machine_path).expanduser().absolute()
        if mpath.is_symlink():
            blockers.append({
                'code': 'symlink_machine_file',
                'path': ['gc', 'sources', 'machine.yaml'],
                'reason': f'machine.yaml 是符号链接（{mpath}），已阻断 sources 与 releases 清理。',
            })
        elif mpath.is_file():
            try:
                raw = mpath.read_bytes()
                machine_doc = validate_machine(parse_yaml(raw))
                root_fingerprints['machine.yaml'] = hashlib.sha256(raw).hexdigest()
                machine_roots = dict(machine_doc.get('catalog_roots') or {})
                for alias, val in machine_roots.items():
                    if isinstance(val, str) and val != 'auto':
                        pinned_paths.add(str(Path(val).expanduser().resolve()))
                if config_dir is None:
                    config_dir = Path(machine_doc['config_dir']).expanduser().absolute()
            except (OSError, ValueError, SchemaError) as exc:
                blockers.append({
                    'code': 'corrupt_machine_file',
                    'path': ['gc', 'sources', 'machine.yaml'],
                    'reason': f'machine.yaml 无法解析（{exc}），已阻断 sources 与 releases 清理。',
                })

    if config_dir is None:
        inferred = state_root.parent
        if (inferred / 'catalogs.yaml').is_file() or (inferred / 'profiles').is_dir():
            config_dir = inferred

    if config_dir is not None:
        config_dir = Path(config_dir).expanduser().absolute()
        if config_dir.is_symlink() or not config_dir.is_dir():
            blockers.append({
                'code': 'invalid_config_dir',
                'path': ['gc', 'sources', 'config_dir'],
                'reason': f'配置目录无效或为符号链接（{config_dir}），已阻断 sources 与 releases 清理。',
            })
            config_dir = None

    has_any_sources_or_releases = (
        (sources_lexical.is_dir() and not sources_lexical.is_symlink() and any(sources_lexical.iterdir()))
        or ((state_root / 'releases').is_dir() and not (state_root / 'releases').is_symlink() and any((state_root / 'releases').iterdir()))
    )
    if config_dir is None and (has_any_sources_or_releases or require_config_dir):
        blockers.append({
            'code': 'missing_config_dir_for_reachability',
            'path': ['gc', 'sources'],
            'reason': '无法定位配置仓库根目录（config_dir），无法构建权威可达性图；请通过 --machine 或 --config-dir 指定，已 Fail-Closed 阻断 sources 与 releases 清理。',
        })

    # Root 1 & 2 & 3: config_dir roots (catalogs.yaml, machines/*.yaml, profiles/**/*.plugins.lock.yaml)
    if config_dir is not None:
        catalogs_path = config_dir / 'catalogs.yaml'
        if catalogs_path.is_symlink():
            blockers.append({
                'code': 'symlink_catalogs_file',
                'path': ['gc', 'sources', 'catalogs.yaml'],
                'reason': 'catalogs.yaml 是符号链接，已阻断 sources 与 releases 清理。',
            })
        elif catalogs_path.is_file():
            try:
                raw = catalogs_path.read_bytes()
                cat_doc = validate_catalogs(parse_yaml(raw))
                root_fingerprints['catalogs.yaml'] = hashlib.sha256(raw).hexdigest()
                _add_catalogs_doc(
                    cat_doc,
                    machine_roots=machine_roots,
                    catalog_entries=catalog_entries,
                    reachable=reachable,
                    requires_expansion=True,
                    alias_catalog_map=alias_catalog_map,
                )
            except (OSError, ValueError, SchemaError) as exc:
                blockers.append({
                    'code': 'corrupt_catalogs_file',
                    'path': ['gc', 'sources', 'catalogs.yaml'],
                    'reason': f'catalogs.yaml 无法解析（{exc}），已阻断 sources 与 releases 清理。',
                })

        # Root 2b: config_dir/machines/*.yaml
        machines_dir = config_dir / 'machines'
        if machines_dir.is_symlink():
            blockers.append({
                'code': 'symlink_machines_dir',
                'path': ['gc', 'sources', 'machines'],
                'reason': 'machines 目录是符号链接，已阻断 sources 与 releases 清理。',
            })
        elif machines_dir.is_dir():
            for mf in sorted(machines_dir.iterdir(), key=lambda p: p.name):
                if mf.is_symlink():
                    blockers.append({
                        'code': 'symlink_machine_profile',
                        'path': ['gc', 'sources', 'machines', mf.name],
                        'reason': f'machines/{mf.name} 是符号链接，已阻断 sources 与 releases 清理。',
                    })
                    continue
                if not mf.is_file() or mf.suffix != '.yaml':
                    continue
                try:
                    raw = mf.read_bytes()
                    mdoc = validate_machine_profiles(parse_yaml(raw), mf.stem)
                    root_fingerprints[f'machines/{mf.name}'] = hashlib.sha256(raw).hexdigest()
                    for alias, val in (mdoc.get('catalog_roots') or {}).items():
                        if isinstance(val, str) and val != 'auto':
                            pinned_paths.add(str(Path(val).expanduser().resolve()))
                except (OSError, ValueError, SchemaError, TypeError) as exc:
                    blockers.append({
                        'code': 'corrupt_machine_profile',
                        'path': ['gc', 'sources', 'machines', mf.name],
                        'reason': f'machines/{mf.name} 无法解析（{exc}），已阻断 sources 与 releases 清理。',
                    })

        # Root 3: profiles/agents/<agent>/*.plugins.lock.yaml (including unbound Profiles!)
        profiles_dir = config_dir / 'profiles'
        agents_profiles_dir = profiles_dir / 'agents'
        if profiles_dir.is_symlink() or agents_profiles_dir.is_symlink():
            blockers.append({
                'code': 'symlink_profiles_dir',
                'path': ['gc', 'sources', 'profiles'],
                'reason': 'profiles 目录是符号链接，已阻断 sources 与 releases 清理。',
            })
        else:
            for agent in AGENTS:
                agent_dir = agents_profiles_dir / agent
                if agent_dir.is_symlink():
                    blockers.append({
                        'code': 'symlink_profiles_dir',
                        'path': ['gc', 'sources', 'profiles', agent],
                        'reason': f'profiles/agents/{agent} 是符号链接，已阻断 sources 与 releases 清理。',
                    })
                    continue
                if not agent_dir.is_dir():
                    continue
                for entry in sorted(agent_dir.iterdir(), key=lambda p: p.name):
                    if not entry.name.endswith(PLUGIN_LOCK_SUFFIX):
                        continue
                    if entry.is_symlink() or not entry.is_file():
                        blockers.append({
                            'code': 'symlink_plugin_lock',
                            'path': ['gc', 'sources', entry.name],
                            'reason': f'插件锁 {entry.name} 是符号链接或非普通文件，已阻断 sources 与 releases 清理。',
                        })
                        continue
                    profile_rel = f"profiles/agents/{agent}/{entry.name[:-len(PLUGIN_LOCK_SUFFIX)]}.yaml"
                    try:
                        raw = entry.read_bytes()
                        lock_doc = validate_locks(parse_yaml(raw), agent, profile_rel)
                        root_fingerprints[f'locks/{agent}/{entry.name}'] = hashlib.sha256(raw).hexdigest()
                        _add_locks_doc(lock_doc, reachable=reachable, catalog_entries=catalog_entries)
                    except (OSError, ValueError, SchemaError, TypeError) as exc:
                        blockers.append({
                            'code': 'corrupt_plugin_lock',
                            'path': ['gc', 'sources', entry.name],
                            'reason': f'插件锁 {entry.name} 无法解析（{exc}），已阻断 sources 与 releases 清理。',
                        })

    # Root 4: state_root/local-pins.yaml
    local_pins_file = state_root / 'local-pins.yaml'
    if local_pins_file.is_symlink():
        blockers.append({
            'code': 'symlink_local_pins',
            'path': ['gc', 'sources', 'local-pins.yaml'],
            'reason': 'local-pins.yaml 是符号链接，已阻断 sources 与 releases 清理。',
        })
    elif local_pins_file.exists():
        try:
            raw = local_pins_file.read_bytes()
            lp_doc = validate_local_pins(parse_yaml(raw))
            root_fingerprints['local-pins.yaml'] = hashlib.sha256(raw).hexdigest()
            _add_local_pins_doc(lp_doc, reachable=reachable, catalog_entries=catalog_entries)
        except (OSError, ValueError, SchemaError) as exc:
            blockers.append({
                'code': 'corrupt_local_pins',
                'path': ['gc', 'sources', 'local-pins.yaml'],
                'reason': f'local-pins.yaml 无法解析（{exc}），已阻断 sources 与 releases 清理。',
            })

    # Root 5: state_root/managed/*.json and managed-apps/*.json
    for sub in ('managed', 'managed-apps'):
        mdir = state_root / sub
        if mdir.is_symlink():
            blockers.append({
                'code': f'symlink_{sub}_dir',
                'path': ['gc', sub],
                'reason': f'{sub} 目录是符号链接，已阻断 sources 与 releases 清理。',
            })
            continue
        if not mdir.is_dir():
            continue
        for entry in sorted(mdir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                blockers.append({
                    'code': f'symlink_{sub}_file',
                    'path': ['gc', sub, entry.name],
                    'reason': f'{sub}/{entry.name} 是符号链接，已阻断 sources 与 releases 清理。',
                })
                continue
            if not entry.is_file() or not entry.name.endswith('.json'):
                continue
            try:
                raw = entry.read_bytes()
                doc = parse_json(raw)
                root_fingerprints[f'{sub}/{entry.name}'] = hashlib.sha256(raw).hexdigest()
                _scan_strings_for_sources(doc, sources_lexical, sources_resolved, pinned_paths, reachable, reachable_slugs)
                _collect_managed_resource_refs(
                    doc,
                    source_label=f'{sub}/{entry.name}',
                    managed_resource_refs=managed_resource_refs,
                )
            except (OSError, ValueError, SchemaError) as exc:
                blockers.append({
                    'code': f'corrupt_{sub}_file',
                    'path': ['gc', sub, entry.name],
                    'reason': f'{sub}/{entry.name} 无法解析（{exc}），已阻断 sources 与 releases 清理。',
                })

    # Root 7: ALL Retained_Runs `.before` config backups & journal operation references
    retained_backup_fps = {}
    for run_info in sorted((retained_runs or []), key=lambda r: r['run_id']):
        rid = run_info['run_id']
        run_dir = Path(run_info['dir']).resolve()
        journal = run_info['journal']
        _scan_strings_for_sources(
            journal.get('operations', []),
            sources_lexical,
            sources_resolved,
            pinned_paths,
            reachable,
            reachable_slugs,
        )
        # Collect classified backup ops so we parse this run's `machine` backup BEFORE its `catalogs` backup
        # (preserving explicit historical `catalog_roots` hints for Root 9 expansion).
        classified_ops = []
        for op in journal.get('operations', []):
            if op.get('kind') == 'native-plugin' or op.get('action') in ('native_plugin', 'native_plugin_remove'):
                continue
            if op.get('status') in ('planned', 'unchanged'):
                continue
            op_path = op.get('path')
            if not isinstance(op_path, str):
                continue
            kind = _classify_config_backup_path(
                op_path, config_dir, machine_path, state_root, owner=op.get('owner'),
            )
            if kind is None:
                continue
            before = op.get('before') or {}
            if not before.get('exists'):
                continue
            classified_ops.append((0 if kind == 'machine' else 1, kind, op_path, op, before))
        classified_ops.sort(key=lambda item: item[0])

        run_machine_roots = {}
        for _, kind, op_path, op, before in classified_ops:
            backup_str = op.get('backup')
            if not isinstance(backup_str, str) or not backup_str:
                blockers.append({
                    'code': 'missing_retained_run_backup',
                    'path': ['gc', 'runs', rid],
                    'reason': f'保留运行 {rid} 缺少配置备份文件（{op_path}），无法证明历史可达性，已阻断 sources 与 releases 清理。',
                })
                continue
            backup_path = Path(backup_str)
            try:
                if backup_path.is_symlink() or not backup_path.is_file():
                    raise ValueError('backup file is missing or a symlink')
                if backup_path.parent.resolve() != run_dir:
                    raise ValueError('backup file escapes run directory')
                raw = backup_path.read_bytes()
                actual_sha = hashlib.sha256(raw).hexdigest()
                if actual_sha != before.get('sha256'):
                    raise ValueError('backup SHA-256 differs from journal before snapshot')
                retained_backup_fps[f'{rid}/{backup_path.name}'] = actual_sha
                if kind == 'catalogs':
                    doc = validate_catalogs(parse_yaml(raw))
                    _add_catalogs_doc(
                        doc,
                        machine_roots=run_machine_roots or machine_roots,
                        catalog_entries=catalog_entries,
                        reachable=reachable,
                        requires_expansion=True,
                        alias_catalog_map=alias_catalog_map,
                    )
                elif kind == 'machine':
                    doc = validate_machine(parse_yaml(raw))
                    for alias, val in (doc.get('catalog_roots') or {}).items():
                        run_machine_roots[alias] = val
                        if isinstance(val, str) and val != 'auto':
                            pinned_paths.add(str(Path(val).expanduser().resolve()))
                elif kind == 'machine_profile':
                    doc = validate_machine_profiles(parse_yaml(raw), Path(op_path).stem)
                    for val in (doc.get('catalog_roots') or {}).values():
                        if isinstance(val, str) and val != 'auto':
                            pinned_paths.add(str(Path(val).expanduser().resolve()))
                elif kind == 'plugin_lock':
                    doc = parse_yaml(raw)
                    validate_locks(doc, doc.get('agent_type'), doc.get('profile'))
                    _add_locks_doc(doc, reachable=reachable, catalog_entries=catalog_entries)
                elif kind == 'local_pins':
                    doc = validate_local_pins(parse_yaml(raw))
                    _add_local_pins_doc(doc, reachable=reachable, catalog_entries=catalog_entries)
                elif kind in ('managed', 'managed_apps'):
                    doc = parse_json(raw)
                    _scan_strings_for_sources(
                        doc, sources_lexical, sources_resolved, pinned_paths, reachable, reachable_slugs,
                    )
                    _collect_managed_resource_refs(
                        doc,
                        source_label=f'runs/{rid}/{backup_path.name}',
                        managed_resource_refs=managed_resource_refs,
                    )
            except (OSError, ValueError, SchemaError, TypeError) as exc:
                blockers.append({
                    'code': 'corrupt_retained_run_backup',
                    'path': ['gc', 'runs', rid, backup_path.name],
                    'reason': f'保留运行 {rid} 的历史配置备份 {backup_path.name} 校验失败（{exc}），已 Fail-Closed 阻断 sources 与 releases 清理。',
                })
    if retained_backup_fps:
        root_fingerprints['retained_run_backups'] = fingerprint(retained_backup_fps)

    # Root 8: Storage leases (active-operation + 24h staged-preview-pin)
    lease_info = inspect_leases(state_root, now=now_ts)
    blockers.extend(lease_info['blockers'])
    root_fingerprints['leases'] = fingerprint(lease_info['snapshots'])
    reachable.update(lease_info['protected_commits'])
    protected_staging_dirs = {str(Path(p).resolve()) for p in lease_info['protected_staging_dirs']}
    protected_release_records = {str(Path(p).resolve()) for p in lease_info['protected_release_records']}
    overview['active_leases'] = len(lease_info['active_leases'])
    overview['preview_leases'] = len(lease_info['preview_leases'])
    for p_lease in lease_info['preview_leases']:
        warnings.append({
            'code': 'source_protected_by_preview_lease',
            'path': ['gc', 'locks', 'leases', p_lease['lease_id']],
            'reason': f"操作 {p_lease['operation']} 签发的 24h 宽限租约正在保护近期预览/获取的源码（到期：{p_lease['expires_at']}）。",
        })

    # Root 6: state_root/releases/<slug>/baseline-<commit>/*.baseline.json
    releases_dir = state_root / 'releases'
    release_sha_index = {}  # (repo_lower, commit_lower, alias) -> catalog_sha256
    release_candidates = []
    if releases_dir.is_symlink():
        blockers.append({
            'code': 'symlink_releases_dir',
            'path': ['gc', 'releases'],
            'reason': 'releases 目录是符号链接，已阻断 sources 与 releases 清理。',
        })
    elif releases_dir.exists() and not releases_dir.is_dir():
        blockers.append({
            'code': 'corrupt_releases_dir',
            'path': ['gc', 'releases'],
            'reason': 'releases 路径不是目录，已阻断 sources 与 releases 清理。',
        })
    elif releases_dir.is_dir():
        releases_by_repo = {}
        for slug_dir in sorted(releases_dir.iterdir(), key=lambda p: p.name):
            if is_macos_finder_ds_store(slug_dir):
                continue
            if slug_dir.is_symlink() or not slug_dir.is_dir():
                blockers.append({
                    'code': 'corrupt_release_entry',
                    'path': ['gc', 'releases', slug_dir.name],
                    'reason': f'releases/{slug_dir.name} 是符号链接或非目录，已阻断 sources 与 releases 清理。',
                })
                continue
            for rel_dir in sorted(slug_dir.iterdir(), key=lambda p: p.name):
                if is_macos_finder_ds_store(rel_dir):
                    continue
                match = _RELEASE_DIR_RE.fullmatch(rel_dir.name)
                if rel_dir.is_symlink() or not rel_dir.is_dir() or match is None:
                    blockers.append({
                        'code': 'corrupt_release_entry',
                        'path': ['gc', 'releases', slug_dir.name, rel_dir.name],
                        'reason': f'releases/{slug_dir.name}/{rel_dir.name} 不是标准 baseline-<commit> 目录，已阻断 sources 与 releases 清理。',
                    })
                    continue
                commit = match.group(1)
                records = []
                record_paths = []
                try:
                    children = sorted(rel_dir.iterdir(), key=lambda p: p.name)
                    for rec_file in children:
                        if is_macos_finder_ds_store(rec_file):
                            continue
                        if rec_file.is_symlink() or not rec_file.is_file() or not rec_file.name.endswith('.baseline.json'):
                            raise ValueError(f'unexpected entry in release dir: {rec_file.name}')
                        alias = rec_file.name[:-len('.baseline.json')]
                        doc = parse_json(rec_file.read_bytes())
                        validate_record(doc, {
                            'repo': doc.get('repo', ''),
                            'commit': commit,
                            'path': doc.get('catalog_path', ''),
                        })
                        if doc['repo'].replace('/', '--').lower() != slug_dir.name.lower():
                            raise ValueError('release record repo disagrees with slug directory')
                        records.append((alias, doc))
                        record_paths.append(str(rec_file.resolve()))
                        alias_catalog_map.setdefault(alias, set()).add((doc['repo'], doc['catalog_path']))
                        release_sha_index[(doc['repo'].lower(), commit, alias)] = doc['catalog_sha256']
                    if not records:
                        raise ValueError('empty release directory')
                    mtime = max(Path(rp).lstat().st_mtime for rp in record_paths)
                except (OSError, ValueError, SchemaError) as exc:
                    blockers.append({
                        'code': 'corrupt_release_record',
                        'path': ['gc', 'releases', slug_dir.name, rel_dir.name],
                        'reason': f'发布记录 releases/{slug_dir.name}/{rel_dir.name} 校验失败（{exc}），已阻断 sources 与 releases 清理。',
                    })
                    continue
                repo_lower = records[0][1]['repo'].lower()
                releases_by_repo.setdefault(repo_lower, []).append({
                    'dir': rel_dir,
                    'slug': slug_dir.name,
                    'name': rel_dir.name,
                    'repo': records[0][1]['repo'],
                    'repo_lower': repo_lower,
                    'commit': commit,
                    'records': records,
                    'record_paths': record_paths,
                    'mtime': mtime,
                    'age_days': max(0.0, (now_ts - mtime) / 86400.0),
                })

        # Resolve historical (alias, catalog_commit) pins from live & `.before` managed states
        # BEFORE computing release retention so active/managed historical catalogs protect
        # both their checkouts, external dependencies, and release records.
        seen_managed_pins = set()
        for source_label, alias, cat_commit in managed_resource_refs:
            pin_key = (alias, cat_commit)
            if pin_key in seen_managed_pins:
                continue
            seen_managed_pins.add(pin_key)
            candidates = sorted(alias_catalog_map.get(alias, ()))
            # Prefer known (repo, path) candidates whose checkout exists on disk
            existing_candidates = [
                (repo, path)
                for repo, path in candidates
                if (state_root / 'sources' / repo.replace('/', '--') / cat_commit).is_dir()
            ]
            chosen = existing_candidates or candidates
            if chosen:
                for repo, path in chosen:
                    reachable.add((repo.lower(), cat_commit))
                    catalog_entries.append({
                        'alias': alias,
                        'repo': repo,
                        'commit': cat_commit,
                        'path': path,
                        'checkout_hint': None,
                        'requires_expansion': True,
                    })
            else:
                # Alias cannot be mapped to a known (repo, path) -> conservatively pin any
                # checkout on disk at cat_commit and Fail-Closed block sources/releases GC!
                if sources_lexical.is_dir() and not sources_lexical.is_symlink():
                    for sd in sorted(sources_lexical.iterdir(), key=lambda p: p.name):
                        if sd.is_symlink() or not sd.is_dir():
                            continue
                        co = sd / cat_commit
                        if co.is_dir() and not co.is_symlink():
                            pinned_paths.add(str(co.resolve()))
                            reachable_slugs.add((sd.name.lower(), cat_commit))
                blockers.append({
                    'code': 'unresolved_managed_catalog_commit',
                    'path': ['gc', 'sources', alias, cat_commit],
                    'reason': (
                        f'受管状态 {source_label} 引用了历史 catalog {alias}@{cat_commit[:8]}，'
                        '但无法确定其仓库归属并展开外部依赖，已保守阻断 sources 与 releases 清理。'
                    ),
                })

        for repo_lower, items in sorted(releases_by_repo.items()):
            items.sort(key=lambda r: (r['mtime'], r['commit']), reverse=True)
            for idx, item in enumerate(items):
                in_recovery_or_lease = (
                    (repo_lower, item['commit']) in reachable
                    or (item['slug'].lower(), item['commit']) in reachable_slugs
                    or any(rp in protected_release_records for rp in item['record_paths'])
                )
                in_window = idx < keep_releases or item['age_days'] <= release_grace_days
                if in_recovery_or_lease or in_window:
                    reachable.add((repo_lower, item['commit']))
                    for alias, doc in item['records']:
                        catalog_entries.append({
                            'alias': alias,
                            'repo': doc['repo'],
                            'commit': item['commit'],
                            'path': doc['catalog_path'],
                            'checkout_hint': None,
                            'requires_expansion': True,
                        })
                else:
                    release_candidates.append(item)

    # Also resolve managed_resource_refs when releases_dir does not exist at all!
    if not releases_dir.is_dir() and managed_resource_refs:
        seen_managed_pins = set()
        for source_label, alias, cat_commit in managed_resource_refs:
            pin_key = (alias, cat_commit)
            if pin_key in seen_managed_pins:
                continue
            seen_managed_pins.add(pin_key)
            candidates = sorted(alias_catalog_map.get(alias, ()))
            existing_candidates = [
                (repo, path)
                for repo, path in candidates
                if (state_root / 'sources' / repo.replace('/', '--') / cat_commit).is_dir()
            ]
            chosen = existing_candidates or candidates
            if chosen:
                for repo, path in chosen:
                    reachable.add((repo.lower(), cat_commit))
                    catalog_entries.append({
                        'alias': alias,
                        'repo': repo,
                        'commit': cat_commit,
                        'path': path,
                        'checkout_hint': None,
                        'requires_expansion': True,
                    })
            else:
                if sources_lexical.is_dir() and not sources_lexical.is_symlink():
                    for sd in sorted(sources_lexical.iterdir(), key=lambda p: p.name):
                        if sd.is_symlink() or not sd.is_dir():
                            continue
                        co = sd / cat_commit
                        if co.is_dir() and not co.is_symlink():
                            pinned_paths.add(str(co.resolve()))
                            reachable_slugs.add((sd.name.lower(), cat_commit))
                blockers.append({
                    'code': 'unresolved_managed_catalog_commit',
                    'path': ['gc', 'sources', alias, cat_commit],
                    'reason': (
                        f'受管状态 {source_label} 引用了历史 catalog {alias}@{cat_commit[:8]}，'
                        '但无法确定其仓库归属并展开外部依赖，已保守阻断 sources 与 releases 清理。'
                    ),
                })

    # Root 9: Git-object-verified two-level indirect expansion for ALL collected catalog entries
    expanded_cache = set()
    for entry in catalog_entries:
        _verify_and_expand_catalog(
            entry,
            state_root=state_root,
            release_sha_index=release_sha_index,
            reachable=reachable,
            blockers=blockers,
            expanded_cache=expanded_cache,
        )

    reachable_by_slug = set(reachable_slugs) | {(r.replace('/', '--').lower(), c) for r, c in reachable}
    overview['reachable_commits'] = len(reachable)
    root_fingerprints['reachable_commits'] = fingerprint(sorted(reachable))
    root_fingerprints['reachable_slugs'] = fingerprint(sorted(reachable_by_slug))
    root_fingerprints['pinned_paths'] = fingerprint(sorted(pinned_paths))

    # Deduplicate blockers
    seen_blk = set()
    unique_blockers = []
    for blk in blockers:
        key = (blk['code'], tuple(blk.get('path', [])), blk['reason'])
        if key not in seen_blk:
            seen_blk.add(key)
            unique_blockers.append(blk)

    # Inspect .state/sources/
    if sources_lexical.is_symlink():
        unique_blockers.append({
            'code': 'symlink_sources_dir',
            'path': ['gc', 'sources'],
            'reason': 'sources 目录是符号链接，已阻断 sources 清理。',
        })
    elif sources_lexical.exists() and not sources_lexical.is_dir():
        unique_blockers.append({
            'code': 'corrupt_sources_dir',
            'path': ['gc', 'sources'],
            'reason': 'sources 路径不是目录，已阻断 sources 清理。',
        })
    elif sources_lexical.is_dir():
        for slug_dir in sorted(sources_lexical.iterdir(), key=lambda p: p.name):
            if is_macos_finder_ds_store(slug_dir):
                continue
            if slug_dir.is_symlink() or not slug_dir.is_dir():
                warnings.append({
                    'code': 'unknown_sources_entry',
                    'path': ['gc', 'sources', slug_dir.name],
                    'reason': f'sources 中存在非标准条目或符号链接 {slug_dir.name}，永久保护，请人工核查。',
                })
                continue
            for entry in sorted(slug_dir.iterdir(), key=lambda p: p.name):
                if is_macos_finder_ds_store(entry):
                    continue
                if entry.name.startswith('.fetch-'):
                    if entry.is_symlink() or not entry.is_dir():
                        warnings.append({
                            'code': 'unknown_sources_entry',
                            'path': ['gc', 'sources', slug_dir.name, entry.name],
                            'reason': f'临时目录 sources/{slug_dir.name}/{entry.name} 是符号链接或非目录，跳过清理。',
                        })
                        continue
                    entry_resolved = str(entry.resolve())
                    if lease_info['active_leases'] or entry_resolved in protected_staging_dirs:
                        continue
                    # Strictly require tool staging provenance marker + matching slug + confirmed exited owner!
                    try:
                        staging_marker = read_staging_marker(entry)
                    except (OSError, ValueError, TypeError) as exc:
                        warnings.append({
                            'code': 'unknown_staging_directory',
                            'path': ['gc', 'sources', slug_dir.name, entry.name],
                            'reason': f'目录 sources/{slug_dir.name}/{entry.name} 来源标记无效（{exc}），保守保留不删，请人工核查。',
                        })
                        continue
                    if staging_marker is None:
                        warnings.append({
                            'code': 'unknown_staging_directory',
                            'path': ['gc', 'sources', slug_dir.name, entry.name],
                            'reason': f'目录 sources/{slug_dir.name}/{entry.name} 缺少工具暂存来源标记，无法证明由 claude-config 创建，已保留不删。',
                        })
                        continue
                    if staging_marker['repo'].replace('/', '--').lower() != slug_dir.name.lower():
                        warnings.append({
                            'code': 'unknown_staging_directory',
                            'path': ['gc', 'sources', slug_dir.name, entry.name],
                            'reason': f'暂存目录 sources/{slug_dir.name}/{entry.name} 的来源仓库与目录名不匹配，已保留不删。',
                        })
                        continue
                    marker_proc = owner_status(staging_marker['owner'])
                    if marker_proc != 'exited':
                        warnings.append({
                            'code': 'active_staging_directory',
                            'path': ['gc', 'sources', slug_dir.name, entry.name],
                            'reason': f'暂存目录 sources/{slug_dir.name}/{entry.name} 所属进程状态为 {marker_proc}，未确认退出前保留不删。',
                        })
                        continue
                    if selected and not unique_blockers:
                        try:
                            fp, fcount, total_b = directory_content_sha256(entry)
                        except (OSError, ValueError) as exc:
                            warnings.append({
                                'code': 'unsafe_staging_dir',
                                'path': ['gc', 'sources', slug_dir.name, entry.name],
                                'reason': f'残留暂存目录 sources/{slug_dir.name}/{entry.name} 含符号链接或不可读（{exc}），已跳过。',
                            })
                            continue
                        actions.append({
                            'category': 'sources',
                            'action': 'delete',
                            'relative_path': f'sources/{slug_dir.name}/{entry.name}',
                            'path': entry_resolved,
                            'staging_dir': True,
                            'logical_bytes': total_b,
                            'files': fcount,
                            'fingerprint': fp,
                        })
                        overview['disposable_staging_dirs'] += 1
                    continue

                if entry.is_symlink() or not entry.is_dir() or not _COMMIT_RE.fullmatch(entry.name):
                    warnings.append({
                        'code': 'unknown_sources_entry',
                        'path': ['gc', 'sources', slug_dir.name, entry.name],
                        'reason': f'sources/{slug_dir.name}/{entry.name} 不是标准 40 位 commit 目录或为符号链接，永久保护。',
                    })
                    continue

                overview['checkouts'] += 1
                commit = entry.name.lower()
                resolved_entry = str(entry.resolve())
                if (slug_dir.name.lower(), commit) in reachable_by_slug or resolved_entry in pinned_paths:
                    continue

                # Unreachable checkout -> run strict 6-gate positive allowlist
                try:
                    verified = verify_disposable_checkout(entry, slug_dir.name, commit)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    overview['dirty_or_invalid'] += 1
                    detail = {
                        'relative_path': f'sources/{slug_dir.name}/{entry.name}',
                        'reason': str(exc),
                    }
                    protected_dirty_or_invalid.append(detail)
                    warnings.append({
                        'code': 'dirty_or_invalid_source_checkout',
                        'path': ['gc', 'sources', slug_dir.name, entry.name],
                        'reason': f'不可达源码目录 sources/{slug_dir.name}/{entry.name} 未通过白名单门禁（{exc}），已保护不删，请人工核查。',
                    })
                    continue

                if selected and not unique_blockers:
                    actions.append({
                        'category': 'sources',
                        'action': 'delete',
                        'relative_path': f'sources/{slug_dir.name}/{entry.name}',
                        'path': resolved_entry,
                        'repo': verified['repo'],
                        'commit': commit,
                        'slug': slug_dir.name,
                        'provenance': verified['provenance'],
                        'logical_bytes': verified['logical_bytes'],
                        'files': verified['files'],
                        'fingerprint': verified['fingerprint'],
                    })
                    overview['disposable_checkouts'] += 1

    # Add disposable releases candidates ONLY when selected and unblocked
    if selected and not unique_blockers:
        for item in release_candidates:
            # Double check expansion did not pull this release's commit into reachable!
            if (
                (item['repo_lower'], item['commit']) in reachable
                or (item['slug'].lower(), item['commit']) in reachable_by_slug
            ):
                continue
            try:
                fp, fcount, total_b = directory_content_sha256(item['dir'])
            except (OSError, ValueError) as exc:
                warnings.append({
                    'code': 'unsafe_release_dir',
                    'path': ['gc', 'releases', item['slug'], item['name']],
                    'reason': f'过期发布目录 releases/{item["slug"]}/{item["name"]} 含符号链接或不可读（{exc}），已跳过。',
                })
                continue
            actions.append({
                'category': 'releases',
                'action': 'delete',
                'relative_path': f"releases/{item['slug']}/{item['name']}",
                'path': str(item['dir'].resolve()),
                'repo': item['repo'],
                'commit': item['commit'],
                'logical_bytes': total_b,
                'files': fcount,
                'fingerprint': fp,
            })
            overview['disposable_releases'] += 1

    final_blockers = unique_blockers if selected else []
    if not selected:
        for blk in unique_blockers:
            warnings.append({'code': blk['code'], 'path': blk.get('path', []), 'reason': blk['reason']})

    return {
        'actions': actions,
        'overview': overview,
        'root_fingerprints': root_fingerprints,
        'warnings': warnings,
        'blockers': final_blockers,
        'raw_blockers': unique_blockers,
        'reachable': reachable,
        'reachable_slugs': reachable_by_slug,
        'pinned_paths': pinned_paths,
        'protected_staging_dirs': protected_staging_dirs,
        'protected_release_records': protected_release_records,
        'active_leases': lease_info['active_leases'],
    }
