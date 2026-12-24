"""Deterministic --no-cone sparse-checkout path normalization, rules, and offline verification."""
import hashlib
import os
from pathlib import Path, PurePosixPath
import posixpath
import stat
import subprocess

from .schema import SchemaError, require

_GITIGNORE_SPECIAL = frozenset(('\\', '*', '?', '[', ']', '#', '!'))


def normalize_sparse_paths(paths):
    """Normalize a collection of repo-relative paths for --no-cone sparse checkout.

    Returns:
      - None if full checkout is requested (paths is None, empty, or contains '.').
      - Sorted tuple of collapsed, normalized Posix relative paths otherwise.
    Raises SchemaError on invalid paths (absolute, '..', control chars, etc.).
    """
    if paths is None:
        return None
    normalized = set()
    for raw in paths:
        require(isinstance(raw, str) and '\x00' not in raw and '\r' not in raw and '\n' not in raw,
                f'Invalid sparse checkout path: {raw!r}')
        text = raw.replace('\\', '/')
        if not text:
            return None
        require(not text.startswith('/'), f'Sparse checkout path must be relative: {raw!r}')
        parts = PurePosixPath(text).parts
        require('..' not in parts, f'Sparse checkout path cannot traverse parent directories: {raw!r}')
        cleaned = [part for part in parts if part not in ('', '.')]
        if not cleaned:
            return None
        normalized.add('/'.join(cleaned))
    if not normalized:
        return None
    # Collapse redundant descendants when an ancestor directory is already requested.
    ordered = sorted(normalized, key=lambda item: (item.count('/'), item))
    collapsed = []
    for item in ordered:
        if any(item.startswith(parent + '/') for parent in collapsed):
            continue
        collapsed.append(item)
    return tuple(sorted(collapsed))


def sparse_paths_covered(existing_paths, requested_paths):
    """Return True iff every path in requested_paths is covered by existing_paths."""
    if requested_paths is None:
        return False
    existing = normalize_sparse_paths(existing_paths)
    requested = normalize_sparse_paths(requested_paths)
    if requested is None:
        return False
    if existing is None:
        return True
    existing_set = set(existing)
    for req in requested:
        if req in existing_set:
            continue
        if any(req.startswith(anc + '/') for anc in existing_set):
            continue
        return False
    return True


def escape_no_cone_pattern(rel_posix):
    """Escape gitignore wildcards/special characters for literal --no-cone matching."""
    out = []
    for ch in rel_posix:
        if ch in _GITIGNORE_SPECIAL:
            out.append('\\' + ch)
        else:
            out.append(ch)
    result = ''.join(out)
    if result.endswith(' '):
        result = result[:-1] + '\\ '
    return result


def expand_file_evidence_paths(sparse_paths, tracked_paths, evidence_pairs=()):
    """Resolve optional `(source_path, evidence_rel)` pairs against the actual commit tree.

    When `source_path` is a tracked directory, `evidence_rel` already resides inside `source_path/`.
    When `source_path` is a tracked single file, `evidence_rel` is relative to `source_path`'s parent
    directory and is added to the required sparse paths (normalized via `posixpath.normpath`).
    """
    normalized = normalize_sparse_paths(sparse_paths)
    if normalized is None or not evidence_pairs:
        return normalized
    tracked_set = set(tracked_paths)
    expanded = list(normalized)
    for raw_src, raw_ev in evidence_pairs:
        src_norm = normalize_sparse_paths([raw_src])
        if not src_norm:
            return None
        src_rel = src_norm[0]
        is_dir = any(tp.startswith(src_rel + '/') for tp in tracked_set)
        is_file = src_rel in tracked_set
        if is_file and not is_dir and isinstance(raw_ev, str) and raw_ev:
            ev_text = raw_ev.replace('\\', '/')
            if ev_text.startswith('/'):
                continue
            parent = PurePosixPath(src_rel).parent.as_posix()
            raw_combined = ev_text if parent in ('', '.') else f'{parent}/{ev_text}'
            combined = posixpath.normpath(raw_combined)
            if combined in ('', '.', '..') or combined.startswith('../') or combined.startswith('/'):
                continue
            expanded.append(combined)
    return normalize_sparse_paths(expanded)


