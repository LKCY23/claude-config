"""Shared source retrieval transports (Git HTTPS/SSH and public Release fallback)."""
from contextlib import nullcontext
import errno
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import uuid

from .catalog import verify_git
from .native import parse_json_document
from .reporting import _private_path
from .schema import SchemaError, require
from .sparse_checkout import (
    build_no_cone_rules,
    expand_file_evidence_paths,
    list_tree_paths,
    missing_auxiliary_blob_oids,
    normalize_sparse_paths,
    sparse_paths_covered,
    verify_offline_materialization,
    working_tree_has_user_edits_against_head,
)
from .storage_locks import (
    STAGING_MARKER_NAME,
    current_storage_lease,
    read_source_marker,
    source_checkout_lock,
    storage_lock,
    write_source_marker,
    write_staging_marker,
)
from .transaction import atomic_write, sync_directory

GIT_TRANSPORTS = ('gh-https', 'ssh')
DEFAULT_GIT_TRANSPORT = 'gh-https'

_AUTH_ERROR_MARKERS = (
    '401',
    'requires authentication',
    'not logged',
    'bad credentials',
    '凭据当前不可用',
)
_SSH_ERROR_MARKERS = (
    'permission denied',
    'publickey',
    'host key verification',
    'could not read from remote repository',
)
_SSH_DROP_MARKERS = (
    'connection closed',
    'connection reset',
    'kex_exchange_identification',
    'banner exchange',
    'broken pipe',
)
_NETWORK_ERROR_MARKERS = (
    'could not resolve',
    'timed out',
    'failed to connect',
    'network is unreachable',
    'connection reset',
    'connection closed',
    'ssl_error',
    'unexpected eof',
)


def validate_git_transport(transport):
    """Ensure the requested Git transport policy is one of the supported values."""
    require(transport in GIT_TRANSPORTS, f'Unsupported git transport: {transport}')
    return transport


def git_remote_url(repo, transport=DEFAULT_GIT_TRANSPORT):
    """Return the GitHub remote URL corresponding to the selected Git transport."""
    validate_git_transport(transport)
    if transport == 'ssh':
        return f'git@github.com:{repo}.git'
    return f'https://github.com/{repo}.git'


def classify_command_error(stderr_text, *, context=None):
    """Map native git/gh stderr to safe, credential-free SchemaError diagnostics."""
    diagnostic = (stderr_text or '').lower()
    repo = (context or {}).get('repo')
    transport = (context or {}).get('transport')
    prefix = f'[{repo}] ' if isinstance(repo, str) and repo else ''
    if any(marker in diagnostic for marker in _AUTH_ERROR_MARKERS):
        return SchemaError(prefix + 'GitHub 凭据当前不可用或被拒绝；检查当前执行环境的登录和钥匙串可访问性，不能仅据此认定 token 过期。')
    if any(marker in diagnostic for marker in _SSH_DROP_MARKERS) and (
        transport == 'ssh' or 'port 22' in diagnostic or 'ssh' in diagnostic or 'git@' in diagnostic
    ):
        return SchemaError(
            prefix + 'SSH 拉取失败：连接被对端或代理断开（常见于代理拦截 22 端口）；可改用 --git-transport gh-https 或配置 github.com 走 ssh.github.com:443；未修改配置选择。'
        )
    if any(marker in diagnostic for marker in _SSH_ERROR_MARKERS):
        return SchemaError(prefix + 'SSH 拉取失败：请检查本机 GitHub SSH Key、ssh-agent 或 ~/.ssh/config；未修改配置选择。')
    if '403' in diagnostic or '404' in diagnostic or 'repository not found' in diagnostic:
        return SchemaError(prefix + 'GitHub 拒绝访问或找不到明确来源；核对仓库、Release 和当前账号权限。')
    if any(text in diagnostic for text in _NETWORK_ERROR_MARKERS):
        return SchemaError(prefix + '获取固定来源时网络不可达、连接断开或超时；已保留准备好的来源，未采用配置。')
    if transport == 'ssh':
        return SchemaError(prefix + 'SSH 获取失败：检查 GitHub 访问权限、代理/网络及 SSH 配置；可尝试 --git-transport gh-https；未修改配置选择。')
    return SchemaError(prefix + '获取失败：检查 GitHub 访问权限、网络及 Git/gh 配置；未修改配置选择。')


def _is_auth_unavailable(exc):
    if isinstance(exc, FileNotFoundError):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _AUTH_ERROR_MARKERS)


