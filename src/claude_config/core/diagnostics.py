"""Bounded, read-only operational evidence; never collect credentials or sessions."""
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
import json
import os
import plistlib
import re
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit


STORAGE_NOTICE_THRESHOLD_BYTES = 1024 * 1024 * 1024  # 1 GiB
STALE_OTHER_DIR_DAYS = 30

STORAGE_POLICIES = {
    'managed': 'current-management-state',
    'managed-apps': 'current-management-state',
    'resource-baselines': 'required-for-current-drift-review-and-recovery',
    'locks': 'runtime-execution-locks',
    'run-reconciliations': 'historical-failure-reconciliation-proofs',
    'releases': 'baseline-release-records-check-references-before-removal',
    'runs': 'review-run-status-before-retiring-recovery-evidence',
    'reports': 'completed-reports-eligible-for-explicit-retention-policy',
    'resource-reviews': 'conflict-review-artifacts-eligible-for-explicit-retention-policy',
    'sources': 'pinned-sources-check-current-references-before-removal',
}

_INTERNAL_STATE_DIRS = frozenset(('.gc-trash',))


def format_bytes(num_bytes):
    value = float(max(0, int(num_bytes)))
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if value < 1024.0 or unit == 'TiB':
            return f'{int(value)} B' if unit == 'B' else f'{value:.2f} {unit}'
        value /= 1024.0
    return f'{int(num_bytes)} B'


def _walk_dir_stats(path, *, deadline=None):
    """Recursively measure non-symlink files, logical bytes, and max mtime with optional cooperative deadline."""
    path = Path(path)
    if not path.is_dir() or path.is_symlink():
        return 0, 0, None, False
    count = 0
    size = 0
    ticks = 0
    try:
        max_mtime = path.lstat().st_mtime
    except OSError:
        return 0, 0, None, False
    for parent, directories, files in os.walk(path, followlinks=False):
        parent_path = Path(parent)
        kept_dirs = []
        for d in directories:
            ticks += 1
            if deadline is not None and (ticks & 0xFF) == 0 and time.monotonic() >= deadline:
                return count, size, max_mtime, True
            child = parent_path / d
            if child.is_symlink():
                continue
            try:
                st = child.lstat()
                if st.st_mtime > max_mtime:
                    max_mtime = st.st_mtime
            except OSError:
                continue
            kept_dirs.append(d)
        directories[:] = kept_dirs
        for filename in files:
            ticks += 1
            if deadline is not None and (ticks & 0xFF) == 0 and time.monotonic() >= deadline:
                return count, size, max_mtime, True
            item = parent_path / filename
            if item.is_symlink():
                continue
            try:
                st = item.lstat()
            except OSError:
                continue
            if not item.is_file():
                continue
            count += 1
            size += st.st_size
            if st.st_mtime > max_mtime:
                max_mtime = st.st_mtime
    return count, size, max_mtime, False


def tool_identity():
    from .. import __version__, __file__ as module_file
    result = {'version': __version__, 'module_file': module_file, 'python': sys.executable}
    try:
        distribution = metadata.distribution('claude-config')
        result['distribution_version'] = distribution.version
        direct = json.loads(distribution.read_text('direct_url.json') or '{}')
        url = urlsplit(direct.get('url', ''))
        result['installation'] = {'kind': 'local-artifact' if url.scheme == 'file' else 'distribution'}
        if url.scheme == 'file':
            result['installation']['path'] = unquote(url.path)
        if direct.get('vcs_info', {}).get('commit_id'):
            result['installation']['commit'] = direct['vcs_info']['commit_id']
    except (metadata.PackageNotFoundError, ValueError):
        result['installation'] = {'kind': 'source-or-unknown'}
    return result