def build_no_cone_rules(sparse_paths, tracked_paths):
    """Build deterministic --no-cone `.git/info/sparse-checkout` bytes from tracked tree paths.

    For each normalized path `p`:
      - If `p` is a directory in `tracked_paths` (any `tp.startswith(p + '/')`):
        writes `/<escaped>/` and `/<escaped>/**`
      - Else if `p` is a tracked file (`p in tracked_paths`):
        writes `/<escaped>`
      - Else raises SchemaError (Fail-Closed: never silently omit a missing path).
    """
    normalized = normalize_sparse_paths(sparse_paths)
    require(normalized is not None and len(normalized) > 0, 'Sparse checkout rules require at least one relative path')
    tracked_set = set(tracked_paths)
    lines = []
    for rel in normalized:
        is_dir = any(tp.startswith(rel + '/') for tp in tracked_set)
        is_file = rel in tracked_set
        require(is_dir or is_file, f'Requested sparse path does not exist in commit tree: {rel}')
        escaped = escape_no_cone_pattern(rel)
        if is_dir:
            lines.append(f'/{escaped}/\n')
            lines.append(f'/{escaped}/**\n')
        else:
            lines.append(f'/{escaped}\n')
    return ''.join(lines).encode('utf-8')


def _git_readonly_bytes(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_NO_LAZY_FETCH'] = '1'
    result = subprocess.run(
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
        timeout=30,
    )
    if result.returncode != 0:
        raise SchemaError(f'Git inspection failed ({args[0] if args else "git"})')
    return result.stdout


def list_tree_paths(root, ref='FETCH_HEAD'):
    """Return sorted list of all tracked Posix paths in commit `ref` (zero network)."""
    raw = _git_readonly_bytes(root, 'ls-tree', '-r', '--name-only', '-z', ref)
    return [entry.decode('utf-8') for entry in raw.split(b'\0') if entry]


def _local_blob_oids(root):
    all_objs = _git_readonly_bytes(root, 'cat-file', '--batch-all-objects', '--batch-check=%(objectname) %(objecttype)')
    local_blobs = set()
    for line in all_objs.decode('ascii', errors='replace').splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == 'blob':
            local_blobs.add(parts[0])
    return local_blobs


def _index_stage_and_flags(root):
    """Return list of `(flag, mode, oid, stage_num, rel_posix)` via one zero-network `ls-files --stage -v -z`."""
    raw = _git_readonly_bytes(root, 'ls-files', '--stage', '-v', '-z')
    rows = []
    for entry in raw.split(b'\0'):
        if not entry:
            continue
        meta_bytes, path_bytes = entry.split(b'\t', 1)
        parts = meta_bytes.decode('ascii').split()
        require(len(parts) == 4, 'Malformed git ls-files --stage -v entry')
        flag, mode, oid, stage_num = parts
        rows.append((flag, mode, oid, stage_num, path_bytes.decode('utf-8')))
    return rows


def _required_auxiliary_blob_map(rows):
    """Return `{rel_posix: oid}` for ancestor `.gitignore` and `.gitmodules` blobs read by offline `git status`."""
    ancestor_dirs = {''}
    for flag, _mode, _oid, _stage, rel in rows:
        if flag == 'H':
            parts = rel.split('/')
            for idx in range(1, len(parts)):
                ancestor_dirs.add('/'.join(parts[:idx]))
    wanted_names = {'.gitmodules'}
    for anc in ancestor_dirs:
        wanted_names.add('.gitignore' if anc == '' else f'{anc}/.gitignore')
    aux = {}
    for _flag, mode, oid, stage_num, rel in rows:
        if stage_num == '0' and rel in wanted_names and mode in ('100644', '100755'):
            aux[rel] = oid
    return aux


def missing_auxiliary_blob_oids(root):
    """Return sorted list of ancestor `.gitignore` / `.gitmodules` blob OIDs missing from the local object store."""
    root = Path(root).resolve()
    rows = _index_stage_and_flags(root)
    aux = _required_auxiliary_blob_map(rows)
    if not aux:
        return []
    local_blobs = _local_blob_oids(root)
    return sorted({oid for oid in aux.values() if oid not in local_blobs})


def verify_offline_materialization(root):
    """Prove 100% of checked-out (`H`) files AND ancestor `.gitignore`/`.gitmodules` blobs exist locally (zero network).

    Uses `GIT_NO_LAZY_FETCH=1` + `cat-file --batch-all-objects` so Git NEVER contacts a promisor remote.
    """
    root = Path(root).resolve()
    local_blobs = _local_blob_oids(root)
    rows = _index_stage_and_flags(root)
    checked_out_count = 0
    for flag, mode, oid, stage_num, rel in rows:
        require(flag in ('H', 'S'), f'Unexpected git index flag in prepared checkout: {flag!r}')
        require(stage_num == '0', 'Prepared checkout has unmerged index stage')
        if flag == 'H':
            checked_out_count += 1
            if mode in ('100644', '100755', '120000'):
                require(oid in local_blobs, f'Checked-out file blob is not locally materialized: {rel}')
    for rel, oid in _required_auxiliary_blob_map(rows).items():
        require(oid in local_blobs, f'Required auxiliary Git metadata blob is not locally materialized: {rel}')
    return checked_out_count


def working_tree_has_user_edits_against_head(root):
    """Check working tree directly against `ls-tree -r HEAD` WITHOUT reading `.git/index` (safe under `index.lock`).

    Returns True if ANY non-`.git` working-tree file is untracked, modified relative to HEAD,
    or a symlink whose target differs from HEAD.
    """
    root = Path(root).resolve()
    raw = _git_readonly_bytes(root, 'ls-tree', '-r', '-z', 'HEAD')
    head_regular = {}
    head_symlinks = {}
    head_submodules = set()
    for entry in raw.split(b'\0'):
        if not entry:
            continue
        meta_bytes, path_bytes = entry.split(b'\t', 1)
        mode, _obj_type, oid = meta_bytes.decode('ascii').split()
        rel = path_bytes.decode('utf-8')
        if mode == '120000':
            head_symlinks[rel] = oid
        elif mode == '160000':
            head_submodules.add(rel)
        else:
            head_regular[rel] = oid

    for parent, dirs, files in os.walk(root, followlinks=False):
        parent_path = Path(parent)
        if parent_path == root and '.git' in dirs:
            dirs.remove('.git')
        kept_dirs = []
        for d in dirs:
            child = parent_path / d
            rel = child.relative_to(root).as_posix()
            if child.is_symlink():
                if rel not in head_symlinks:
                    return True
                target_bytes = os.readlink(child).encode('utf-8')
                oid = hashlib.sha1(f'blob {len(target_bytes)}\0'.encode('ascii') + target_bytes).hexdigest()
                if oid != head_symlinks[rel]:
                    return True
                continue
            if rel in head_submodules:
                if any(child.iterdir()):
                    return True
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for name in files:
            item = parent_path / name
            rel = item.relative_to(root).as_posix()
            st = item.lstat()
            if stat.S_ISLNK(st.st_mode):
                if rel not in head_symlinks:
                    return True
                target_bytes = os.readlink(item).encode('utf-8')
                oid = hashlib.sha1(f'blob {len(target_bytes)}\0'.encode('ascii') + target_bytes).hexdigest()
                if oid != head_symlinks[rel]:
                    return True
            elif stat.S_ISREG(st.st_mode):
                if rel not in head_regular:
                    return True
                h = hashlib.sha1(f'blob {st.st_size}\0'.encode('ascii'))
                with item.open('rb') as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                        h.update(chunk)
                if h.hexdigest() != head_regular[rel]:
                    return True
            else:
                return True
    return False
