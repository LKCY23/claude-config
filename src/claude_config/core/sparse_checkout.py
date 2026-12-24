"""Deterministic --no-cone sparse-checkout path normalization, rules, and offline verification."""
import os
from pathlib import Path, PurePosixPath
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
        text = raw.strip().replace('\\', '/')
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
    directory and is added to the required sparse paths.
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
        if is_file and not is_dir and isinstance(raw_ev, str) and raw_ev.strip():
            parent = PurePosixPath(src_rel).parent
            combined = (parent / raw_ev.strip()).as_posix()
            if not combined.startswith('..') and not combined.startswith('/'):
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


def verify_offline_materialization(root):
    """Prove 100% of checked-out (non-S) files have their Git blobs stored locally (zero network).

    Uses a single `cat-file --batch-all-objects` call so Git NEVER contacts a promisor remote.
    """
    root = Path(root).resolve()
    all_objs = _git_readonly_bytes(root, 'cat-file', '--batch-all-objects', '--batch-check=%(objectname) %(objecttype)')
    local_blobs = set()
    for line in all_objs.decode('ascii', errors='replace').splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == 'blob':
            local_blobs.add(parts[0])

    ls_v = _git_readonly_bytes(root, 'ls-files', '-v', '-z')
    checked_out = set()
    for entry in ls_v.split(b'\0'):
        if not entry:
            continue
        require(len(entry) >= 3 and entry[1:2] == b' ', 'Malformed git ls-files -v entry')
        flag = entry[:1].decode('ascii', errors='replace')
        require(flag in ('H', 'S'), f'Unexpected git index flag in prepared checkout: {flag!r}')
        rel = entry[2:].decode('utf-8')
        if flag == 'H':
            checked_out.add(rel)

    ls_stage = _git_readonly_bytes(root, 'ls-files', '--stage', '-z')
    for entry in ls_stage.split(b'\0'):
        if not entry:
            continue
        meta_bytes, path_bytes = entry.split(b'\t', 1)
        mode, oid, stage_num = meta_bytes.decode('ascii').split()
        require(stage_num == '0', 'Prepared checkout has unmerged index stage')
        rel = path_bytes.decode('utf-8')
        if rel in checked_out and mode in ('100644', '100755', '120000'):
            require(oid in local_blobs, f'Checked-out file blob is not locally materialized: {rel}')
    return len(checked_out)
