"""Stage C (v0.14.0) adversarial regression tests: --no-cone Additive Sparse Checkout & GC verification."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from claude_config.core.catalog import CatalogResolver, git as catalog_git, verify_git
from claude_config.core.gc_reachability import verify_disposable_checkout
from claude_config.core.schema import SchemaError
from claude_config.core.source_transport import prepare_git
from claude_config.core.sparse_checkout import (
    build_no_cone_rules,
    escape_no_cone_pattern,
    normalize_sparse_paths,
    sparse_paths_covered,
    verify_offline_materialization,
)
from claude_config.core.storage_locks import read_source_marker


def _run_git(cwd, *args, check=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    res = subprocess.run(['git', '-C', str(cwd), *args], env=env, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise AssertionError(f'git {args} failed: {res.stderr}')
    return res


def _make_local_runner(remote_map, *, calls=None, reject_filter=False, allow_file_protocol=True):
    """Test runner that redirects GitHub URLs to local file:// repos while preserving real Git flags."""
    def runner(args, *, extra_env=None):
        if calls is not None:
            calls.append((list(args), dict(extra_env) if extra_env is not None else None))
        if reject_filter and '--filter=blob:none' in args:
            raise SchemaError('获取失败：server does not support --filter')
        rewritten = []
        skip_next = False
        for idx, tok in enumerate(args):
            if skip_next:
                skip_next = False
                continue
            if allow_file_protocol and tok == '-c' and idx + 1 < len(args) and args[idx + 1] == 'protocol.file.allow=never':
                rewritten.extend(['-c', 'protocol.file.allow=always'])
                skip_next = True
                continue
            if tok == '-c' and idx + 1 < len(args) and args[idx + 1].startswith('credential.helper=!gh'):
                skip_next = True
                continue
            rewritten.append(tok)
        # During fetch / checkout / reapply, temporarily map origin URL via -c url.<local>.insteadOf=<github>
        repo_dir = None
        if '-C' in rewritten:
            c_idx = rewritten.index('-C')
            if c_idx + 1 < len(rewritten):
                repo_dir = rewritten[c_idx + 1]
        final = [rewritten[0]]
        for gh_url, local_path in remote_map.items():
            final.extend(['-c', f'url.file://{local_path}.insteadOf={gh_url}'])
        final.extend(rewritten[1:])
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env['GIT_TERMINAL_PROMPT'] = '0'
        if extra_env:
            # Don't run actual ssh for local file:// URLs; keep recorded in calls!
            pass
        res = subprocess.run(final, env=env, capture_output=True, timeout=30)
        if res.returncode != 0:
            raise SchemaError('git failed: ' + res.stderr.decode(errors='replace'))
        return res.stdout
    return runner


class StageCSparseHelpersTests(unittest.TestCase):
    def test_normalize_sparse_paths_collapses_and_validates(self):
        self.assertIsNone(normalize_sparse_paths(None))
        self.assertIsNone(normalize_sparse_paths([]))
        self.assertIsNone(normalize_sparse_paths(['.']))
        self.assertIsNone(normalize_sparse_paths(['a', '.']))
        self.assertEqual(
            normalize_sparse_paths(['.agents/skills/a/', './.agents/skills/a/sub', 'docs/one.md']),
            ('.agents/skills/a', 'docs/one.md'),
        )
        self.assertTrue(sparse_paths_covered(('.agents/skills/a',), ('.agents/skills/a/sub/file.md',)))
        self.assertFalse(sparse_paths_covered(('.agents/skills/a',), ('.agents/skills/b',)))
        self.assertFalse(sparse_paths_covered(('.agents/skills/a',), None))
        for bad in ('../escape', '/abs/path', 'a/../b', 'bad\x00path'):
            with self.assertRaises(SchemaError):
                normalize_sparse_paths([bad])

    def test_escape_and_build_no_cone_rules(self):
        self.assertEqual(escape_no_cone_pattern('dir/[a]*?#!\\'), r'dir/\[a\]\*\?\#\!\\')
        tracked = ['dir/sub/a.txt', 'single.md', 'other/huge.bin']
        self.assertEqual(
            build_no_cone_rules(['dir', 'single.md'], tracked),
            b'/dir/\n/dir/**\n/single.md\n',
        )
        with self.assertRaisesRegex(SchemaError, 'does not exist in commit tree'):
            build_no_cone_rules(['nonexistent'], tracked)


class StageCSparseCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='stage-c-sparse-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state_root = self.root / 'state'
        self.state_root.mkdir()
        self.upstream = self.root / 'upstream'
        self.upstream.mkdir()
        _run_git(self.upstream, 'init', '-q')
        _run_git(self.upstream, 'config', 'uploadpack.allowFilter', 'true')
        (self.upstream / '.agents/skills/alpha').mkdir(parents=True)
        (self.upstream / '.agents/skills/beta').mkdir(parents=True)
        (self.upstream / 'crates').mkdir(parents=True)
        (self.upstream / 'docs').mkdir(parents=True)
        (self.upstream / '.gitignore').write_text('*.tmp\n')
        (self.upstream / '.agents/.gitignore').write_text('*.bak\n')
        (self.upstream / '.gitmodules').write_text('# placeholder gitmodules\n')
        (self.upstream / '.agents/skills/alpha/SKILL.md').write_text('alpha skill\n')
        (self.upstream / '.agents/skills/alpha/ref.md').write_text('alpha ref\n')
        os.symlink('ref.md', self.upstream / '.agents/skills/alpha/link.md')
        (self.upstream / '.agents/skills/beta/SKILL.md').write_text('beta skill\n')
        (self.upstream / 'docs/guide.md').write_text('single file guide\n')
        (self.upstream / 'README.md').write_text('root readme should stay excluded in no-cone!\n')
        (self.upstream / 'crates/big.bin').write_bytes(b'B' * 200_000)
        _run_git(self.upstream, 'add', '.')
        _run_git(self.upstream, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'init')
        self.commit = _run_git(self.upstream, 'rev-parse', 'HEAD').stdout.strip()
        self.repo = 'example/monorepo'
        self.slug = 'example--monorepo'
        self.remote_map = {
            f'https://github.com/{self.repo}.git': str(self.upstream),
            f'git@github.com:{self.repo}.git': str(self.upstream),
        }
        self.checkout = self.state_root / 'sources' / self.slug / self.commit

    def _prepare(self, sparse_paths=None, *, git_transport='gh-https', calls=None, reject_filter=False):
        runner = _make_local_runner(self.remote_map, calls=calls, reject_filter=reject_filter)
        return prepare_git(
            self.checkout,
            self.repo,
            self.commit,
            git_transport=git_transport,
            runner=runner,
            state_root=self.state_root,
            sparse_paths=sparse_paths,
        )

    def test_initial_no_cone_sparse_checkout_partial_clone_and_offline_verification(self):
        changed = self._prepare(sparse_paths=['.agents/skills/alpha', 'docs/guide.md'])
        self.assertTrue(changed)
        # Only requested dir & single file are on disk; root README.md and crates/big.bin are excluded!
        self.assertTrue((self.checkout / '.agents/skills/alpha/SKILL.md').is_file())
        self.assertTrue((self.checkout / '.agents/skills/alpha/link.md').is_symlink())
        self.assertTrue((self.checkout / 'docs/guide.md').is_file())
        self.assertFalse((self.checkout / 'README.md').exists())
        self.assertFalse((self.checkout / 'crates/big.bin').exists())
        self.assertFalse((self.checkout / '.agents/skills/beta').exists())

        # Marker records checkout_mode='sparse' and normalized sparse_paths
        marker = read_source_marker(self.checkout)
        self.assertEqual(marker['checkout_mode'], 'sparse')
        self.assertEqual(marker['sparse_paths'], ['.agents/skills/alpha', 'docs/guide.md'])

        # Big blob (200 KiB) must NOT have been fetched into local object store!
        big_blob_oid = _run_git(self.upstream, 'rev-parse', 'HEAD:crates/big.bin').stdout.strip()
        all_objs = _run_git(self.checkout, 'cat-file', '--batch-all-objects', '--batch-check=%(objectname)').stdout.splitlines()
        self.assertNotIn(big_blob_oid, all_objs)

        # Delete upstream completely (true offline / airplane mode!) -> all verifications MUST pass offline!
        shutil.rmtree(self.upstream)
        verify_git(self.checkout, self.repo, self.commit)
        self.assertGreaterEqual(verify_offline_materialization(self.checkout), 3)
        info = verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)
        self.assertEqual(info['provenance'], 'managed_source_marker')
        self.assertTrue(info['has_tracked_symlinks'])

        # Covered request returns False with zero network calls!
        calls = []
        self.assertFalse(self._prepare(sparse_paths=['.agents/skills/alpha/SKILL.md'], calls=calls))
        self.assertEqual(calls, [])

    def test_additive_expansion_and_rollback_on_reapply_failure(self):
        self._prepare(sparse_paths=['.agents/skills/alpha'])
        self.assertFalse((self.checkout / '.agents/skills/beta/SKILL.md').exists())

        # Failed reapply must roll back .git/info/sparse-checkout & leave marker intact
        orig_rules = (self.checkout / '.git/info/sparse-checkout').read_bytes()
        def failing_runner(args, *, extra_env=None):
            if 'reapply' in args:
                raise SchemaError('simulated network drop')
            return _make_local_runner(self.remote_map)(args, extra_env=extra_env)
        with self.assertRaisesRegex(SchemaError, 'simulated network drop'):
            prepare_git(
                self.checkout, self.repo, self.commit,
                runner=failing_runner, state_root=self.state_root,
                sparse_paths=['.agents/skills/beta'],
            )
        self.assertEqual((self.checkout / '.git/info/sparse-checkout').read_bytes(), orig_rules)
        self.assertEqual(read_source_marker(self.checkout)['sparse_paths'], ['.agents/skills/alpha'])
        verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)

        # Successful additive expansion (sparse -> sparse union)
        self.assertTrue(self._prepare(sparse_paths=['.agents/skills/beta']))
        self.assertTrue((self.checkout / '.agents/skills/alpha/SKILL.md').is_file())
        self.assertTrue((self.checkout / '.agents/skills/beta/SKILL.md').is_file())
        self.assertFalse((self.checkout / 'crates/big.bin').exists())
        self.assertEqual(
            read_source_marker(self.checkout)['sparse_paths'],
            ['.agents/skills/alpha', '.agents/skills/beta'],
        )
        verify_offline_materialization(self.checkout)
        verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)

    def test_sparse_to_full_clean_rebuild_leaves_zero_sparse_artifacts(self):
        # P0-C6 regression: upgrading sparse -> full must cleanly rebuild via .fetch-* (never sparse-checkout disable)
        self._prepare(sparse_paths=['.agents/skills/alpha'])
        self.assertTrue((self.checkout / '.git/config.worktree').exists())
        self.assertTrue((self.checkout / '.git/info/sparse-checkout').exists())

        self.assertTrue(self._prepare(sparse_paths=None))
        self.assertEqual(read_source_marker(self.checkout)['checkout_mode'], 'full')
        self.assertNotIn('sparse_paths', read_source_marker(self.checkout))
        self.assertFalse((self.checkout / '.git/config.worktree').exists())
        self.assertFalse((self.checkout / '.git/info/sparse-checkout').exists())
        self.assertFalse(list((self.checkout / '.git/objects/pack').glob('*.promisor')))
        self.assertTrue((self.checkout / 'crates/big.bin').is_file())
        self.assertTrue((self.checkout / 'README.md').is_file())
        # Must pass strict NON-sparse verify_disposable_checkout allowlist!
        verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)

    def test_ssh_extra_env_passed_to_fetch_checkout_and_reapply(self):
        # P0-C3 regression: GIT_SSH_COMMAND must be passed to fetch, checkout, AND sparse-checkout reapply!
        calls = []
        self._prepare(sparse_paths=['.agents/skills/alpha'], git_transport='ssh', calls=calls)
        fetch_calls = [(a, e) for a, e in calls if 'fetch' in a]
        checkout_calls = [(a, e) for a, e in calls if 'checkout' in a and 'sparse-checkout' not in a]
        self.assertTrue(fetch_calls and fetch_calls[0][1] and 'GIT_SSH_COMMAND' in fetch_calls[0][1])
        self.assertTrue(checkout_calls and checkout_calls[0][1] and 'GIT_SSH_COMMAND' in checkout_calls[0][1])

        calls2 = []
        self._prepare(sparse_paths=['.agents/skills/beta'], git_transport='ssh', calls=calls2)
        reapply_calls = [(a, e) for a, e in calls2 if 'reapply' in a]
        self.assertTrue(reapply_calls and reapply_calls[0][1] and 'GIT_SSH_COMMAND' in reapply_calls[0][1])

    def test_sigkill_residual_index_lock_recovers_cleanly_via_rebuild(self):
        # P0-C3 crash recovery: residual .git/index.lock on sparse checkout recovers via .fetch-* rebuild
        self._prepare(sparse_paths=['.agents/skills/alpha'])
        (self.checkout / '.git/index.lock').write_text('stale lock from sigkill')
        self.assertTrue(self._prepare(sparse_paths=['.agents/skills/beta']))
        self.assertFalse((self.checkout / '.git/index.lock').exists())
        self.assertEqual(
            read_source_marker(self.checkout)['sparse_paths'],
            ['.agents/skills/alpha', '.agents/skills/beta'],
        )
        verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)

    def test_allow_filter_false_fallback_produces_valid_disposable_sparse_checkout(self):
        self.assertTrue(self._prepare(sparse_paths=['.agents/skills/alpha'], reject_filter=True))
        self.assertTrue((self.checkout / '.agents/skills/alpha/SKILL.md').is_file())
        self.assertFalse((self.checkout / 'crates/big.bin').exists())
        verify_offline_materialization(self.checkout)
        verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)

    def test_catalog_git_no_optional_locks_never_mutates_index_and_errors_clearly_on_excluded_path(self):
        self._prepare(sparse_paths=['.agents/skills/alpha'])
        index_path = self.checkout / '.git/index'
        before_index = hashlib.sha256(index_path.read_bytes()).hexdigest()
        # Bump mtime of tracked file without changing content -> git status without --no-optional-locks would rewrite index!
        skill = self.checkout / '.agents/skills/alpha/SKILL.md'
        st = skill.stat()
        os.utime(skill, (st.st_atime + 10, st.st_mtime + 10))
        verify_git(self.checkout, self.repo, self.commit)
        self.assertEqual(hashlib.sha256(index_path.read_bytes()).hexdigest(), before_index)

        # CatalogResolver._tree on excluded path must raise clear sparse-checkout error
        resolver = CatalogResolver(manager=None)
        with self.assertRaisesRegex(SchemaError, 'not materialized in sparse checkout'):
            resolver._tree(self.checkout, self.checkout / '.agents/skills/beta', 'SKILL.md')

    def test_gc_verify_disposable_checkout_adversarial_tamper_matrix(self):
        # Test EVERY tamper vector against a managed sparse checkout (P0-C2 & P1-C5)
        self._prepare(sparse_paths=['.agents/skills/alpha'])
        # Baseline clean sparse checkout passes
        verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)

        # 1a. Excluded-path smuggling: write exact remote bytes at an S-flagged path on disk!
        smuggled = self.checkout / 'README.md'
        smuggled.write_text('root readme should stay excluded in no-cone!\n')
        with self.assertRaisesRegex(ValueError, 'H/S flags disagree|excluded sparse path unexpectedly exists'):
            verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)
        # 1b. Even if attacker re-applies --skip-worktree after writing README.md, lstat catches it!
        _run_git(self.checkout, 'update-index', '--skip-worktree', 'README.md')
        with self.assertRaisesRegex(ValueError, 'excluded sparse path unexpectedly exists|H/S flags disagree'):
            verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)
        smuggled.unlink()

        # 2. Malicious key in .git/config.worktree (e.g. core.hooksPath)
        wt_cfg = self.checkout / '.git/config.worktree'
        orig_wt = wt_cfg.read_bytes()
        wt_cfg.write_bytes(orig_wt + b'\thooksPath = /tmp/evil\n')
        with self.assertRaisesRegex(ValueError, 'config.worktree'):
            verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)
        wt_cfg.write_bytes(orig_wt)

        # 3. Malicious partialclonefilter value in .git/config
        cfg = self.checkout / '.git/config'
        orig_cfg = cfg.read_bytes()
        cfg.write_bytes(orig_cfg.replace(b'blob:none', b'tree:0'))
        with self.assertRaisesRegex(ValueError, 'partialclonefilter'):
            verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)
        cfg.write_bytes(orig_cfg)

        # 4. Orphan .promisor file without paired .pack/.idx
        orphan_promisor = self.checkout / '.git/objects/pack' / ('pack-' + 'a' * 40 + '.promisor')
        orphan_promisor.write_bytes(b'')
        with self.assertRaisesRegex(ValueError, 'missing paired'):
            verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)
        orphan_promisor.unlink()

        # 5. Tampered .git/info/sparse-checkout disagreeing with marker
        sc = self.checkout / '.git/info/sparse-checkout'
        orig_sc = sc.read_bytes()
        sc.write_bytes(orig_sc + b'/docs/guide.md\n')
        with self.assertRaisesRegex(ValueError, 'sparse-checkout disagrees'):
            verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)
        sc.write_bytes(orig_sc)

        # 6. assume-unchanged 'h' flag on an H entry
        _run_git(self.checkout, 'update-index', '--assume-unchanged', '.agents/skills/alpha/SKILL.md')
        with self.assertRaisesRegex(ValueError, 'hidden flag'):
            verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)
        _run_git(self.checkout, 'update-index', '--no-assume-unchanged', '.agents/skills/alpha/SKILL.md')

        # 6b. Empty unexpected directory under excluded sparse subtree (P2-3 regression!)
        empty_excluded = self.checkout / 'crates'
        empty_excluded.mkdir()
        with self.assertRaisesRegex(ValueError, 'unexpected directory in sparse checkout'):
            verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)
        empty_excluded.rmdir()

        # 7. Dangling local Git blob object inside sparse checkout (must be caught OFFLINE!)
        shutil.rmtree(self.upstream)
        res = subprocess.run(
            ['git', '-C', str(self.checkout), 'hash-object', '-w', '--stdin'],
            input=b'secret dangling payload\n', capture_output=True, check=True,
        )
        self.assertTrue(res.stdout.strip())
        with self.assertRaisesRegex(ValueError, 'unreachable/dangling'):
            verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)

    def test_gc_non_sparse_rejects_arbitrary_extensions_key(self):
        # P1-C5 regression: non-sparse checkout must reject blanket extensions.* keys!
        self._prepare(sparse_paths=None)
        verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)
        cfg = self.checkout / '.git/config'
        cfg.write_bytes(cfg.read_bytes() + b'\n[extensions]\n\tcustomEvil = true\n')
        with self.assertRaisesRegex(ValueError, 'unexpected local setting: extensions.customevil'):
            verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)

    def test_fetch_baseline_aggregates_multi_alias_and_external_evidence_sparse_paths(self):
        # P0-C4 & P2-2 regression: directory resources do NOT invent nonexistent sibling evidence paths,
        # single-file resources normalize `..` cleanly and never widen to full checkout on `.`!
        from claude_config.core.sparse_checkout import expand_file_evidence_paths
        tracked = [
            'rules/guide.md', 'rules/evidence.md', 'shared/ev.md',
            'skills/alpha/SKILL.md', 'skills/alpha/evidence.md', 'root.md',
        ]
        self.assertEqual(
            expand_file_evidence_paths(['rules/guide.md'], tracked, [('rules/guide.md', 'evidence.md')]),
            ('rules/evidence.md', 'rules/guide.md'),
        )
        self.assertEqual(
            expand_file_evidence_paths(['rules/guide.md'], tracked, [('rules/guide.md', '../shared/ev.md')]),
            ('rules/guide.md', 'shared/ev.md'),
        )
        self.assertEqual(
            expand_file_evidence_paths(['root.md'], tracked, [('root.md', '.')]),
            ('root.md',),
        )
        self.assertEqual(
            expand_file_evidence_paths(['skills/alpha'], tracked, [('skills/alpha', 'evidence.md')]),
            ('skills/alpha',),
        )

    def test_dirty_user_edits_and_local_branch_in_sparse_checkout_are_never_overwritten(self):
        # P0-2 regression: local edits, untracked files, and local branches must Fail-Closed!
        self._prepare(sparse_paths=['.agents/skills/alpha'])
        skill = self.checkout / '.agents/skills/alpha/SKILL.md'
        skill.write_text('USER LOCAL EDIT DO NOT DESTROY\n')
        untracked = self.checkout / 'user-notes.txt'
        untracked.write_text('important\n')
        with self.assertRaises(SchemaError):
            self._prepare(sparse_paths=['.agents/skills/alpha'])
        self.assertEqual(skill.read_text(), 'USER LOCAL EDIT DO NOT DESTROY\n')
        self.assertTrue(untracked.is_file())
        # Even with a stale index.lock, user edits must NOT be wiped!
        (self.checkout / '.git/index.lock').write_text('stale')
        with self.assertRaises(SchemaError):
            self._prepare(sparse_paths=['.agents/skills/beta'])
        self.assertEqual(skill.read_text(), 'USER LOCAL EDIT DO NOT DESTROY\n')
        self.assertTrue(untracked.is_file())
        (self.checkout / '.git/index.lock').unlink()
        untracked.unlink()
        skill.write_text('alpha skill\n')

        # Local branch with local commit must NOT be destroyed!
        _run_git(self.checkout, 'checkout', '-q', '-b', 'my-local-work')
        (self.checkout / '.agents/skills/alpha/local.txt').write_text('branch work\n')
        _run_git(self.checkout, 'add', '.agents/skills/alpha/local.txt')
        _run_git(self.checkout, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'local')
        with self.assertRaises(SchemaError):
            self._prepare(sparse_paths=['.agents/skills/beta'])
        self.assertEqual(_run_git(self.checkout, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip(), 'my-local-work')

    def test_concurrent_initial_publish_expands_both_sparse_subsets(self):
        # P0-3 regression: concurrent threads fetching different sparse_paths on same nonexistent commit
        # must end with BOTH subsets materialized (union)!
        import threading
        barrier = threading.Barrier(2)
        results = {}
        errors = []

        def worker(name, sp):
            try:
                base_runner = _make_local_runner(self.remote_map)
                def sync_runner(args, *, extra_env=None):
                    out = base_runner(args, extra_env=extra_env)
                    if 'checkout' in args and 'sparse-checkout' not in args:
                        try:
                            barrier.wait(timeout=10)
                        except threading.BrokenBarrierError:
                            pass
                    return out
                res = prepare_git(
                    self.checkout, self.repo, self.commit,
                    runner=sync_runner, state_root=self.state_root, sparse_paths=sp,
                )
                results[name] = res
            except BaseException as exc:
                errors.append((name, exc))

        t1 = threading.Thread(target=worker, args=('a', ['.agents/skills/alpha']))
        t2 = threading.Thread(target=worker, args=('b', ['.agents/skills/beta']))
        t1.start(); t2.start()
        t1.join(timeout=30); t2.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertTrue((self.checkout / '.agents/skills/alpha/SKILL.md').is_file())
        self.assertTrue((self.checkout / '.agents/skills/beta/SKILL.md').is_file())
        self.assertEqual(
            read_source_marker(self.checkout)['sparse_paths'],
            ['.agents/skills/alpha', '.agents/skills/beta'],
        )
        verify_disposable_checkout(self.checkout, self.slug, self.commit, expected_repo=self.repo)

    def test_catalog_resolver_invalidate_repo_after_sparse_expansion(self):
        # P0-4 regression: after expanding a sparse checkout, invalidate_repo clears stale skip-worktree cache!
        self._prepare(sparse_paths=['.agents/skills/alpha'])
        resolver = CatalogResolver(manager=None)
        self.assertIn('.agents/skills/beta/SKILL.md', resolver._skip_worktree_paths(self.checkout))
        self._prepare(sparse_paths=['.agents/skills/beta'])
        resolver.invalidate_repo(self.checkout)
        self.assertNotIn('.agents/skills/beta/SKILL.md', resolver._skip_worktree_paths(self.checkout))

    def test_trailing_space_path_preserved_and_escaped(self):
        # P2-1 regression: tracked path with trailing space is preserved by normalize_sparse_paths
        self.assertEqual(normalize_sparse_paths(['trailing/file ']), ('trailing/file ',))
        self.assertEqual(escape_no_cone_pattern('trailing/file '), 'trailing/file\\ ')


if __name__ == '__main__':
    unittest.main()