def storage_summary(root, *, now=None, stale_days=STALE_OTHER_DIR_DAYS):
    now_ts = time.time() if now is None else (now.timestamp() if isinstance(now, datetime) else float(now))
    rows = []
    root = Path(root)
    total_files = 0
    total_bytes = 0
    for name, policy in STORAGE_POLICIES.items():
        path = root / name
        count, size, _, _ = _walk_dir_stats(path)
        total_files += count
        total_bytes += size
        rows.append({'category': name, 'files': count, 'logical_bytes': size, 'retention': policy})

    other_names = []
    other_details = []
    top_level_files = []
    pending_gc_trash = []

    if root.is_dir() and not root.is_symlink():
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name in STORAGE_POLICIES:
                    continue
                if entry.name in _INTERNAL_STATE_DIRS:
                    for tx in sorted(entry.iterdir(), key=lambda p: p.name):
                        if tx.is_symlink():
                            continue
                        if tx.is_dir():
                            c, s, mtime, _ = _walk_dir_stats(tx)
                            total_files += c
                            total_bytes += s
                            pending_gc_trash.append({
                                'name': tx.name,
                                'path': str(tx),
                                'files': c,
                                'logical_bytes': s,
                                'mtime': datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat() if mtime is not None else None,
                            })
                    continue
                count, size, max_mtime, _ = _walk_dir_stats(entry)
                total_files += count
                total_bytes += size
                other_names.append(entry.name)
                age_days = max(0, int((now_ts - max_mtime) // 86400)) if max_mtime is not None else 0
                other_details.append({
                    'name': entry.name,
                    'path': str(entry),
                    'files': count,
                    'logical_bytes': size,
                    'mtime': datetime.fromtimestamp(max_mtime, tz=timezone.utc).isoformat() if max_mtime is not None else None,
                    'age_days': age_days,
                    'stale': age_days >= stale_days,
                })
            elif entry.is_file():
                try:
                    size = entry.lstat().st_size
                except OSError:
                    continue
                total_files += 1
                total_bytes += size
                top_level_files.append({'name': entry.name, 'logical_bytes': size})

    return {
        'root': str(root),
        'categories': rows,
        'automatic_deletion': False,
        'total_files': total_files,
        'total_logical_bytes': total_bytes,
        'other_directories': other_names,
        'other_directory_details': other_details,
        'top_level_files': top_level_files,
        'pending_gc_trash': pending_gc_trash,
    }


def bounded_storage_probe(root, *, threshold_bytes=STORAGE_NOTICE_THRESHOLD_BYTES, deadline_seconds=1.5):
    """Lightweight cooperative-deadline walk of state_root for gentle status reminders."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        return {
            'status': 'missing',
            'root': str(root),
            'total_files': 0,
            'total_logical_bytes': 0,
            'threshold_bytes': threshold_bytes,
            'exceeds_threshold': False,
            'top_categories': [],
        }
    deadline = time.monotonic() + max(0.0, float(deadline_seconds))
    total_files = 0
    total_bytes = 0
    by_category = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return {
            'status': 'not_checked',
            'reason': 'unreadable_state_root',
            'root': str(root),
            'threshold_bytes': threshold_bytes,
            'exceeds_threshold': False,
            'top_categories': [],
        }
    for entry in entries:
        if time.monotonic() >= deadline:
            return {
                'status': 'not_checked',
                'reason': 'deadline_exceeded',
                'root': str(root),
                'threshold_bytes': threshold_bytes,
                'exceeds_threshold': False,
                'top_categories': [],
            }
        if entry.is_symlink():
            continue
        if entry.is_dir():
            count, size, _, timed_out = _walk_dir_stats(entry, deadline=deadline)
            if timed_out:
                return {
                    'status': 'not_checked',
                    'reason': 'deadline_exceeded',
                    'root': str(root),
                    'threshold_bytes': threshold_bytes,
                    'exceeds_threshold': False,
                    'top_categories': [],
                }
            total_files += count
            total_bytes += size
            if size > 0:
                by_category.append({'category': entry.name, 'logical_bytes': size, 'files': count})
        elif entry.is_file():
            try:
                size = entry.lstat().st_size
            except OSError:
                continue
            total_files += 1
            total_bytes += size
    by_category.sort(key=lambda item: (-item['logical_bytes'], item['category']))
    return {
        'status': 'checked',
        'root': str(root),
        'total_files': total_files,
        'total_logical_bytes': total_bytes,
        'threshold_bytes': threshold_bytes,
        'exceeds_threshold': total_bytes >= threshold_bytes,
        'top_categories': by_category[:3],
    }


def app_instances(machine, runner=None):
    runner = runner or subprocess.run
    if sys.platform != 'darwin':
        return {'status': 'not_verified', 'reason': 'App process observation is macOS-only', 'instances': []}
    try:
        processes = runner(['ps', 'ax', '-o', 'pid=,comm='], capture_output=True, text=True, timeout=5, check=True).stdout
        bindings = {}
        for app, entry in machine.get('apps', {}).items():
            bundle = Path(entry['binding']['application'])
            plist = plistlib.loads((bundle / 'Contents/Info.plist').read_bytes())
            executable = str(bundle / 'Contents/MacOS' / plist['CFBundleExecutable'])
            bindings[executable] = (app, entry['binding']['data_root'])
        ag_entry = machine.get('agents', {}).get('antigravity')
        if ag_entry and 'application' in ag_entry.get('binding', {}):
            bundle = Path(ag_entry['binding']['application'])
            info_plist = bundle / 'Contents/Info.plist'
            if info_plist.is_file():
                plist = plistlib.loads(info_plist.read_bytes())
                executable = str(bundle / 'Contents/MacOS' / plist['CFBundleExecutable'])
                bindings[executable] = ('antigravity', ag_entry['binding']['config_root'])
        rows = []
        for line in processes.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or parts[1] not in bindings or not parts[0].isdigit():
                continue
            pid, executable = parts
            app, bound_root = bindings[executable]
            # Arguments only: do not request or serialize the process environment.
            arguments = runner(['ps', '-p', pid, '-o', 'command='], capture_output=True, text=True, timeout=5, check=True).stdout.strip()
            match = re.search(r'--user-data-dir(?:=|\s)(.*?)(?=\s--|$)', arguments)
            observed = match[1].strip('\"\'') if match else None
            rows.append({'app': app, 'pid': int(pid), 'bound_data_root': bound_root,
                         'observed_data_root': observed,
                         'binding_matches': str(Path(observed).resolve()) == str(Path(bound_root).resolve()) if observed else None})
        return {'status': 'observed', 'instances': rows,
                'scope': 'Explicit process arguments only; default directories and effective sessions are not inferred'}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return {'status': 'not_verified', 'reason': 'Process or App metadata could not be inspected', 'instances': []}


def agent_processes(machine, runner=None):
    """Observe Antigravity processes without reading environment values or sensitive arguments."""
    runner = runner or subprocess.run
    if sys.platform not in ('darwin', 'linux'):
        return {'status': 'not_verified', 'reason': 'Agent process observation requires POSIX ps', 'instances': []}
    ag_entry = machine.get('agents', {}).get('antigravity')
    if not ag_entry:
        return {'status': 'not_applicable', 'instances': []}
    binding = ag_entry.get('binding', {})
    bound_exec = str(Path(binding['executable'])) if 'executable' in binding else None
    bound_app_exec = None
    if 'application' in binding:
        info_plist = Path(binding['application']) / 'Contents/Info.plist'
        if info_plist.is_file():
            try:
                plist = plistlib.loads(info_plist.read_bytes())
                bound_app_exec = str(Path(binding['application']) / 'Contents/MacOS' / plist['CFBundleExecutable'])
            except (OSError, ValueError, KeyError):
                pass
    try:
        processes = runner(['ps', 'ax', '-o', 'pid=,comm='], capture_output=True, text=True, timeout=5, check=True).stdout
        rows = []
        for line in processes.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            pid, comm = parts
            name = Path(comm).name
            kind = None
            if name.startswith('language_server'):
                kind = 'language_server'
            elif bound_exec and comm == bound_exec or name == 'agy':
                kind = 'cli'
            elif bound_app_exec and comm == bound_app_exec or 'Antigravity.app/' in comm or name == 'Antigravity':
                kind = 'application'
            if kind is not None:
                rows.append({'agent': 'antigravity', 'pid': int(pid), 'process': name, 'command_path': comm, 'kind': kind})
        return {'status': 'observed', 'instances': rows,
                'scope': 'Process command paths and PIDs only; environment values and CLI arguments are not collected'}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {'status': 'not_verified', 'reason': 'Agent process metadata could not be inspected', 'instances': []}