def _invoke_runner(runner, args, *, extra_env=None):
    if extra_env is None:
        return runner(args)
    return runner(args, extra_env=extra_env)


def _infer_state_root(root, explicit_state_root=None, active_lease=None):
    if explicit_state_root is not None:
        return Path(explicit_state_root).expanduser().absolute()
    if active_lease is not None:
        return active_lease.state_root
    if root.parent.parent.name == 'sources':
        return root.parent.parent.parent
    return None


def _build_git_transport_args(repo_dir, git_transport):
    common = [
        'git', '-C', str(repo_dir),
        '-c', 'core.hooksPath=/dev/null',
        '-c', 'core.fsmonitor=false',
        '-c', 'protocol.file.allow=never',
        '-c', 'credential.helper=',
    ]
    extra_env = None
    if git_transport == 'gh-https':
        common.append('-c')
        common.append('credential.helper=!gh auth git-credential')
    else:
        extra_env = {'GIT_SSH_COMMAND': os.environ.get('GIT_SSH_COMMAND') or 'ssh -o BatchMode=yes'}
    return common, extra_env


def _transport_from_origin(repo_dir, default_transport):
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        res = subprocess.run(
            ['git', '--no-optional-locks', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false',
             '-C', str(repo_dir), 'remote', 'get-url', 'origin'],
            env=env, capture_output=True, text=True, timeout=15,
        )
        if res.returncode == 0:
            url = res.stdout.strip()
            if url.startswith(('git@', 'ssh://')):
                return 'ssh'
            if url.startswith('https://'):
                return 'gh-https'
    except (OSError, subprocess.SubprocessError):
        pass
    return default_transport


def _can_retry_without_filter(exc):
    msg = str(exc).lower()
    for fatal in ('凭据', '401', '403', '404', 'ssh', '网络不可达', '超时', '断开', '拒绝访问'):
        if fatal in msg:
            return False
    return True


def _checkout_is_healthy_for_paths(root, repo, commit, requested_sparse):
    """Return (covered_and_healthy, marker_or_none, mode, cur_paths)."""
    try:
        marker = read_source_marker(root)
    except (OSError, ValueError, SchemaError):
        return False, None, None, ()
    mode = 'full' if marker is None else marker.get('checkout_mode', 'full')
    cur_paths = tuple(marker.get('sparse_paths') or ()) if marker is not None and mode == 'sparse' else ()
    if (root / '.git' / 'index.lock').exists():
        return False, marker, mode, cur_paths
    if marker is not None and (marker['repo'].lower() != repo.lower() or marker['commit'].lower() != commit.lower()):
        return False, marker, mode, cur_paths
    try:
        verify_git(root, repo, commit)
        if mode == 'sparse':
            sparse_file = root / '.git' / 'info' / 'sparse-checkout'
            if sparse_file.is_symlink() or not sparse_file.is_file():
                return False, marker, mode, cur_paths
            tracked = list_tree_paths(root, 'HEAD')
            expected_rules = build_no_cone_rules(cur_paths, tracked)
            if sparse_file.read_bytes() != expected_rules:
                return False, marker, mode, cur_paths
            verify_offline_materialization(root)
    except (OSError, ValueError, SchemaError, subprocess.SubprocessError):
        return False, marker, mode, cur_paths
    if mode == 'full':
        return True, marker, mode, cur_paths
    if requested_sparse is not None and sparse_paths_covered(cur_paths, requested_sparse):
        return True, marker, mode, cur_paths
    return False, marker, mode, cur_paths


def _prefetch_auxiliary_blobs(repo_dir, runner, common, extra_env):
    """Fetch ancestor `.gitignore` and `.gitmodules` blobs into the local object store without checking them out."""
    missing = missing_auxiliary_blob_oids(repo_dir)
    if missing:
        _invoke_runner(
            runner,
            [*common, 'fetch', '--quiet', '--no-tags', '--no-write-fetch-head', 'origin', *missing],
            extra_env=extra_env,
        )


