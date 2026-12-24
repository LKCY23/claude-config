"""Phase 1D-1 (M2) tests: unified storage.lock, full-lifecycle leases, provenance marker, and custom state_dir."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from claude_config import data_cmd, plugin as plugin_cmd
from claude_config.core.data_repo import publish_repo, pull_repo
from claude_config.core.journal import current_owner
from claude_config.core.source_transport import prepare_git
from claude_config.core.storage_locks import (
    DEFAULT_PREVIEW_LEASE_HOURS,
    StorageLease,
    inspect_leases,
    issue_preview_pin_lease,
    read_source_marker,
    revoke_preview_pin_leases,
    storage_lock,
    write_source_marker,
)
import test_baseline_fetch as baseline_fixtures
import test_data_repo as data_fixtures
import test_plugin_management as plugin_fixtures


def _exited_owner():
    owner = current_owner()
    return {'pid': 999999, 'start': 'Mon Jan  1 00:00:00 1990', 'host': owner['host']}


def _python_exe():
    return os.path.abspath(sys.executable)


def _src_env():
    env = dict(os.environ)
    repo_root = Path(__file__).resolve().parents[1]
    env['PYTHONPATH'] = f"{repo_root / 'src'}:{repo_root / 'tests'}"
    return env


def _stop_proc(proc, *, kill=False):
    if kill:
        proc.kill()
    else:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


class StorageLocksPhase1DTests(unittest.TestCase):
    def test_storage_lock_sh_concurrent_and_ex_mutually_exclusive_across_processes(self):
        """LOCK_SH allows concurrent holders; LOCK_EX strictly excludes LOCK_SH across processes."""
        with tempfile.TemporaryDirectory() as tmp:
            custom_state = Path(tmp) / 'custom-state-dir'
            holder_code = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from claude_config.core.storage_locks import storage_lock\n"
                "with storage_lock(Path(sys.argv[1]), exclusive=False):\n"
                "    print('LOCKED_SH', flush=True)\n"
                "    time.sleep(5)\n"
            )
            proc = subprocess.Popen(
                [_python_exe(), '-c', holder_code, str(custom_state)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_src_env(),
            )
            try:
                line = proc.stdout.readline().strip()
                self.assertEqual(line, 'LOCKED_SH')
                with storage_lock(custom_state, exclusive=False, nonblocking=True):
                    pass
                with self.assertRaises(BlockingIOError):
                    with storage_lock(custom_state, exclusive=True, nonblocking=True):
                        pass
            finally:
                _stop_proc(proc)

            ex_code = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from claude_config.core.storage_locks import storage_lock\n"
                "with storage_lock(Path(sys.argv[1]), exclusive=True):\n"
                "    print('LOCKED_EX', flush=True)\n"
                "    time.sleep(5)\n"
            )
            proc2 = subprocess.Popen(
                [_python_exe(), '-c', ex_code, str(custom_state)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_src_env(),
            )
            try:
                line = proc2.stdout.readline().strip()
                self.assertEqual(line, 'LOCKED_EX')
                with self.assertRaises(BlockingIOError):
                    with storage_lock(custom_state, exclusive=False, nonblocking=True):
                        pass
            finally:
                _stop_proc(proc2)

    def test_active_operation_lease_tracks_live_process_and_preview_pin_ttl_and_revocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            commit_a = 'a' * 40
            commit_b = 'b' * 40

            code = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from claude_config.core.storage_locks import StorageLease\n"
                "with StorageLease(Path(sys.argv[1]), 'fetch-baseline') as lease:\n"
                "    lease.add_commit('owner/repo', sys.argv[2])\n"
                "    print(lease.lease_id, flush=True)\n"
                "    time.sleep(5)\n"
            )
            proc = subprocess.Popen(
                [_python_exe(), '-c', code, str(state), commit_a],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_src_env(),
            )
            try:
                lease_id = proc.stdout.readline().strip()
                self.assertEqual(len(lease_id), 32)
                insp = inspect_leases(state)
                self.assertEqual(insp['blockers'], [])
                self.assertIn(('owner/repo', commit_a), insp['protected_commits'])
                self.assertEqual(len(insp['active_leases']), 1)
                self.assertEqual(insp['active_leases'][0]['process'], 'active')
            finally:
                _stop_proc(proc, kill=True)

            # After SIGKILL, lease file remains on disk, owner_status is 'exited' -> expired, no longer active
            insp_after = inspect_leases(state)
            self.assertEqual(insp_after['blockers'], [])
            self.assertNotIn(('owner/repo', commit_a), insp_after['protected_commits'])
            self.assertEqual(len(insp_after['expired_leases']), 1)

            # Staged preview pin protects for 24h and expires after 25h; revocation removes it
            _, lpath = issue_preview_pin_lease(
                state,
                'plugin-install',
                repos_commits=[('Owner/Plugin', commit_b)],
                hours=DEFAULT_PREVIEW_LEASE_HOURS,
            )
            self.assertTrue(lpath.is_file())
            insp_now = inspect_leases(state)
            self.assertIn(('owner/plugin', commit_b), insp_now['protected_commits'])
            self.assertEqual(len(insp_now['preview_leases']), 1)

            future = datetime.now(timezone.utc) + timedelta(hours=25)
            insp_future = inspect_leases(state, now=future)
            self.assertNotIn(('owner/plugin', commit_b), insp_future['protected_commits'])

            removed = revoke_preview_pin_leases(state, repos_commits=[('owner/plugin', commit_b)])
            self.assertEqual(removed, 1)
            self.assertFalse(lpath.exists())

    def test_corrupt_and_symlink_leases_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            leases_dir = state / 'locks' / 'leases'
            leases_dir.mkdir(parents=True)

            bad_json = leases_dir / ('1' * 32 + '.json')
            bad_json.write_text('{broken', encoding='utf-8')
            insp1 = inspect_leases(state)
            self.assertTrue(any(b['code'] == 'corrupt_storage_lease' for b in insp1['blockers']))
            bad_json.unlink()

            bool_sv = leases_dir / ('2' * 32 + '.json')
            bool_sv.write_text(json.dumps({
                'schema_version': True,
                'kind': 'active-operation',
                'lease_id': '2' * 32,
                'operation': 'fetch-baseline',
                'created_at': datetime.now(timezone.utc).isoformat(),
                'owner': _exited_owner(),
                'repos_commits': [],
            }), encoding='utf-8')
            insp2 = inspect_leases(state)
            self.assertTrue(any(b['code'] == 'corrupt_storage_lease' for b in insp2['blockers']))
            bool_sv.unlink()

            # 9fc9dc3 Review Regression 5 (leases): unhashable kind=[] must produce structured blocker and never raise TypeError
            list_kind = leases_dir / ('4' * 32 + '.json')
            list_kind.write_text(json.dumps({
                'schema_version': 1,
                'kind': [],
                'lease_id': '4' * 32,
                'operation': 'fetch-baseline',
                'created_at': datetime.now(timezone.utc).isoformat(),
                'owner': _exited_owner(),
                'repos_commits': [],
            }), encoding='utf-8')
            insp_kind = inspect_leases(state)
            self.assertTrue(any(b['code'] == 'corrupt_storage_lease' for b in insp_kind['blockers']))
            self.assertEqual(revoke_preview_pin_leases(state, repos_commits=[('a/b', 'c' * 40)]), 0)
            list_kind.unlink()

            # Independent Audit P2-1: NUL byte in lease path list must produce structured blocker, never crash
            nul_lease = leases_dir / ('5' * 32 + '.json')
            nul_lease.write_text(json.dumps({
                'schema_version': 1,
                'kind': 'active-operation',
                'lease_id': '5' * 32,
                'operation': 'fetch-baseline',
                'created_at': datetime.now(timezone.utc).isoformat(),
                'owner': _exited_owner(),
                'repos_commits': [],
                'staging_dirs': ['/tmp/foo\x00bar'],
            }), encoding='utf-8')
            insp_nul = inspect_leases(state)
            self.assertTrue(any(b['code'] == 'corrupt_storage_lease' for b in insp_nul['blockers']))
            nul_lease.unlink()

            target = Path(tmp) / 'external.json'
            target.write_text('{}', encoding='utf-8')
            sym_lease = leases_dir / ('3' * 32 + '.json')
            sym_lease.symlink_to(target)
            insp3 = inspect_leases(state)
            self.assertTrue(any(b['code'] == 'corrupt_storage_lease' for b in insp3['blockers']))
            revoke_preview_pin_leases(state, repos_commits=[('a/b', 'c' * 40)])
            self.assertTrue(sym_lease.is_symlink())
            sym_lease.unlink()

            leases_dir.rmdir()
            leases_dir.symlink_to(Path(tmp))
            insp4 = inspect_leases(state)
            self.assertTrue(any(b['code'] == 'symlink_leases_dir' for b in insp4['blockers']))

    def test_prepare_git_writes_provenance_marker_and_keeps_git_status_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = root / 'upstream'
            upstream.mkdir()
            env = {
                **os.environ,
                'GIT_AUTHOR_NAME': 'Test',
                'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test',
                'GIT_COMMITTER_EMAIL': 'test@example.com',
            }
            subprocess.run(['git', 'init', '--quiet', str(upstream)], check=True, env=env)
            (upstream / 'README.md').write_text('hello\n', encoding='utf-8')
            subprocess.run(['git', '-C', str(upstream), 'add', 'README.md'], check=True, env=env)
            subprocess.run(['git', '-C', str(upstream), 'commit', '--quiet', '-m', 'init'], check=True, env=env)
            commit = subprocess.run(
                ['git', '-C', str(upstream), 'rev-parse', 'HEAD'],
                check=True, capture_output=True, text=True,
            ).stdout.strip()

            state = root / '.state'
            checkout = state / 'sources' / 'owner--repo' / commit

            def clean_runner(args, *, extra_env=None):
                stage_dir = args[args.index('-C') + 1] if '-C' in args else None
                fixed = []
                for tok in args:
                    if tok == 'protocol.file.allow=never':
                        fixed.append('protocol.file.allow=always')
                    elif tok == 'credential.helper=!gh auth git-credential':
                        fixed.append('credential.helper=')
                    else:
                        fixed.append(tok)
                if 'fetch' in fixed and stage_dir:
                    subprocess.run(['git', '-C', stage_dir, 'remote', 'set-url', 'origin', str(upstream)], check=True)
                    res = subprocess.run(fixed, capture_output=True, check=True)
                    subprocess.run(['git', '-C', stage_dir, 'remote', 'set-url', 'origin', 'https://github.com/owner/repo.git'], check=True)
                    return res.stdout
                return subprocess.run(fixed, capture_output=True, check=True).stdout

            with StorageLease(state, 'test-prepare') as lease:
                created = prepare_git(checkout, 'owner/repo', commit, runner=clean_runner, state_root=state, lease=lease)
                self.assertTrue(created)
                insp = inspect_leases(state)
                self.assertIn(('owner/repo', commit), insp['protected_commits'])
                self.assertEqual(len(insp['active_leases']), 1)

            marker = read_source_marker(checkout)
            self.assertIsNotNone(marker)
            self.assertEqual(marker['repo'], 'owner/repo')
            self.assertEqual(marker['commit'], commit)

            st = subprocess.run(
                ['git', '--no-optional-locks', '-C', str(checkout), 'status', '--porcelain', '--untracked-files=all', '--ignored'],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(st.stdout.strip(), '')

    def test_fetch_baseline_reusing_old_release_record_still_issues_24h_preview_pin_lease(self):
        """Re-running fetch-baseline on a 40-day-old existing release record must issue a 24h preview pin lease."""
        fixture = baseline_fixtures.FetchTests()
        fixture.setUp()
        try:
            fixture.prepare()
            res1 = fixture.fetched()
            self.assertTrue(res1['ready'])
            record_path = Path(res1['prepared']['release_record'])
            self.assertTrue(record_path.is_file())

            # Age release record to 40 days ago and clear prior leases
            old_ts = time.time() - 40 * 86400
            os.utime(record_path, (old_ts, old_ts))
            leases_dir = fixture.state / 'locks' / 'leases'
            for f in list(leases_dir.glob('*.json')):
                f.unlink()

            # Re-fetch the same 40-day-old release -> must issue a fresh 24h staged-preview-pin lease!
            res2 = fixture.fetched()
            self.assertTrue(res2['ready'])
            insp = inspect_leases(fixture.state)
            self.assertEqual(insp['blockers'], [])
            self.assertEqual(len(insp['preview_leases']), 1)
            self.assertIn(('owner/catalog', fixture.commit), insp['protected_commits'])
            self.assertIn(str(record_path.resolve()), insp['protected_release_records'])
        finally:
            fixture.doCleanups()
            fixture.tearDown()

    def test_plugin_preview_issues_grace_lease_and_write_revokes_it(self):
        """plugin install preview issues a 24h staged-preview-pin lease; --write revokes it after applying."""
        fixture = plugin_fixtures.PluginManagementTests()
        fixture.setUp()
        try:
            fixture.profile['resources']['plugins'].clear()
            fixture.save_profile()
            factory = lambda path, agent: fixture.manager()

            # Preview (no --write): must leave a 24h staged-preview-pin lease protecting the fetched plugin commit
            out_prev = io.StringIO()
            with patch('claude_config.plugin.ProfileManager', side_effect=factory), \
                 patch('claude_config.fetch_baseline.prepare_git', side_effect=fixture.fetch), \
                 redirect_stdout(out_prev):
                code_prev = plugin_cmd.main(['install', 'tiny', '--agent', 'claude-code', '--format', 'json'])
            self.assertEqual(code_prev, 0, out_prev.getvalue())
            rep_prev = json.loads(out_prev.getvalue())
            self.assertTrue(rep_prev['preview_only'])
            insp_prev = inspect_leases(fixture.state)
            self.assertEqual(insp_prev['blockers'], [])
            self.assertEqual(len(insp_prev['preview_leases']), 1)
            self.assertTrue(any(commit == fixture.commit for _, commit in insp_prev['protected_commits']))

            # Execute (--write): applies plugin lock and revokes preview pin lease
            out_write = io.StringIO()
            with patch('claude_config.plugin.ProfileManager', side_effect=factory), \
                 patch('claude_config.fetch_baseline.prepare_git', side_effect=fixture.fetch), \
                 redirect_stdout(out_write):
                code_write = plugin_cmd.main(['install', 'tiny', '--agent', 'claude-code', '--write', '--format', 'json'])
            self.assertEqual(code_write, 0, out_write.getvalue())
            rep_write = json.loads(out_write.getvalue())
            self.assertFalse(rep_write['preview_only'])
            insp_after = inspect_leases(fixture.state)
            self.assertEqual(insp_after['blockers'], [])
            self.assertEqual(insp_after['preview_leases'], [])
            self.assertEqual(insp_after['active_leases'], [])
        finally:
            fixture.doCleanups()
            fixture.tearDown()

    def test_data_cmd_pull_and_publish_coordinate_via_custom_runtime_state_dir(self):
        """data_cmd pull & publish must honor custom runtime.state_dir/locks/storage.lock across processes."""
        helper = data_fixtures.DataRepoTests()
        fixture, _, peer = helper._setup_git_data()
        try:
            custom_state = fixture.root / 'custom-state-dir'
            # Configure custom runtime.state_dir in machine.yaml
            machine_doc = yaml.safe_load(fixture.machine_path.read_text(encoding='utf-8'))
            machine_doc.setdefault('runtime', {})['state_dir'] = str(custom_state)
            fixture.machine_path.write_text(yaml.safe_dump(machine_doc, sort_keys=False), encoding='utf-8')

            # Push a remote update via peer so `data pull` actually executes git pull --ff-only
            (peer / 'profiles/agents/codex/peer_note.yaml').write_text(
                'schema_version: 1\nagent_type: codex\nsettings:\n  model: peer\n',
                encoding='utf-8',
            )
            subprocess.run(['git', '-C', str(peer), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(peer), 'commit', '-qm', 'peer profile'], check=True)
            subprocess.run(['git', '-C', str(peer), 'push', '-q', 'origin', 'master'], check=True)

            lock_code = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from claude_config.core.storage_locks import storage_lock\n"
                "with storage_lock(Path(sys.argv[1]), exclusive=True):\n"
                "    print('EX_HELD', flush=True)\n"
                "    time.sleep(0.5)\n"
            )
            proc = subprocess.Popen(
                [_python_exe(), '-c', lock_code, str(custom_state)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_src_env(),
            )
            try:
                self.assertEqual(proc.stdout.readline().strip(), 'EX_HELD')
                t0 = time.monotonic()
                out_pull = io.StringIO()
                with redirect_stdout(out_pull):
                    code_pull = data_cmd.main(['pull', '--machine', str(fixture.machine_path), '--format', 'json'])
                elapsed_pull = time.monotonic() - t0
            finally:
                proc.wait(timeout=5)
                proc.stdout.close()
                proc.stderr.close()
            self.assertEqual(code_pull, 0, out_pull.getvalue())
            self.assertTrue(json.loads(out_pull.getvalue())['pulled'])
            self.assertGreaterEqual(elapsed_pull, 0.35, 'data pull did not wait on custom runtime.state_dir storage.lock')
            self.assertTrue((custom_state / 'locks' / 'storage.lock').is_file())
            self.assertFalse((fixture.data / '.state' / 'locks' / 'storage.lock').exists())

            # Now modify a valid profile and verify `data publish --write` also waits on custom_state storage.lock
            (fixture.data / 'profiles/agents/codex/local_edit.yaml').write_text(
                'schema_version: 1\nagent_type: codex\nsettings:\n  model: local-edit\n',
                encoding='utf-8',
            )
            proc2 = subprocess.Popen(
                [_python_exe(), '-c', lock_code, str(custom_state)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_src_env(),
            )
            try:
                self.assertEqual(proc2.stdout.readline().strip(), 'EX_HELD')
                t0 = time.monotonic()
                out_pub = io.StringIO()
                with redirect_stdout(out_pub):
                    code_pub = data_cmd.main([
                        'publish', '--machine', str(fixture.machine_path),
                        '--message', 'test custom state lock', '--no-fetch', '--write', '--format', 'json',
                    ])
                elapsed_pub = time.monotonic() - t0
            finally:
                proc2.wait(timeout=5)
                proc2.stdout.close()
                proc2.stderr.close()
            self.assertEqual(code_pub, 0, out_pub.getvalue())
            self.assertTrue(json.loads(out_pub.getvalue())['ready'])
            self.assertGreaterEqual(elapsed_pub, 0.35, 'data publish did not wait on custom runtime.state_dir storage.lock')
        finally:
            helper.doCleanups()

    def test_inspect_leases_fail_closed_on_unreadable_locks_non_dir_and_symlink_state_root(self):
        """M2 Adversarial P0-1: chmod 000 locks/, regular file locks, and symlink state_root must all block."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / '.state'
            issue_preview_pin_lease(state, 'fetch-baseline', repos_commits=[('owner/repo', 'a' * 40)])
            locks_dir = state / 'locks'
            os.chmod(locks_dir, 0o000)
            try:
                insp = inspect_leases(state)
                self.assertTrue(insp['blockers'])
            finally:
                os.chmod(locks_dir, 0o700)

            state_file_locks = root / 'state-file-locks'
            state_file_locks.mkdir()
            (state_file_locks / 'locks').write_text('not a dir', encoding='utf-8')
            insp_f = inspect_leases(state_file_locks)
            self.assertTrue(any(b['code'] == 'corrupt_locks_dir' for b in insp_f['blockers']))

            sym_state = root / 'sym-state'
            sym_state.symlink_to(state)
            insp_s = inspect_leases(sym_state)
            self.assertTrue(any(b['code'] == 'symlink_state_root' for b in insp_s['blockers']))

    def test_source_marker_rejects_symlink_git_and_invalid_types(self):
        """M2 Adversarial P0-2: symlink .git / checkout_dir and non-string created_at/transport raise ValueError."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legit = root / 'legit'
            (legit / '.git').mkdir(parents=True)
            write_source_marker(legit, 'owner/repo', 'a' * 40, transport='gh-https')

            evil = root / 'evil'
            evil.mkdir()
            (evil / '.git').symlink_to(legit / '.git')
            with self.assertRaises(ValueError):
                read_source_marker(evil)

            sym_co = root / 'sym-co'
            sym_co.symlink_to(legit)
            with self.assertRaises(ValueError):
                read_source_marker(sym_co)

            with self.assertRaises(ValueError):
                write_source_marker(legit, 'not a repo!!', 'bad-sha', transport=12345)

            bad = root / 'bad'
            (bad / '.git').mkdir(parents=True)
            (bad / '.git' / 'claude-config-source.json').write_text(json.dumps({
                'schema_version': 1,
                'kind': 'claude-config-prepared-source',
                'repo': 'owner/repo',
                'commit': 'a' * 40,
                'transport': 'gh-https',
                'created_at': 12345,
            }), encoding='utf-8')
            with self.assertRaises(ValueError):
                read_source_marker(bad)

    def test_revoke_preview_pin_leases_uses_strict_and_semantics_and_operation_filter(self):
        """M2 Adversarial P0-3: revocation must require ALL protected commits and release records to be covered."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            c1, c2 = '1' * 40, '2' * 40
            rec1 = state / 'releases' / 'owner--cat' / f'baseline-{c1}' / 'a.baseline.json'
            rec2 = state / 'releases' / 'owner--cat' / f'baseline-{c1}' / 'b.baseline.json'
            _, lp = issue_preview_pin_lease(
                state,
                'fetch-baseline',
                repos_commits=[('owner/cat', c1), ('owner/ext', c2)],
                release_records=[rec1, rec2],
            )
            # Partial commits only -> MUST NOT revoke
            self.assertEqual(revoke_preview_pin_leases(state, repos_commits=[('owner/cat', c1)]), 0)
            self.assertTrue(lp.is_file())
            # Commits match but release_records missing -> MUST NOT revoke
            self.assertEqual(revoke_preview_pin_leases(state, repos_commits=[('owner/cat', c1), ('owner/ext', c2)]), 0)
            self.assertTrue(lp.is_file())
            # Wrong operation filter -> MUST NOT revoke
            self.assertEqual(
                revoke_preview_pin_leases(
                    state,
                    operations=('plugin-install', 'plugin-upgrade'),
                    repos_commits=[('owner/cat', c1), ('owner/ext', c2)],
                    release_records=[rec1, rec2],
                ),
                0,
            )
            self.assertTrue(lp.is_file())
            # Exact full coverage + matching operation -> revoked!
            self.assertEqual(
                revoke_preview_pin_leases(
                    state,
                    operation='fetch-baseline',
                    repos_commits=[('owner/cat', c1), ('owner/ext', c2)],
                    release_records=[rec1, rec2],
                ),
                1,
            )
            self.assertFalse(lp.exists())

    def test_storage_lock_rejects_symlink_ancestor_and_convert_failure_does_not_leak_lease(self):
        """M2 Adversarial P1-5: symlink ancestor rejected; failed convert_to_preview_pin still releases lease on exit."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / 'real'
            real_dir.mkdir()
            sym_anc = root / 'sym-anc'
            sym_anc.symlink_to(real_dir)
            with self.assertRaises(ValueError):
                with storage_lock(sym_anc / 'nested-state', exclusive=False):
                    pass

            state = root / '.state'
            leaked_path = None
            with StorageLease(state, 'test-op') as lease:
                leaked_path = lease.path
                self.assertTrue(leaked_path.is_file())
                with self.assertRaises(ValueError):
                    lease.convert_to_preview_pin(hours=True)
                with patch.object(lease, '_persist', side_effect=OSError('disk full')):
                    try:
                        lease.convert_to_preview_pin(hours=24)
                    except OSError:
                        pass
            self.assertFalse(leaked_path.exists())

    def test_prepare_git_concurrent_publish_race_succeeds_cleanly(self):
        """M2 Adversarial P1-4: two concurrent prepare_git calls for the same commit must both succeed without ENOTEMPTY."""
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = root / 'upstream'
            upstream.mkdir()
            env = {
                **os.environ,
                'GIT_AUTHOR_NAME': 'Test',
                'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test',
                'GIT_COMMITTER_EMAIL': 'test@example.com',
            }
            subprocess.run(['git', 'init', '--quiet', str(upstream)], check=True, env=env)
            (upstream / 'README.md').write_text('race\n', encoding='utf-8')
            subprocess.run(['git', '-C', str(upstream), 'add', 'README.md'], check=True, env=env)
            subprocess.run(['git', '-C', str(upstream), 'commit', '--quiet', '-m', 'init'], check=True, env=env)
            commit = subprocess.run(
                ['git', '-C', str(upstream), 'rev-parse', 'HEAD'],
                check=True, capture_output=True, text=True,
            ).stdout.strip()

            state = root / '.state'
            checkout = state / 'sources' / 'owner--repo' / commit
            barrier = threading.Barrier(2)

            def racing_runner(args, *, extra_env=None):
                stage_dir = args[args.index('-C') + 1] if '-C' in args else None
                fixed = [
                    'protocol.file.allow=always' if tok == 'protocol.file.allow=never'
                    else 'credential.helper=' if tok == 'credential.helper=!gh auth git-credential'
                    else tok
                    for tok in args
                ]
                if 'fetch' in fixed and stage_dir:
                    subprocess.run(['git', '-C', stage_dir, 'remote', 'set-url', 'origin', str(upstream)], check=True)
                    res = subprocess.run(fixed, capture_output=True, check=True)
                    subprocess.run(['git', '-C', stage_dir, 'remote', 'set-url', 'origin', 'https://github.com/owner/repo.git'], check=True)
                    return res.stdout
                res = subprocess.run(fixed, capture_output=True, check=True)
                if 'checkout' in fixed:
                    barrier.wait(timeout=5)
                return res.stdout

            outcomes = []

            def worker():
                try:
                    outcomes.append(('ok', prepare_git(checkout, 'owner/repo', commit, runner=racing_runner, state_root=state)))
                except Exception as exc:
                    outcomes.append(('err', repr(exc)))

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start(); t2.start()
            t1.join(timeout=15); t2.join(timeout=15)
            self.assertEqual(len(outcomes), 2)
            self.assertTrue(all(tag == 'ok' for tag, _ in outcomes), outcomes)
            self.assertEqual(sorted(val for _, val in outcomes), [False, True])


if __name__ == '__main__':
    unittest.main()
