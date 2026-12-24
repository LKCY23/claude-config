"""Phase 1D-2 (M3) tests: 9-root Fail-Closed reachability graph, positive-allowlist gate, and sources/releases GC."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from claude_config import cli as cli_entry
from claude_config.core.gc_plan import build_gc_plan, execute_gc_plan
from claude_config.core.gc_reachability import (
    git_readonly,
    plan_sources_and_releases_gc,
    verify_disposable_checkout,
)
from claude_config.core.journal import current_owner
from claude_config.core.storage_locks import (
    StorageLease,
    issue_preview_pin_lease,
    write_source_marker,
    write_staging_marker,
)
from claude_config.core.transaction import PlanStale, atomic_write


def _exited_owner():
    owner = current_owner()
    return {'pid': 999999, 'start': 'Mon Jan  1 00:00:00 1990', 'host': owner['host']}


def _git_env():
    return {
        **os.environ,
        'GIT_AUTHOR_NAME': 'Test',
        'GIT_AUTHOR_EMAIL': 'test@example.com',
        'GIT_COMMITTER_NAME': 'Test',
        'GIT_COMMITTER_EMAIL': 'test@example.com',
    }


def _make_clean_checkout(state_root, repo, files, *, write_marker=True):
    """Create a realistic detached-HEAD prepared checkout matching prepare_git() layout."""
    with tempfile.TemporaryDirectory() as src_tmp:
        src = Path(src_tmp) / 'up'
        src.mkdir()
        env = _git_env()
        subprocess.run(['git', 'init', '--quiet', str(src)], check=True, env=env)
        for rel, content in files.items():
            p = src / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, tuple) and content[0] == 'symlink':
                p.symlink_to(content[1])
            elif isinstance(content, bytes):
                p.write_bytes(content)
            else:
                p.write_text(content, encoding='utf-8')
        subprocess.run(['git', '-C', str(src), 'add', '-A'], check=True, env=env)
        subprocess.run(['git', '-C', str(src), 'commit', '--quiet', '-m', 'init'], check=True, env=env)
        commit = subprocess.run(
            ['git', '-C', str(src), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        slug = repo.replace('/', '--')
        checkout = Path(state_root) / 'sources' / slug / commit
        checkout.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'init', '--quiet', str(checkout)], check=True, env=env)
        subprocess.run(['git', '-C', str(checkout), 'remote', 'add', 'origin', str(src)], check=True, env=env)
        subprocess.run(['git', '-C', str(checkout), 'fetch', '--quiet', '--depth=1', 'origin', commit], check=True, env=env)
        subprocess.run(['git', '-C', str(checkout), 'checkout', '--quiet', '--detach', 'FETCH_HEAD'], check=True, env=env)
        subprocess.run(['git', '-C', str(checkout), 'remote', 'set-url', 'origin', f'https://github.com/{repo}.git'], check=True, env=env)
        if write_marker:
            write_source_marker(checkout, repo, commit, transport='gh-https')
        return checkout, commit


def _catalog_json(alias, *, external_sources=None):
    resources = {}
    for idx, (repo, commit) in enumerate(external_sources or (), 1):
        resources[f'skill-{idx}'] = {
            'kind': 'skill',
            'description': f'Test external skill {idx}',
            'origin': {'type': 'self', 'author': 'owner'},
            'maintenance': {'owner': 'ours', 'mode': 'original'},
            'source': {'kind': 'external', 'repo': repo, 'commit': commit, 'path': 'pkg'},
            'compatibility': {
                'claude-code': {
                    'mode': 'directory',
                    'entry': 'SKILL.md',
                    'validation': {'status': 'not-evaluated'},
                },
            },
            'requires': {'resources': []},
            'update': {'strategy': 'manual'},
        }
    return json.dumps({
        'schema_version': 1,
        'name': alias,
        'resources': resources,
    }, indent=2) + '\n'


def _write_release_record(state_root, repo, commit, alias, catalog_bytes, *, age_days=0):
    rel_dir = Path(state_root) / 'releases' / repo.replace('/', '--') / f'baseline-{commit}'
    rel_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        'schema_version': 1,
        'kind': 'claudespace-baseline',
        'repo': repo,
        'commit': commit,
        'catalog_path': '.',
        'catalog_sha256': hashlib.sha256(catalog_bytes).hexdigest(),
        'validation': {'status': 'passed', 'level': 'structural', 'scope': 'catalog-schema'},
    }
    rec_path = rel_dir / f'{alias}.baseline.json'
    rec_path.write_text(json.dumps(rec, indent=2) + '\n', encoding='utf-8')
    if age_days > 0:
        ts = time.time() - age_days * 86400
        os.utime(rec_path, (ts, ts))
        os.utime(rel_dir, (ts, ts))
    return rel_dir, rec_path


class Phase1DSourcesGCTests(unittest.TestCase):
    def test_verify_disposable_checkout_positive_allowlist_blocks_all_dirty_variants(self):
        """Positive-allowlist gate must reject skip-worktree, equal-length+restored-mtime, assume-unchanged, local tag, ignored file, branch, stash, extra worktree."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            env = _git_env()

            # Baseline clean checkout passes and preserves .git/index bytes
            co_clean, c_clean = _make_clean_checkout(state, 'owner/clean', {'a.txt': 'hello world\n', '.gitignore': '*.local\n'})
            # Touch tracked file mtime without changing content, verify .git/index stays untouched!
            idx_path = co_clean / '.git' / 'index'
            idx_before = idx_path.read_bytes()
            os.utime(co_clean / 'a.txt', (time.time() + 100, time.time() + 100))
            verified = verify_disposable_checkout(co_clean, 'owner--clean', c_clean)
            self.assertEqual(verified['provenance'], 'managed_source_marker')
            self.assertEqual(idx_path.read_bytes(), idx_before)

            # 1) skip-worktree + local edit -> REJECTED
            co1, c1 = _make_clean_checkout(state, 'owner/t1', {'a.txt': 'hello world\n'})
            subprocess.run(['git', '-C', str(co1), 'update-index', '--skip-worktree', 'a.txt'], check=True)
            (co1 / 'a.txt').write_text('EDITED FILE\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co1, 'owner--t1', c1)

            # 2) Equal-length edit + restored mtime -> REJECTED (blob OID mismatch!)
            co2, c2 = _make_clean_checkout(state, 'owner/t2', {'a.txt': 'hello world\n'})
            st_orig = (co2 / 'a.txt').stat()
            (co2 / 'a.txt').write_text('HELLO WORLD\n', encoding='utf-8')
            os.utime(co2 / 'a.txt', ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co2, 'owner--t2', c2)

            # 3) assume-unchanged + local edit -> REJECTED
            co3, c3 = _make_clean_checkout(state, 'owner/t3', {'a.txt': 'hello world\n'})
            subprocess.run(['git', '-C', str(co3), 'update-index', '--assume-unchanged', 'a.txt'], check=True)
            (co3 / 'a.txt').write_text('changed\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co3, 'owner--t3', c3)

            # 4) Extra commit pinned ONLY by a local tag while HEAD is back at fixed commit -> REJECTED (for-each-ref non-empty)
            co4, c4 = _make_clean_checkout(state, 'owner/t4', {'a.txt': 'hello\n'})
            (co4 / 'extra.txt').write_text('work\n', encoding='utf-8')
            subprocess.run(['git', '-C', str(co4), 'add', 'extra.txt'], check=True, env=env)
            subprocess.run(['git', '-C', str(co4), 'commit', '--quiet', '-m', 'local work'], check=True, env=env)
            subprocess.run(['git', '-C', str(co4), 'tag', 'my-local-save'], check=True, env=env)
            subprocess.run(['git', '-C', str(co4), 'checkout', '--quiet', '--detach', c4], check=True, env=env)
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co4, 'owner--t4', c4)

            # 5) .gitignore matched file (notes.local) -> REJECTED
            co5, c5 = _make_clean_checkout(state, 'owner/t5', {'a.txt': 'hello\n', '.gitignore': '*.local\n'})
            (co5 / 'notes.local').write_text('secret local notes\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co5, 'owner--t5', c5)

            # 6) Local branch -> REJECTED
            co6, c6 = _make_clean_checkout(state, 'owner/t6', {'a.txt': 'hello\n'})
            subprocess.run(['git', '-C', str(co6), 'branch', 'wip'], check=True, env=env)
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co6, 'owner--t6', c6)

            # 7) Git stash -> REJECTED
            co7, c7 = _make_clean_checkout(state, 'owner/t7', {'a.txt': 'hello\n'})
            (co7 / 'a.txt').write_text('stashed\n', encoding='utf-8')
            subprocess.run(['git', '-C', str(co7), 'stash', 'push', '--quiet', '-m', 'save'], check=True, env=env)
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co7, 'owner--t7', c7)

            # 8) Linked extra worktree -> REJECTED
            co8, c8 = _make_clean_checkout(state, 'owner/t8', {'a.txt': 'hello\n'})
            wt_dir = Path(tmp) / 'extra-wt'
            subprocess.run(['git', '-C', str(co8), 'worktree', 'add', '--quiet', '--detach', str(wt_dir), c8], check=True, env=env)
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co8, 'owner--t8', c8)

            # 9) Tracked symlink inside clean upstream checkout IS allowed and verified against Git blob!
            co9, c9 = _make_clean_checkout(state, 'owner/t9', {'real.txt': 'body\n', 'link.txt': ('symlink', 'real.txt')})
            v9 = verify_disposable_checkout(co9, 'owner--t9', c9)
            self.assertTrue(v9['has_tracked_symlinks'])

    def test_tampered_or_missing_reachable_catalog_fails_closed(self):
        """Tampering workspace catalog.json to empty valid schema or removing checkout must Fail-Closed block sources GC."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()

            ext_co, ext_c = _make_clean_checkout(state, 'owner/ext-skill', {'pkg/SKILL.md': '# skill\n'})
            orphan_co, orphan_c = _make_clean_checkout(state, 'owner/orphan', {'README.md': 'old\n'})
            cat_text = _catalog_json('demo', external_sources=[('owner/ext-skill', ext_c)])
            cat_co, cat_c = _make_clean_checkout(state, 'owner/catalog', {'catalog.json': cat_text})

            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({
                'schema_version': 1,
                'catalogs': {'demo': {'repo': 'owner/catalog', 'commit': cat_c, 'path': '.'}},
            }), encoding='utf-8')

            # Healthy state: ext-skill is reachable via catalog.json expansion; ONLY orphan is disposable!
            plan_ok = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, config_dir=config_dir)
            self.assertTrue(plan_ok['ready'], plan_ok['blockers'])
            del_paths = {a['relative_path'] for a in plan_ok['gc']['actions']}
            self.assertEqual(del_paths, {f'sources/owner--orphan/{orphan_c}'})

            # Tamper workspace catalog.json to valid empty schema -> Git object check catches it & blocks ALL sources GC!
            (cat_co / 'catalog.json').write_text(
                json.dumps({'schema_version': 1, 'name': 'demo', 'resources': {}}) + '\n',
                encoding='utf-8',
            )
            plan_tampered = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, config_dir=config_dir)
            self.assertFalse(plan_tampered['ready'])
            self.assertEqual(plan_tampered['gc']['counts']['delete_sources'], 0)
            self.assertTrue(any(b['code'] == 'invalid_reachable_catalog' for b in plan_tampered['blockers']))

            # Remove required catalog checkout completely -> missing_required_catalog_checkout Fail-Closed blocker!
            shutil.rmtree(cat_co)
            plan_missing = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, config_dir=config_dir)
            self.assertFalse(plan_missing['ready'])
            self.assertEqual(plan_missing['gc']['counts']['delete_sources'], 0)
            self.assertTrue(any(b['code'] == 'missing_required_catalog_checkout' for b in plan_missing['blockers']))
            self.assertTrue(ext_co.is_dir())

    def test_preview_then_equal_length_restored_mtime_edit_triggers_plan_stale_and_zero_deletes(self):
        """Modifying disposable checkout with equal-length bytes + restored mtime after preview must trigger plan_stale."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')

            orphan_co, orphan_c = _make_clean_checkout(state, 'owner/orphan', {'data.txt': 'abcdefgh\n'})
            plan = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, config_dir=config_dir)
            self.assertTrue(plan['ready'])
            self.assertEqual(plan['gc']['counts']['delete_sources'], 1)

            # Equal-length overwrite + restore exact mtime_ns
            target_file = orphan_co / 'data.txt'
            st = target_file.stat()
            target_file.write_text('ABCDEFGH\n', encoding='utf-8')
            os.utime(target_file, ns=(st.st_atime_ns, st.st_mtime_ns))

            with self.assertRaises(PlanStale):
                execute_gc_plan(
                    state,
                    expect_plan_id=plan['plan_id'],
                    only=['sources'],
                    include_unreferenced_sources=True,
                    config_dir=config_dir,
                )
            self.assertTrue(orphan_co.is_dir())

    def test_releases_window_preview_lease_and_staging_cleanup_work_end_to_end(self):
        """Test release retention window, 24h preview lease protection, .fetch-* cleanup gated by active lease, and actual deletion."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')

            # Create 3 distinct release versions of owner/cat: v3 (newest), v2 (recent), v1 (40 days old -> beyond keep_releases=2 & 7d)
            cat_bytes = _catalog_json('demo').encode('utf-8')
            co3, c3 = _make_clean_checkout(state, 'owner/cat', {'catalog.json': cat_bytes, 'ver.txt': 'v3\n'})
            co2, c2 = _make_clean_checkout(state, 'owner/cat', {'catalog.json': cat_bytes, 'ver.txt': 'v2\n'})
            co1, c1 = _make_clean_checkout(state, 'owner/cat', {'catalog.json': cat_bytes, 'ver.txt': 'v1\n'})
            rel3, _ = _write_release_record(state, 'owner/cat', c3, 'demo', cat_bytes, age_days=1)
            rel2, _ = _write_release_record(state, 'owner/cat', c2, 'demo', cat_bytes, age_days=2)
            rel1, rec1 = _write_release_record(state, 'owner/cat', c1, 'demo', cat_bytes, age_days=40)

            # Also create an orphaned .fetch-abc staging directory created by prepare_git with exited owner
            staging = state / 'sources' / 'owner--cat' / '.fetch-old123'
            staging.mkdir(parents=True)
            write_staging_marker(staging, 'owner/cat', c1, owner=_exited_owner())
            (staging / 'tmp.txt').write_text('leftover', encoding='utf-8')

            # 1) While a 24h preview lease protects (owner/cat, c1) + rec1 -> v1 and rel1 are PROTECTED!
            _, lp = issue_preview_pin_lease(
                state, 'fetch-baseline', repos_commits=[('owner/cat', c1)], release_records=[rec1],
            )
            plan_leased = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, keep_releases=2, config_dir=config_dir)
            self.assertTrue(plan_leased['ready'], plan_leased['blockers'])
            rel_paths_leased = {a['relative_path'] for a in plan_leased['gc']['actions']}
            self.assertNotIn(f'sources/owner--cat/{c1}', rel_paths_leased)
            self.assertNotIn(f'releases/owner--cat/baseline-{c1}', rel_paths_leased)
            self.assertIn('sources/owner--cat/.fetch-old123', rel_paths_leased)
            lp.unlink()

            # 2) While an active-operation lease is alive -> .fetch-old123 is NOT deleted!
            with StorageLease(state, 'fetch-baseline') as active_lease:
                plan_active = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, keep_releases=2, config_dir=config_dir)
                self.assertTrue(plan_active['ready'])
                self.assertNotIn('sources/owner--cat/.fetch-old123', {a['relative_path'] for a in plan_active['gc']['actions']})

            # 3) After leases clear -> v1 checkout, rel1 release, and .fetch-old123 are all cleanly deleted; v2 & v3 remain!
            plan_del = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, keep_releases=2, config_dir=config_dir)
            self.assertTrue(plan_del['ready'], plan_del['blockers'])
            self.assertEqual(
                {a['relative_path'] for a in plan_del['gc']['actions']},
                {
                    f'sources/owner--cat/{c1}',
                    f'releases/owner--cat/baseline-{c1}',
                    'sources/owner--cat/.fetch-old123',
                },
            )
            exec_res = execute_gc_plan(
                state,
                expect_plan_id=plan_del['plan_id'],
                only=['sources'],
                include_unreferenced_sources=True,
                keep_releases=2,
                config_dir=config_dir,
            )
            self.assertFalse(co1.exists())
            self.assertFalse(rel1.exists())
            self.assertFalse(staging.exists())
            self.assertTrue(co2.is_dir() and rel2.is_dir())
            self.assertTrue(co3.is_dir() and rel3.is_dir())
            self.assertEqual(exec_res['gc']['executed']['deleted_sources'], 2)
            self.assertEqual(exec_res['gc']['executed']['deleted_releases'], 1)

    def test_unreadable_or_symlink_runs_dir_fails_closed_on_only_sources(self):
        """M3 Adversarial P0-1: chmod 000 or symlink .state/runs must block --only sources."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')
            co, _ = _make_clean_checkout(state, 'owner/orphan', {'a.txt': 'x\n'})
            runs_dir = state / 'runs'
            runs_dir.mkdir(parents=True)

            # 1) chmod 000 runs/
            os.chmod(runs_dir, 0o000)
            try:
                plan1 = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, config_dir=config_dir)
                self.assertFalse(plan1['ready'])
                self.assertEqual(plan1['gc']['counts']['delete_sources'], 0)
            finally:
                os.chmod(runs_dir, 0o700)

            # 2) symlink runs/
            runs_dir.rmdir()
            runs_dir.symlink_to(root)
            plan2 = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, config_dir=config_dir)
            self.assertFalse(plan2['ready'])
            self.assertEqual(plan2['gc']['counts']['delete_sources'], 0)
            self.assertTrue(co.is_dir())

    def test_resume_purge_blocks_staged_sources_and_releases_now_protected_by_catalog_or_lease(self):
        """M3 Adversarial P0-2: --only trash and default gc must check reachability & leases before purging staged sources/releases."""
        from claude_config.core.gc_trash import TrashTransaction, directory_content_sha256

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            cat_bytes = _catalog_json('demo').encode('utf-8')
            co, c1 = _make_clean_checkout(state, 'owner/cat', {'catalog.json': cat_bytes})
            rel_dir, rec_path = _write_release_record(state, 'owner/cat', c1, 'demo', cat_bytes, age_days=40)

            v = verify_disposable_checkout(co, 'owner--cat', c1)
            rel_fp, _, rel_sz = directory_content_sha256(rel_dir)
            tx = TrashTransaction(state, '9' * 64, [
                {'category': 'sources', 'path': str(co), 'relative_path': f'sources/owner--cat/{c1}', 'logical_bytes': v['logical_bytes'], 'fingerprint': v['fingerprint']},
                {'category': 'releases', 'path': str(rel_dir), 'relative_path': f'releases/owner--cat/baseline-{c1}', 'logical_bytes': rel_sz, 'fingerprint': rel_fp},
            ])
            tx.begin()
            tx.stage_entry(0)
            tx.stage_entry(1)
            m = json.loads(tx.manifest_path.read_bytes())
            m['owner'] = {'pid': 999999, 'start': 'Mon Jan  1 00:00:00 1990', 'host': current_owner()['host']}
            atomic_write(tx.manifest_path, (json.dumps(m, indent=2) + '\n').encode(), 0o600)

            # Now protect (owner/cat, c1) + rec_path with a 24h preview pin lease!
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')
            issue_preview_pin_lease(state, 'fetch-baseline', repos_commits=[('owner/cat', c1)], release_records=[rec_path])

            for kwargs in ({'only': ['trash']}, {}):
                plan = build_gc_plan(state, config_dir=config_dir, **kwargs)
                self.assertFalse(plan['ready'])
                self.assertEqual(plan['gc']['counts']['resume_purge'], 0)
                self.assertTrue(any(b['code'] == 'trash_entry_required_by_reachability' for b in plan['blockers']))
            self.assertTrue(tx.tx_dir.is_dir())

            # P1-A: external state without config_dir and with empty sources/releases must STILL block resume_purge!
            shutil.rmtree(state / 'sources')
            shutil.rmtree(state / 'releases')
            ext_state = root / 'ext-state'
            shutil.move(str(state), str(ext_state))
            # Rewrite original_path to ext_state so manifest validates cleanly
            m2 = json.loads((ext_state / '.gc-trash' / tx.tx_id / 'manifest.json').read_bytes())
            for e in m2['entries']:
                e['original_path'] = str(ext_state.resolve() / e['relative_path'])
            atomic_write(ext_state / '.gc-trash' / tx.tx_id / 'manifest.json', (json.dumps(m2, indent=2) + '\n').encode(), 0o600)
            plan_no_cfg = build_gc_plan(ext_state, only=['trash'])
            self.assertFalse(plan_no_cfg['ready'])
            self.assertEqual(plan_no_cfg['gc']['counts']['resume_purge'], 0)
            self.assertTrue(any(b['code'] == 'unreadable_reachability_blocks_trash_purge' for b in plan_no_cfg['blockers']))

    def test_machines_yaml_validation_double_dash_repo_slug_and_detached_reflog_or_extra_url_rejection(self):
        """M3 Adversarial P0-3, P1-1, P1-4: machines/*.yaml passes machine_id; my--org/my--repo release protected; detached reflog & extra origin URL rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            (config_dir / 'machines').mkdir(parents=True)
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')
            (config_dir / 'machines' / 'my-mac.yaml').write_text(yaml.safe_dump({
                'schema_version': 1,
                'machine_id': 'my-mac',
                'agents': {'claude-code': 'profiles/agents/claude-code/default.yaml'},
                'apps': {},
            }), encoding='utf-8')

            # Double-dash repo name referenced via managed/*.json must protect its release dir too (P1-1)
            cat_bytes = _catalog_json('demo').encode('utf-8')
            co_dd, c_dd = _make_clean_checkout(state, 'my--org/my--repo', {'catalog.json': cat_bytes})
            rel_dd, _ = _write_release_record(state, 'my--org/my--repo', c_dd, 'demo', cat_bytes, age_days=40)
            (state / 'managed').mkdir(parents=True)
            (state / 'managed' / 'claude-code.json').write_text(json.dumps({
                'schema_version': 1,
                'kind': 'profile-managed-state',
                'agent_type': 'claude-code',
                'native_path': '/tmp/settings.json',
                'profile': 'profiles/agents/claude-code/default.yaml',
                'managed': {'hint': str(co_dd)},
                'declared': {},
            }), encoding='utf-8')

            plan = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, keep_releases=0, config_dir=config_dir)
            self.assertTrue(plan['ready'], plan['blockers'])
            del_paths = {a['relative_path'] for a in plan['gc']['actions']}
            self.assertNotIn(f'releases/my--org--my--repo/baseline-{c_dd}', del_paths)
            self.assertNotIn(f'sources/my--org--my--repo/{c_dd}', del_paths)

            # P1-4a: Detached HEAD local commit preserved in reflog -> REJECTED
            env = _git_env()
            co_log, c_log = _make_clean_checkout(state, 'owner/reflog', {'a.txt': 'v1\n'})
            (co_log / 'a.txt').write_text('local commit\n', encoding='utf-8')
            subprocess.run(['git', '-C', str(co_log), 'add', 'a.txt'], check=True, env=env)
            subprocess.run(['git', '-C', str(co_log), 'commit', '--quiet', '-m', 'detached local'], check=True, env=env)
            subprocess.run(['git', '-C', str(co_log), 'checkout', '--quiet', '--detach', c_log], check=True, env=env)
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co_log, 'owner--reflog', c_log)

            # P1-4b: Extra origin URL -> REJECTED
            co_url, c_url = _make_clean_checkout(state, 'owner/multiurl', {'a.txt': 'v1\n'})
            subprocess.run(['git', '-C', str(co_url), 'remote', 'set-url', '--add', 'origin', 'https://github.com/evil/other.git'], check=True)
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co_url, 'owner--multiurl', c_url)

    def test_root7_skips_planned_ops_recognizes_custom_machine_backup_owner_and_uses_historical_catalog_roots(self):
        """M3 Adversarial P1-2 & P1-3: planned ops don't block; catalog-prepared-root custom filename & historical explicit catalog_roots work."""
        from test_gc_runs_phase1c import _make_run

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')

            # Historical catalog A lives at an explicit external path outside .state/sources/!
            ext_skill_co, ext_skill_c = _make_clean_checkout(state, 'owner/hist-ext', {'pkg/SKILL.md': '# s\n'})
            cat_text = _catalog_json('demo', external_sources=[('owner/hist-ext', ext_skill_c)])
            custom_cat_parent = root / 'custom-cat-root'
            co_in_state, cat_c = _make_clean_checkout(state, 'owner/hist-cat', {'catalog.json': cat_text})
            explicit_cat_dir = custom_cat_parent / 'demo-checkout'
            shutil.move(str(co_in_state), str(explicit_cat_dir))

            old_catalogs_bytes = yaml.safe_dump({
                'schema_version': 1,
                'catalogs': {'demo': {'repo': 'owner/hist-cat', 'commit': cat_c, 'path': '.'}},
            }).encode('utf-8')
            old_machine_bytes = yaml.safe_dump({
                'schema_version': 1,
                'machine_id': 'work-mac',
                'config_dir': str(config_dir),
                'catalog_roots': {'demo': str(explicit_cat_dir)},
                'agents': {},
                'apps': {},
                'bindings': {},
            }).encode('utf-8')

            # Retained run has: (a) planned op without backup (must NOT block!), (b) custom-named work-mac.yaml backup (owner='catalog-prepared-root'), (c) catalogs.yaml backup
            run_id = 'ab' * 16
            _make_run(
                state,
                run_id,
                status='applied',
                operations=[
                    {
                        'path': str(config_dir / 'catalogs.yaml'),
                        'owner': 'catalog-baseline-selection',
                        'status': 'applied',
                        'before': {'exists': True, 'sha256': hashlib.sha256(old_catalogs_bytes).hexdigest(), 'mode': 0o644},
                    },
                    {
                        'path': str(root / 'work-mac.yaml'),
                        'owner': 'catalog-prepared-root',
                        'status': 'applied',
                        'before': {'exists': True, 'sha256': hashlib.sha256(old_machine_bytes).hexdigest(), 'mode': 0o644},
                    },
                    {
                        'path': str(config_dir / 'local-pins.yaml'),
                        'owner': 'local-pins',
                        'status': 'planned',
                        'before': {'exists': True, 'sha256': '0' * 64, 'mode': 0o600},
                    },
                ],
                backups={
                    '0.before': old_catalogs_bytes,
                    '1.before': old_machine_bytes,
                },
            )

            # Orphan checkout should be disposable while hist-ext (discovered via explicit_cat_dir!) is PROTECTED!
            orphan_co, orphan_c = _make_clean_checkout(state, 'owner/orphan-x', {'x.txt': '1\n'})
            plan = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, config_dir=config_dir)
            self.assertTrue(plan['ready'], plan['blockers'])
            del_paths = {a['relative_path'] for a in plan['gc']['actions']}
            self.assertEqual(del_paths, {f'sources/owner--orphan-x/{orphan_c}'})
            self.assertNotIn(f'sources/owner--hist-ext/{ext_skill_c}', del_paths)

    def test_post_preview_git_hook_or_unknown_git_file_changes_plan_and_blocks_deletion(self):
        """9fc9dc3 Review Blocker 1: adding .git/hooks/pre-commit or unknown .git file invalidates plan and blocks deletion."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')

            co, commit = _make_clean_checkout(state, 'owner/example', {'a.txt': 'hello\n'})
            kw = dict(config_dir=config_dir, only=['sources'], include_unreferenced_sources=True)
            p1 = build_gc_plan(state, **kw)
            self.assertTrue(p1['ready'])
            self.assertEqual(p1['gc']['counts']['delete_sources'], 1)

            hook = co / '.git' / 'hooks' / 'pre-commit'
            hook.parent.mkdir(exist_ok=True)
            hook.write_text('#!/bin/sh\necho local hook\n', encoding='utf-8')
            hook.chmod(0o700)

            with self.assertRaises(ValueError):
                verify_disposable_checkout(co, 'owner--example', commit)

            p2 = build_gc_plan(state, **kw)
            self.assertNotEqual(p2['plan_id'], p1['plan_id'])
            self.assertEqual(p2['gc']['counts']['delete_sources'], 0)
            self.assertTrue(any(w['code'] == 'dirty_or_invalid_source_checkout' for w in p2['gc']['warnings']))

            with self.assertRaises(PlanStale):
                execute_gc_plan(state, expect_plan_id=p1['plan_id'], **kw)
            self.assertTrue(hook.is_file())

            # Remove hook and add an unknown top-level .git file -> also rejected!
            hook.unlink()
            extra_git_file = co / '.git' / 'local-notes.txt'
            extra_git_file.write_text('keep me\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co, 'owner--example', commit)

    def test_unknown_unproven_or_live_fetch_staging_directories_are_never_deleted(self):
        """9fc9dc3 Review Blocker 2: unproven .fetch-* dirs (no valid staging marker or live owner) are preserved with warning."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')

            # 1) User-created unproven directory matching .fetch-* prefix
            notes_dir = state / 'sources' / 'misc' / '.fetch-notes'
            notes_dir.mkdir(parents=True)
            (notes_dir / 'handwritten.txt').write_text('personal', encoding='utf-8')

            # 2) Valid staging marker but owner is CURRENT live process -> must NOT delete
            live_dir = state / 'sources' / 'owner--repo' / '.fetch-live'
            live_dir.mkdir(parents=True)
            write_staging_marker(live_dir, 'owner/repo', 'a' * 40, owner=current_owner())
            (live_dir / 'partial.txt').write_text('in-flight', encoding='utf-8')

            # 3) Staging marker whose repo does not match parent slug -> must NOT delete
            mismatch_dir = state / 'sources' / 'owner--repo' / '.fetch-mismatch'
            mismatch_dir.mkdir(parents=True)
            write_staging_marker(mismatch_dir, 'other/repo', 'b' * 40, owner=_exited_owner())

            kw = dict(config_dir=config_dir, only=['sources'], include_unreferenced_sources=True)
            plan = build_gc_plan(state, **kw)
            self.assertTrue(plan['ready'], plan['blockers'])
            self.assertEqual(plan['gc']['actions'], [])
            warn_codes = {w['code'] for w in plan['gc']['warnings']}
            self.assertIn('unknown_staging_directory', warn_codes)
            execute_gc_plan(state, expect_plan_id=plan['plan_id'], **kw)
            self.assertTrue((notes_dir / 'handwritten.txt').is_file())
            self.assertTrue((live_dir / 'partial.txt').is_file())
            self.assertTrue(mismatch_dir.is_dir())

    def test_managed_resource_catalog_commit_protects_old_catalog_and_external_sources_live_and_before(self):
        """9fc9dc3 Review Blocker 3: active managed/*.json (and retained .before backups) pin historical catalog_commit + externals."""
        import test_profile_manager as manager_fixtures
        from test_gc_runs_phase1c import _make_run

        # Case 1: Live managed/*.json references catalog A after config repo switches directly to B (no adopt .before)
        fixture = manager_fixtures.ManagerTests()
        fixture.setUp()
        try:
            fixture.native(value={'model': 'old'})
            s = fixture.state
            config = fixture.data
            ext_a, ext_commit = _make_clean_checkout(
                s, 'owner/ext-a', {'pkg/SKILL.md': '---\nname: skill-1\ndescription: Skill A\n---\n# Skill A\n'},
            )
            cat_a, ca_commit = _make_clean_checkout(
                s, 'owner/catalog', {'catalog.json': _catalog_json('demo', external_sources=[('owner/ext-a', ext_commit)])},
            )
            cat_b, cb_commit = _make_clean_checkout(
                s, 'owner/catalog', {'catalog.json': _catalog_json('demo')},
            )
            orphan, orphan_commit = _make_clean_checkout(s, 'owner/orphan-z', {'z.txt': 'orphan\n'})

            md = yaml.safe_load(fixture.machine_path.read_text(encoding='utf-8'))

            def switch_catalog(co, commit):
                (config / 'catalogs.yaml').write_text(yaml.safe_dump({
                    'schema_version': 1,
                    'catalogs': {'demo': {'repo': 'owner/catalog', 'commit': commit, 'path': '.'}},
                }), encoding='utf-8')
                md['catalog_roots'] = {'demo': str(co)}
                fixture.machine_path.write_text(yaml.safe_dump(md), encoding='utf-8')

            switch_catalog(cat_a, ca_commit)
            prof = config / md['agents']['claude-code']['profile']
            pd = yaml.safe_load(prof.read_text(encoding='utf-8'))
            pd.setdefault('resources', {}).setdefault('skills', {})['skill-1@demo'] = {}
            prof.write_text(yaml.safe_dump(pd), encoding='utf-8')

            with patch('claude_config.core.journal.current_owner', return_value=_exited_owner()):
                fixture.manager().plan().apply(s)

            # Switch directly to catalog B without adopt-baseline .before backup!
            switch_catalog(cat_b, cb_commit)

            kw = dict(only=['sources'], include_unreferenced_sources=True, config_dir=config, machine_path=fixture.machine_path)
            plan = build_gc_plan(s, **kw)
            self.assertTrue(plan['ready'], plan['blockers'])
            del_paths = {a['relative_path'] for a in plan['gc']['actions']}
            self.assertEqual(del_paths, {f'sources/owner--orphan-z/{orphan_commit}'})
            execute_gc_plan(s, expect_plan_id=plan['plan_id'], **kw)
            self.assertTrue(cat_a.is_dir())
            self.assertTrue(ext_a.is_dir())
            self.assertTrue(cat_b.is_dir())
            self.assertFalse(orphan.exists())

            # Case 2: Live managed/*.json now updated to B, while a retained run's .before backup still references catalog A!
            managed_path = next((s / 'managed').glob('*.json'))
            old_managed_bytes = managed_path.read_bytes()
            new_managed_doc = json.loads(old_managed_bytes)
            new_managed_doc['resources']['skill-1@demo']['catalog_commit'] = cb_commit
            managed_path.write_text(json.dumps(new_managed_doc, indent=2) + '\n', encoding='utf-8')

            # Replace runs with a single retained run whose .before backup is the old managed/*.json referencing catalog A
            shutil.rmtree(s / 'runs')
            _make_run(
                s,
                'bc' * 16,
                status='applied',
                operations=[{
                    'path': str(managed_path),
                    'owner': 'profile-managed-state',
                    'status': 'applied',
                    'before': {'exists': True, 'sha256': hashlib.sha256(old_managed_bytes).hexdigest(), 'mode': 0o600},
                }],
                backups={'0.before': old_managed_bytes},
            )
            orphan2, orphan2_commit = _make_clean_checkout(s, 'owner/orphan-z2', {'z.txt': 'orphan2\n'})
            plan_before = build_gc_plan(s, **kw)
            self.assertTrue(plan_before['ready'], plan_before['blockers'])
            del_paths_before = {a['relative_path'] for a in plan_before['gc']['actions']}
            self.assertEqual(del_paths_before, {f'sources/owner--orphan-z2/{orphan2_commit}'})
            execute_gc_plan(s, expect_plan_id=plan_before['plan_id'], **kw)
            self.assertTrue(cat_a.is_dir())
            self.assertTrue(ext_a.is_dir())
            self.assertTrue(cat_b.is_dir())
            self.assertFalse(orphan2.exists())

            # Case 3: Unmapped alias in managed/*.json -> Fail-Closed blocks sources GC and protects checkout!
            unmapped_doc = json.loads(managed_path.read_bytes())
            unmapped_doc['resources']['skill-1@removed-alias'] = {
                'alias': 'removed-alias',
                'catalog_commit': ca_commit,
                'active': True,
            }
            managed_path.write_text(json.dumps(unmapped_doc, indent=2) + '\n', encoding='utf-8')
            plan_unmapped = build_gc_plan(s, **kw)
            self.assertFalse(plan_unmapped['ready'])
            self.assertEqual(plan_unmapped['gc']['counts']['delete_sources'], 0)
            self.assertTrue(any(b['code'] == 'unresolved_managed_catalog_commit' for b in plan_unmapped['blockers']))
        finally:
            fixture.tearDown()

    def test_mid_execution_unreviewed_file_injected_into_staged_source_triggers_plan_stale(self):
        """9fc9dc3 Review Blocker 4 (race_sources): file injected into staged source dir before rmtree aborts with PlanStale."""
        from claude_config.core import gc_trash as gt

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')
            _make_clean_checkout(state, 'owner/abc', {'a.txt': 'a\n'})

            kw = dict(only=['sources'], include_unreferenced_sources=True, config_dir=config_dir)
            plan = build_gc_plan(state, **kw)
            self.assertTrue(plan['ready'])

            real_write = gt.atomic_write
            injected = []

            def mutate(where, content, *a, **kw_inner):
                real_write(where, content, *a, **kw_inner)
                if Path(where).name == 'manifest.json' and not injected:
                    manifest = json.loads(content)
                    row = manifest['entries'][0]
                    if row['state'] == 'staged':
                        extra = Path(where).parent / row['trash_name'] / 'added-after-preview'
                        extra.write_text('unreviewed', encoding='utf-8')
                        injected.append((extra, Path(where)))

            with patch.object(gt, 'atomic_write', mutate):
                with self.assertRaises(PlanStale):
                    execute_gc_plan(state, expect_plan_id=plan['plan_id'], **kw)

            self.assertEqual(len(injected), 1)
            extra_file, manifest_path = injected[0]
            self.assertTrue(extra_file.is_file())
            self.assertTrue(manifest_path.is_file())

    def test_git_objects_refs_alternates_dangling_and_custom_config_protected(self):
        """Independent Audit P0 + P1 + P2-3: .git/objects, .git/refs, alternates, dangling objects, custom .git/config, and deduplicated managed blockers."""
        from claude_config.core import gc_trash as gt

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')
            kw = dict(config_dir=config_dir, only=['sources'], include_unreferenced_sources=True)

            # 1) Post-preview file in .git/objects/ -> plan_id changes, PlanStale, file survives
            co1, c1 = _make_clean_checkout(state, 'owner/obj1', {'a.txt': 'hello\n'})
            p1 = build_gc_plan(state, **kw)
            self.assertEqual(p1['gc']['counts']['delete_sources'], 1)
            secret_obj = co1 / '.git' / 'objects' / 'my-secret-backup.txt'
            secret_obj.write_text('secret\n', encoding='utf-8')
            p1_after = build_gc_plan(state, **kw)
            self.assertNotEqual(p1_after['plan_id'], p1['plan_id'])
            self.assertEqual(p1_after['gc']['counts']['delete_sources'], 0)
            with self.assertRaises(PlanStale):
                execute_gc_plan(state, expect_plan_id=p1['plan_id'], **kw)
            self.assertTrue(secret_obj.is_file())
            shutil.rmtree(co1)

            # 2) Post-preview file in .git/refs/ -> plan_id changes, PlanStale, file survives
            co2, c2 = _make_clean_checkout(state, 'owner/ref2', {'a.txt': 'hello\n'})
            p2 = build_gc_plan(state, **kw)
            ref_secret = co2 / '.git' / 'refs' / 'user-notes.txt'
            ref_secret.write_text('notes\n', encoding='utf-8')
            p2_after = build_gc_plan(state, **kw)
            self.assertNotEqual(p2_after['plan_id'], p2['plan_id'])
            self.assertEqual(p2_after['gc']['counts']['delete_sources'], 0)
            with self.assertRaises(PlanStale):
                execute_gc_plan(state, expect_plan_id=p2['plan_id'], **kw)
            self.assertTrue(ref_secret.is_file())
            shutil.rmtree(co2)

            # 3) Mid-execution race injecting into .gc-trash/<tx>/<trash>/.git/objects/ -> PlanStale!
            co3, c3 = _make_clean_checkout(state, 'owner/raceobj', {'a.txt': 'hello\n'})
            p3 = build_gc_plan(state, **kw)
            real_write = gt.atomic_write
            injected = []

            def mutate_obj(where, content, *a, **kw_inner):
                real_write(where, content, *a, **kw_inner)
                if Path(where).name == 'manifest.json' and not injected:
                    manifest = json.loads(content)
                    row = manifest['entries'][0]
                    if row['state'] == 'staged':
                        extra = Path(where).parent / row['trash_name'] / '.git' / 'objects' / 'injected-in-trash.txt'
                        extra.write_text('injected', encoding='utf-8')
                        injected.append((extra, Path(where)))

            with patch.object(gt, 'atomic_write', mutate_obj):
                with self.assertRaises(PlanStale):
                    execute_gc_plan(state, expect_plan_id=p3['plan_id'], **kw)
            self.assertEqual(len(injected), 1)
            self.assertTrue(injected[0][0].is_file())
            self.assertTrue(injected[0][1].is_file())
            shutil.rmtree(state / '.gc-trash')

            # 4) .git/objects/info/alternates -> REJECTED
            co4, c4 = _make_clean_checkout(state, 'owner/alt4', {'a.txt': 'hello\n'})
            alt_file = co4 / '.git' / 'objects' / 'info' / 'alternates'
            alt_file.parent.mkdir(parents=True, exist_ok=True)
            alt_file.write_text('/tmp/other/objects\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co4, 'owner--alt4', c4)

            # 5) Dangling local Git object (git hash-object -w) -> REJECTED
            co5, c5 = _make_clean_checkout(state, 'owner/dang5', {'a.txt': 'hello\n'})
            subprocess.run(
                ['git', '-C', str(co5), 'hash-object', '-w', '--stdin'],
                input='local secret blob\n', text=True, check=True, capture_output=True,
            )
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co5, 'owner--dang5', c5)

            # 6) Custom .git/config keys (core.hooksPath / alias.*) -> REJECTED (P1)
            co6, c6 = _make_clean_checkout(state, 'owner/cfg6', {'a.txt': 'hello\n'})
            with (co6 / '.git' / 'config').open('a', encoding='utf-8') as fh:
                fh.write('\n[core]\n\thooksPath = /tmp/custom-hooks\n[alias]\n\tdeploy = !echo hi\n')
            with self.assertRaises(ValueError):
                verify_disposable_checkout(co6, 'owner--cfg6', c6)

            # 7) Corrupt managed/*.json emits single deduplicated blocker on --only sources (P2-3)
            (state / 'managed').mkdir(parents=True, exist_ok=True)
            (state / 'managed' / 'claude-code.json').write_text('{broken', encoding='utf-8')
            p_bad = build_gc_plan(state, **kw)
            self.assertFalse(p_bad['ready'])
            corrupt_blks = [b for b in p_bad['blockers'] if b['code'] == 'corrupt_managed_file']
            self.assertEqual(len(corrupt_blks), 1)


if __name__ == '__main__':
    unittest.main()