def _assert_safe_sparse_for_recovery_or_upgrade(root, repo, commit, *, allow_index_lock=True):
    """Fail-Closed unless `root` is a clean managed sparse checkout (or SIGKILL'd mid-expansion with zero user edits).

    NEVER permits overwriting user-modified files, untracked files, local branches/refs, or wrong HEAD commits.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_NO_LAZY_FETCH'] = '1'
    git_base = ['git', '--no-optional-locks', '--literal-pathspecs',
                '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-C', str(root)]
    rev = subprocess.run([*git_base, 'rev-parse', '--show-toplevel', 'HEAD'], env=env, capture_output=True, text=True, timeout=20)
    require(rev.returncode == 0, 'Cannot inspect existing sparse checkout')
    lines = rev.stdout.splitlines()
    require(len(lines) == 2 and Path(lines[0]).resolve() == Path(root).resolve(), 'Source root is not a repository root')
    require(lines[1].strip() == commit, 'Selected checkout does not match the fixed commit')
    sym = subprocess.run([*git_base, 'symbolic-ref', '-q', 'HEAD'], env=env, capture_output=True, text=True, timeout=20)
    require(sym.returncode != 0, 'Selected source is on a local branch; refusing to overwrite local work')
    refs = subprocess.run([*git_base, 'for-each-ref', '--format=%(refname)'], env=env, capture_output=True, text=True, timeout=20)
    require(refs.returncode == 0 and not refs.stdout.strip(), 'Selected source contains local refs; refusing to overwrite local work')
    remote = subprocess.run([*git_base, 'remote', 'get-url', 'origin'], env=env, capture_output=True, text=True, timeout=20)
    require(remote.returncode == 0, 'Cannot inspect existing sparse checkout origin')
    from .gc_reachability import parse_origin_repo
    origin_repo = parse_origin_repo(remote.stdout.strip())
    require(origin_repo is not None and origin_repo.lower() == repo.lower(), 'Selected repository identity does not match the declared source')
    has_index_lock = (Path(root) / '.git' / 'index.lock').exists()
    if has_index_lock:
        require(allow_index_lock, 'Selected source has an active .git/index.lock')
        require(not working_tree_has_user_edits_against_head(root),
                'Selected source has local changes or untracked files; refusing to overwrite')
    else:
        verify_git(root, repo, commit)


def _fetch_into_staging(stage, repo, commit, *, git_transport, runner, sparse_paths, evidence_pairs=(), lease=None):
    stage_path = Path(stage)
    if lease is not None:
        lease.add_staging_dir(stage)
    staging_marker = write_staging_marker(
        stage,
        repo,
        commit,
        lease_id=lease.lease_id if lease is not None else None,
    )
    _invoke_runner(runner, ['git', '-c', 'core.hooksPath=/dev/null', 'init', '--quiet', str(stage)])
    # Immutable prepared checkouts must match raw Git blob bytes verbatim, even when
    # upstream .gitattributes requests eol=crlf or smudge filters.
    info_dir = stage_path / '.git' / 'info'
    info_dir.mkdir(parents=True, exist_ok=True)
    (info_dir / 'attributes').write_text(
        '* -text -eol -filter -ident -working-tree-encoding\n',
        encoding='utf-8',
    )
    remote_url = git_remote_url(repo, git_transport)
    _invoke_runner(runner, ['git', '-C', str(stage), 'remote', 'add', 'origin', remote_url])
    common, extra_env = _build_git_transport_args(stage, git_transport)

    def _format_fetch_error(exc):
        message = str(exc)
        if git_transport == 'ssh' and '获取失败：' in message and '--git-transport gh-https' not in message:
            message += '（可尝试改用 --git-transport gh-https）'
        if repo not in message and git_transport not in message:
            return SchemaError(f'[{repo} ({git_transport})] {message}')
        if message != str(exc):
            return SchemaError(message)
        return exc

    def _run_fetch(args):
        try:
            _invoke_runner(runner, args, extra_env=extra_env)
        except SchemaError as exc:
            raise _format_fetch_error(exc) from exc

    if sparse_paths is not None:
        try:
            _invoke_runner(
                runner,
                [*common, 'fetch', '--quiet', '--depth=1', '--filter=blob:none', 'origin', commit],
                extra_env=extra_env,
            )
        except SchemaError as exc:
            if not _can_retry_without_filter(exc):
                raise _format_fetch_error(exc) from exc
            _run_fetch([*common, 'fetch', '--quiet', '--depth=1', 'origin', commit])
        tree_paths = list_tree_paths(stage_path, 'FETCH_HEAD')
        effective_sparse = expand_file_evidence_paths(sparse_paths, tree_paths, evidence_pairs)
        if effective_sparse is None:
            # Evidence resolution widened to full tree; rebuild without promisor filter via full fetch.
            _run_fetch([*common, 'fetch', '--quiet', '--depth=1', 'origin', commit])
            _invoke_runner(runner, [*common, 'checkout', '--quiet', '--detach', 'FETCH_HEAD'], extra_env=extra_env)
            if staging_marker.exists() and not staging_marker.is_symlink():
                staging_marker.unlink()
            verify_git(stage_path, repo, commit)
            write_source_marker(stage_path, repo, commit, transport=git_transport, checkout_mode='full')
            return
        rules_bytes = build_no_cone_rules(effective_sparse, tree_paths)
        _invoke_runner(runner, [*common, 'sparse-checkout', 'init', '--no-cone'])
        atomic_write(info_dir / 'sparse-checkout', rules_bytes, 0o600)
        _invoke_runner(runner, [*common, 'checkout', '--quiet', '--detach', 'FETCH_HEAD'], extra_env=extra_env)
        _prefetch_auxiliary_blobs(stage_path, runner, common, extra_env)
        if staging_marker.exists() and not staging_marker.is_symlink():
            staging_marker.unlink()
        verify_offline_materialization(stage_path)
        verify_git(stage_path, repo, commit)
        write_source_marker(
            stage_path,
            repo,
            commit,
            transport=git_transport,
            checkout_mode='sparse',
            sparse_paths=list(effective_sparse),
        )
    else:
        _run_fetch([*common, 'fetch', '--quiet', '--depth=1', 'origin', commit])
        _invoke_runner(runner, [*common, 'checkout', '--quiet', '--detach', 'FETCH_HEAD'], extra_env=extra_env)
        if staging_marker.exists() and not staging_marker.is_symlink():
            staging_marker.unlink()
        verify_git(stage_path, repo, commit)
        write_source_marker(
            stage_path,
            repo,
            commit,
            transport=git_transport,
            checkout_mode='full',
        )


def _atomic_replace_checkout(stage_path, root, repo, commit, *, lease=None):
    # Use `.fetch-replace-*` + staging marker so GC can safely reclaim leftovers after a SIGKILL.
    backup_path = root.parent / f'.fetch-replace-{uuid.uuid4().hex[:12]}'
    if lease is not None:
        lease.add_staging_dir(backup_path)
    root.rename(backup_path)
    try:
        try:
            write_staging_marker(
                backup_path,
                repo,
                commit,
                lease_id=lease.lease_id if lease is not None else None,
            )
        except (OSError, ValueError):
            pass
        stage_path.rename(root)
    except BaseException:
        if not root.exists() and backup_path.exists():
            stale_marker = backup_path / STAGING_MARKER_NAME
            if stale_marker.exists() and not stale_marker.is_symlink():
                try:
                    stale_marker.unlink()
                except OSError:
                    pass
            backup_path.rename(root)
        raise
    sync_directory(root.parent)
    shutil.rmtree(backup_path, ignore_errors=True)


def _expand_or_rebuild_existing_locked(
    root,
    repo,
    commit,
    requested,
    evidence_pairs,
    *,
    git_transport,
    runner,
    active_lease,
    prebuilt_stage=None,
    prebuilt_is_full=False,
):
    """Expand or cleanly rebuild an existing sparse checkout while holding storage_lock + source_checkout_lock."""
    require(not root.is_symlink() and root.is_dir(), 'Source destination changed during expansion')
    effective_req = requested
    if requested is not None and evidence_pairs and not (root / '.git' / 'index.lock').exists():
        try:
            effective_req = expand_file_evidence_paths(requested, list_tree_paths(root, 'HEAD'), evidence_pairs)
        except (OSError, ValueError, SchemaError, subprocess.SubprocessError):
            effective_req = requested
    covered, marker, cur_mode, cur_paths = _checkout_is_healthy_for_paths(root, repo, commit, effective_req)
    if covered:
        return False
    if cur_mode != 'sparse':
        verify_git(root, repo, commit)
        return False

    # Fail-Closed on ANY user modifications, untracked files, local branches/refs, or wrong HEAD!
    _assert_safe_sparse_for_recovery_or_upgrade(root, repo, commit, allow_index_lock=True)

    # Determine whether we can safely expand in place (sparse -> sparse) or must rebuild cleanly.
    can_expand_in_place = False
    union_paths = None
    tracked_paths = None
    if effective_req is not None and marker is not None and not (root / '.git' / 'index.lock').exists():
        sparse_file = root / '.git' / 'info' / 'sparse-checkout'
        tracked_paths = list_tree_paths(root, 'HEAD')
        if sparse_file.is_file() and not sparse_file.is_symlink():
            expected_cur_rules = build_no_cone_rules(cur_paths, tracked_paths)
            if sparse_file.read_bytes() == expected_cur_rules:
                union_paths = normalize_sparse_paths([*cur_paths, *effective_req])
                can_expand_in_place = union_paths is not None

    if can_expand_in_place and union_paths is not None:
        sparse_file = root / '.git' / 'info' / 'sparse-checkout'
        orig_rules = sparse_file.read_bytes()
        new_rules = build_no_cone_rules(union_paths, tracked_paths)
        expand_transport = _transport_from_origin(root, marker.get('transport') or git_transport)
        common, extra_env = _build_git_transport_args(root, expand_transport)
        try:
            atomic_write(sparse_file, new_rules, 0o600)
            _invoke_runner(runner, [*common, 'sparse-checkout', 'reapply'], extra_env=extra_env)
            _prefetch_auxiliary_blobs(root, runner, common, extra_env)
            verify_offline_materialization(root)
            verify_git(root, repo, commit)
            write_source_marker(
                root,
                repo,
                commit,
                transport=marker.get('transport') or expand_transport,
                checkout_mode='sparse',
                sparse_paths=list(union_paths),
            )
        except BaseException:
            try:
                atomic_write(sparse_file, orig_rules, 0o600)
                env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
                subprocess.run(
                    ['git', '-C', str(root), '-c', 'core.hooksPath=/dev/null',
                     '-c', 'core.fsmonitor=false', 'read-tree', '-mu', 'HEAD'],
                    env=env, capture_output=True, timeout=30,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            raise
        return True

    # Clean rebuild in .fetch-* staging (used for sparse -> full upgrades and clean SIGKILL recovery).
    rebuild_paths = (
        None
        if effective_req is None
        else normalize_sparse_paths([*cur_paths, *effective_req])
    )
    if rebuild_paths is None and prebuilt_stage is not None and prebuilt_is_full:
        _atomic_replace_checkout(Path(prebuilt_stage), root, repo, commit, lease=active_lease)
        return True
    with tempfile.TemporaryDirectory(prefix='.fetch-', dir=root.parent) as stage:
        _fetch_into_staging(
            stage,
            repo,
            commit,
            git_transport=git_transport,
            runner=runner,
            sparse_paths=rebuild_paths,
            evidence_pairs=evidence_pairs if rebuild_paths is not None else (),
            lease=active_lease,
        )
        _atomic_replace_checkout(Path(stage), root, repo, commit, lease=active_lease)
    return True


def prepare_git(
    root,
    repo,
    commit,
    *,
    git_transport=DEFAULT_GIT_TRANSPORT,
    runner=None,
    state_root=None,
    lease=None,
    sparse_paths=None,
    evidence_pairs=(),
):
    """Keep existing checkouts intact; publish a new or expanded checkout only when complete."""
    validate_git_transport(git_transport)
    requested = normalize_sparse_paths(sparse_paths)
    evidence_pairs = tuple(evidence_pairs or ())
    root = Path(root).absolute()
    require(not root.is_symlink(), 'Prepared source cannot be a symlink')
    active_lease = lease if lease is not None else current_storage_lease()
    if active_lease is not None:
        active_lease.add_commit(repo, commit)
    if runner is None:
        from ..fetch_baseline import command as runner

    effective_state_root = _infer_state_root(root, state_root, active_lease)

    if root.exists():
        require(root.is_dir(), 'Source destination is not a directory')
        if any(root.iterdir()):
            effective_req = requested
            if requested is not None and evidence_pairs and not (root / '.git' / 'index.lock').exists():
                try:
                    effective_req = expand_file_evidence_paths(requested, list_tree_paths(root, 'HEAD'), evidence_pairs)
                except (OSError, ValueError, SchemaError, subprocess.SubprocessError):
                    effective_req = requested
            covered, _, cur_mode, _ = _checkout_is_healthy_for_paths(root, repo, commit, effective_req)
            if covered:
                return False
            if cur_mode != 'sparse':
                verify_git(root, repo, commit)
                return False
            storage_ctx = (
                storage_lock(effective_state_root, exclusive=False)
                if effective_state_root is not None
                else nullcontext()
            )
            checkout_ctx = (
                source_checkout_lock(effective_state_root, repo, commit)
                if effective_state_root is not None
                else nullcontext()
            )
            with storage_ctx, checkout_ctx:
                return _expand_or_rebuild_existing_locked(
                    root,
                    repo,
                    commit,
                    requested,
                    evidence_pairs,
                    git_transport=git_transport,
                    runner=runner,
                    active_lease=active_lease,
                )

    _private_path(root.parent)
    with tempfile.TemporaryDirectory(prefix='.fetch-', dir=root.parent) as stage:
        _fetch_into_staging(
            stage,
            repo,
            commit,
            git_transport=git_transport,
            runner=runner,
            sparse_paths=requested,
            evidence_pairs=evidence_pairs if requested is not None else (),
            lease=active_lease,
        )
        storage_ctx = (
            storage_lock(effective_state_root, exclusive=False)
            if effective_state_root is not None
            else nullcontext()
        )
        checkout_ctx = (
            source_checkout_lock(effective_state_root, repo, commit)
            if effective_state_root is not None
            else nullcontext()
        )
        with storage_ctx, checkout_ctx:
            require(not root.is_symlink(), 'Prepared source cannot be a symlink')
            if root.exists():
                require(root.is_dir(), 'Source destination changed during retrieval')
                if any(root.iterdir()):
                    return _expand_or_rebuild_existing_locked(
                        root,
                        repo,
                        commit,
                        requested,
                        evidence_pairs,
                        git_transport=git_transport,
                        runner=runner,
                        active_lease=active_lease,
                        prebuilt_stage=stage,
                        prebuilt_is_full=(requested is None),
                    )
                try:
                    root.rmdir()
                except OSError as exc:
                    if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                        require(not root.is_symlink(), 'Prepared source cannot be a symlink')
                        if root.is_dir() and any(root.iterdir()):
                            return _expand_or_rebuild_existing_locked(
                                root,
                                repo,
                                commit,
                                requested,
                                evidence_pairs,
                                git_transport=git_transport,
                                runner=runner,
                                active_lease=active_lease,
                                prebuilt_stage=stage,
                                prebuilt_is_full=(requested is None),
                            )
                        if exc.errno != errno.ENOENT:
                            raise
                    else:
                        raise
            try:
                Path(stage).rename(root)
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    require(not root.is_symlink(), 'Prepared source cannot be a symlink')
                    if root.is_dir() and any(root.iterdir()):
                        return _expand_or_rebuild_existing_locked(
                            root,
                            repo,
                            commit,
                            requested,
                            evidence_pairs,
                            git_transport=git_transport,
                            runner=runner,
                            active_lease=active_lease,
                            prebuilt_stage=stage,
                            prebuilt_is_full=(requested is None),
                        )
                raise
            sync_directory(root.parent)
    return True


def _public_github_get(path, *, binary=False, http_opener=None):
    opener = http_opener or urllib.request.urlopen
    url = f"https://api.github.com/{path.lstrip('/')}"
    accept = 'application/octet-stream' if binary else 'application/vnd.github+json'
    req = urllib.request.Request(
        url,
        headers={
            'Accept': accept,
            'User-Agent': 'claude-config',
        },
    )
    try:
        with opener(req, timeout=30) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            raise SchemaError(
                'GitHub 凭据不可用且公开只读访问失败（私有仓库 Release 需本机有效的 gh 登录态，不能匿名读取）。'
            ) from exc
        raise SchemaError(f'公开只读访问 GitHub Release 失败（HTTP {exc.code}）；请检查网络或稍后重试。') from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SchemaError('公开只读访问 GitHub Release 时网络不可达或超时；已保留准备好的来源，未采用配置。') from exc


def github_api(path, *, binary=False, gh_runner=None, http_opener=None, access_state=None):
    """Call gh api first; fall back to read-only public HTTPS only when gh credentials are unavailable."""
    if gh_runner is None:
        from ..fetch_baseline import command as gh_runner

    args = ['gh', 'api', path]
    if binary:
        args += ['-H', 'Accept: application/octet-stream']

    try:
        data = gh_runner(args)
        if access_state is not None:
            access_state['release_access'] = 'gh'
        return data if binary else parse_json_document(data)
    except (SchemaError, FileNotFoundError) as exc:
        if not _is_auth_unavailable(exc):
            raise
        data = _public_github_get(path, binary=binary, http_opener=http_opener)
        if access_state is not None:
            access_state['release_access'] = 'public-https-fallback'
            access_state['release_fallback_reason'] = 'gh_auth_unavailable'
        return data if binary else parse_json_document(data)
