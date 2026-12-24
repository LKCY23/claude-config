"""Stage A (v0.13.1) tests: strict Bud1 .DS_Store compatibility and Fail-Closed batched gc --only baselines."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from claude_config import cli as cli_entry
from claude_config.core.gc_plan import build_gc_plan, execute_gc_plan
from claude_config.core.gc_reachability import verify_disposable_checkout
from claude_config.core.gc_trash import (
    TrashTransaction,
    directory_content_sha256,
    inspect_trash_transactions,
    is_macos_finder_ds_store,
)
from claude_config.core.journal import current_owner
from claude_config.core.reporting import build_report, encode_json, render_text, save_report
from claude_config.core.storage_locks import inspect_leases, issue_preview_pin_lease
from claude_config.core.transaction import PlanStale, atomic_write

from test_gc_runs_phase1c import _exited_owner, _make_old_report, _make_run
from test_gc_sources_phase1d import _catalog_json, _make_clean_checkout, _write_release_record


def _valid_ds_store_bytes(*, total_size=4096, offset=2048, alloc_size=2040):
    assert 4 + offset + alloc_size <= total_size
    buf = bytearray(total_size)
    buf[0:8] = b'\x00\x00\x00\x01Bud1'
    struct.pack_into('>III', buf, 8, offset, alloc_size, offset)
    return bytes(buf)


def _write_valid_ds_store(directory, **kwargs):
    p = Path(directory) / '.DS_Store'
    p.write_bytes(_valid_ds_store_bytes(**kwargs))
    return p


def _write_baseline_bin(state_root, payload: bytes):
    bdir = Path(state_root) / 'resource-baselines'
    bdir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(payload).hexdigest()
    p = bdir / f'{digest}.bin'
    p.write_bytes(payload)
    return p, digest


def _managed_doc_with_baselines(state_root, shas):
    bdir = Path(state_root) / 'resource-baselines'
    files = {}
    review_files = {}
    for idx, sha in enumerate(shas):
        target = f'/tmp/fake-skill/file-{idx}.txt'
        files[target] = {'exists': True, 'sha256': sha, 'mode': 0o600}
        review_files[target] = str(bdir / f'{sha}.bin')
    return {
        'schema_version': 1,
        'kind': 'profile-managed-state',
        'agent_type': 'claude-code',
        'native_path': '/tmp/settings.json',
        'profile': 'profiles/agents/claude-code/default.yaml',
        'managed': {},
        'declared': {},
        'resources': {
            'demo-skill@demo': {
                'group': 'skills',
                'kind': 'skill',
                'active': True,
                'catalog_commit': 'a' * 40,
                'source_fingerprint': 'b' * 64,
                'rendered_fingerprint': 'c' * 64,
                'cache': '/tmp/fake-skill',
                'files': files,
                'native': {'review': {'files': review_files}},
            }
        },
    }


class StageADsStoreTests(unittest.TestCase):
    def test_is_macos_finder_ds_store_validates_magic_header_size_and_file_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Valid standard 4 KiB and large 300 KiB Finder .DS_Store
            p_ok = _write_valid_ds_store(root, total_size=4096, offset=2048, alloc_size=2040)
            self.assertTrue(is_macos_finder_ds_store(p_ok))
            p_ok.write_bytes(_valid_ds_store_bytes(total_size=300 * 1024, offset=4096, alloc_size=4096))
            self.assertTrue(is_macos_finder_ds_store(p_ok))

            # 2) Wrong filename rejected
            other = root / 'not-ds-store'
            other.write_bytes(_valid_ds_store_bytes())
            self.assertFalse(is_macos_finder_ds_store(other))

            # 3) Symlink to valid .DS_Store rejected
            sub = root / 'sym-dir'
            sub.mkdir()
            sym = sub / '.DS_Store'
            sym.symlink_to(p_ok)
            self.assertFalse(is_macos_finder_ds_store(sym))

            # 4) Directory named .DS_Store rejected
            dsub = root / 'dir-case'
            (dsub / '.DS_Store').mkdir(parents=True)
            self.assertFalse(is_macos_finder_ds_store(dsub / '.DS_Store'))

            # 5) Plain text, too small (<36B), too large (>4MiB), offset1!=offset2, offset1<32, alloc_size<16, OOB rejected
            p_ok.write_text('personal notes inside fake ds_store' * 3, encoding='utf-8')
            self.assertFalse(is_macos_finder_ds_store(p_ok))

            p_ok.write_bytes(b'\x00\x00\x00\x01Bud1' + b'\x00' * 20)  # 28B < 36B
            self.assertFalse(is_macos_finder_ds_store(p_ok))

            buf_mismatch = bytearray(_valid_ds_store_bytes())
            struct.pack_into('>I', buf_mismatch, 16, 1024)  # offset2 != offset1
            p_ok.write_bytes(bytes(buf_mismatch))
            self.assertFalse(is_macos_finder_ds_store(p_ok))

            buf_small_off = bytearray(128)
            buf_small_off[0:8] = b'\x00\x00\x00\x01Bud1'
            struct.pack_into('>III', buf_small_off, 8, 16, 16, 16)  # offset1 < 32
            p_ok.write_bytes(bytes(buf_small_off))
            self.assertFalse(is_macos_finder_ds_store(p_ok))

            buf_oob = bytearray(128)
            buf_oob[0:8] = b'\x00\x00\x00\x01Bud1'
            struct.pack_into('>III', buf_oob, 8, 64, 128, 64)  # 4 + 64 + 128 > 128
            p_ok.write_bytes(bytes(buf_oob))
            self.assertFalse(is_macos_finder_ds_store(p_ok))

            buf_oversize = bytearray(_valid_ds_store_bytes(total_size=4 * 1024 * 1024 + 1024, offset=2048, alloc_size=2048))
            p_ok.write_bytes(bytes(buf_oversize))
            self.assertFalse(is_macos_finder_ds_store(p_ok))

    def test_valid_ds_store_across_all_state_containers_never_blocks_gc_while_forged_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')

            # Populate all containers: reports, runs, run-reconciliations, locks/leases, sources, releases, resource-baselines, resource-reviews
            _make_old_report(state, 'a1' * 16, days_old=40)
            _make_run(state, 'b1' * 16)
            (state / 'run-reconciliations').mkdir(parents=True)
            issue_preview_pin_lease(state, 'fetch-baseline', repos_commits=[('owner/pinned', '1' * 40)])
            cat_bytes = _catalog_json('demo').encode('utf-8')
            co, c1 = _make_clean_checkout(state, 'owner/cat', {'catalog.json': cat_bytes})
            rel_dir, _ = _write_release_record(state, 'owner/cat', c1, 'demo', cat_bytes, age_days=40)
            orphan_bin, _ = _write_baseline_bin(state, b'orphan-payload')
            (state / 'resource-reviews').mkdir(parents=True)

            # Drop valid Bud1 .DS_Store into EVERY container
            ds_locations = [
                state / 'reports',
                state / 'runs',
                state / 'run-reconciliations',
                state / 'locks' / 'leases',
                state / 'sources',
                state / 'sources' / 'owner--cat',
                state / 'releases',
                state / 'releases' / 'owner--cat',
                rel_dir,
                state / 'resource-baselines',
                state / 'resource-reviews',
            ]
            for d in ds_locations:
                _write_valid_ds_store(d)

            # All categories plan cleanly without blockers!
            plan_all = build_gc_plan(
                state,
                only=['reports', 'runs', 'sources', 'baselines'],
                include_unreferenced_sources=True,
                keep_releases=0,
                keep_runs=0,
                keep_reports=0,
                max_report_age_days=0,
                config_dir=config_dir,
            )
            self.assertTrue(plan_all['ready'], plan_all['blockers'])
            self.assertEqual(plan_all['gc']['counts']['delete_reports'], 1)
            self.assertEqual(plan_all['gc']['counts']['delete_runs'], 1)
            self.assertEqual(plan_all['gc']['counts']['delete_sources'], 1)
            self.assertEqual(plan_all['gc']['counts']['delete_releases'], 1)
            self.assertEqual(plan_all['gc']['counts']['delete_baselines'], 1)
            self.assertTrue(any(w['code'] == 'macos_ds_store_ignored' for w in plan_all['gc']['warnings']))

            # Empty release dir containing ONLY .DS_Store MUST still be rejected as corrupt_release_record!
            empty_rel = state / 'releases' / 'owner--empty' / f'baseline-{"2" * 40}'
            empty_rel.mkdir(parents=True)
            _write_valid_ds_store(empty_rel)
            plan_empty_rel = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, config_dir=config_dir)
            self.assertFalse(plan_empty_rel['ready'])
            self.assertTrue(any(b['code'] == 'corrupt_release_record' for b in plan_empty_rel['blockers']))
            (empty_rel / '.DS_Store').unlink()
            empty_rel.rmdir()
            (state / 'releases' / 'owner--empty').rmdir()

            # Forged non-Bud1 .DS_Store in runs/ MUST Fail-Closed block runs & sources & baselines!
            (state / 'runs' / '.DS_Store').write_text('not a finder ds_store', encoding='utf-8')
            plan_forged = build_gc_plan(state, only=['runs', 'sources', 'baselines'], include_unreferenced_sources=True, config_dir=config_dir)
            self.assertFalse(plan_forged['ready'])
            self.assertTrue(any(b['code'] == 'unreadable_retained_run' for b in plan_forged['blockers']))
            _write_valid_ds_store(state / 'runs')

            # Forged non-Bud1 .DS_Store in locks/leases/ MUST block!
            (state / 'locks' / 'leases' / '.DS_Store').write_text('forged lease', encoding='utf-8')
            insp = inspect_leases(state)
            self.assertTrue(any(b['code'] == 'corrupt_storage_lease' for b in insp['blockers']))
            _write_valid_ds_store(state / 'locks' / 'leases')

    def test_gc_trash_with_finder_ds_store_resumes_and_removes_tx_dir_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r = _make_run(state, 'c1' * 16)
            fp, _, sz = directory_content_sha256(r)
            tx = TrashTransaction(state, '1' * 64, [{
                'category': 'runs',
                'path': str(r),
                'relative_path': f'runs/{r.name}',
                'logical_bytes': sz,
                'fingerprint': fp,
            }])
            tx.begin()
            tx.stage_entry(0)
            m = json.loads(tx.manifest_path.read_bytes())
            m['owner'] = _exited_owner()
            atomic_write(tx.manifest_path, (json.dumps(m, indent=2) + '\n').encode(), 0o600)

            # Drop valid Bud1 .DS_Store in both .gc-trash/ and .gc-trash/<tx_id>/
            _write_valid_ds_store(state / '.gc-trash')
            _write_valid_ds_store(tx.tx_dir)

            insp = inspect_trash_transactions(state)
            self.assertEqual(insp['blockers'], [])
            self.assertEqual(insp['warnings'], [])
            self.assertEqual(len(insp['resumable']), 1)

            plan = build_gc_plan(state, only=['trash'])
            self.assertTrue(plan['ready'])
            execute_gc_plan(state, expect_plan_id=plan['plan_id'], only=['trash'])
            self.assertFalse(tx.tx_dir.exists())

    def test_source_checkout_with_only_finder_ds_store_stays_protected_with_clear_hint(self):
        """Option A (conservative): checkout containing Finder .DS_Store is NOT deleted, and reports clear hint."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / 'config'
            state = config_dir / '.state'
            config_dir.mkdir()
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({'schema_version': 1, 'catalogs': {}}), encoding='utf-8')
            co, c1 = _make_clean_checkout(state, 'owner/dsrepo', {'a.txt': 'hello\n'})
            ds = _write_valid_ds_store(co)

            with self.assertRaises(ValueError) as ctx:
                verify_disposable_checkout(co, 'owner--dsrepo', c1)
            self.assertIn('only macOS Finder .DS_Store', str(ctx.exception))

            plan = build_gc_plan(state, only=['sources'], include_unreferenced_sources=True, config_dir=config_dir)
            self.assertTrue(plan['ready'])
            self.assertEqual(plan['gc']['counts']['delete_sources'], 0)
            self.assertTrue(ds.is_file())


class StageABaselinesGCTests(unittest.TestCase):
    def test_baselines_gc_protects_managed_surviving_runs_reviews_and_corrupt_bins(self):
        """P0-A1: --only baselines must protect bins from live managed, ALL surviving runs (even beyond keep_runs), failed ops, reviews, and corrupt bins."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            b_live, sha_live = _write_baseline_bin(state, b'live-managed-content')
            b_old_run, sha_old_run = _write_baseline_bin(state, b'old-surviving-run-before-content')
            b_op_ref, sha_op_ref = _write_baseline_bin(state, b'journal-op-direct-ref')
            b_review, sha_review = _write_baseline_bin(state, b'review-referenced-content')
            b_orphan1, sha_orphan1 = _write_baseline_bin(state, b'orphan-one')
            b_orphan2, sha_orphan2 = _write_baseline_bin(state, b'orphan-two')

            # Corrupt .bin whose content SHA does NOT match filename -> protected with warning
            corrupt_bin = state / 'resource-baselines' / ('f' * 64 + '.bin')
            corrupt_bin.write_bytes(b'corrupted-content-mismatch')
            # Unknown non-sha file -> protected with warning
            unknown_file = state / 'resource-baselines' / 'notes.txt'
            unknown_file.write_text('keep me', encoding='utf-8')

            # Root 1: live managed/*.json references sha_live
            (state / 'managed').mkdir(parents=True)
            managed_path = state / 'managed' / 'claude-code.json'
            managed_path.write_text(json.dumps(_managed_doc_with_baselines(state, [sha_live])), encoding='utf-8')

            # Root 2: OLD surviving run (beyond keep_runs=1!) whose .before backup references sha_old_run,
            # plus a direct op referencing b_op_ref
            old_managed_bytes = json.dumps(_managed_doc_with_baselines(state, [sha_old_run])).encode('utf-8')
            _make_run(
                state,
                '10' * 16,
                created_at='2026-01-01T00:00:00+00:00',
                operations=[
                    {
                        'path': str(managed_path),
                        'owner': 'managed-baseline',
                        'status': 'applied',
                        'before': {'exists': True, 'sha256': hashlib.sha256(old_managed_bytes).hexdigest(), 'mode': 0o600},
                    },
                    {
                        'path': str(b_op_ref),
                        'owner': 'resource-baseline',
                        'status': 'applied',
                        'before': {'exists': False},
                    },
                ],
                backups={'0.before': old_managed_bytes},
            )
            # Newer run so '10'*16 is outside keep_runs=1!
            _make_run(state, '20' * 16, created_at='2026-02-01T00:00:00+00:00')

            # Root 3: resource-reviews/ references b_review
            rev_dir = state / 'resource-reviews' / 'conflict-1'
            rev_dir.mkdir(parents=True)
            (rev_dir / 'review.json').write_text(json.dumps({'ref': str(b_review)}), encoding='utf-8')

            # Run --only baselines with keep_runs=1 (runs NOT selected -> old run '10'*16 still survives!)
            plan = build_gc_plan(state, only=['baselines'], keep_runs=1)
            self.assertTrue(plan['ready'], plan['blockers'])
            self.assertEqual(plan['gc']['counts']['delete_baselines'], 2)
            self.assertEqual(len(plan['gc']['actions']), 1)
            self.assertEqual(plan['gc']['actions'][0]['action'], 'delete_batch')
            self.assertEqual(plan['gc']['actions'][0]['count'], 2)

            exec_res = execute_gc_plan(state, expect_plan_id=plan['plan_id'], only=['baselines'], keep_runs=1)
            self.assertEqual(exec_res['gc']['executed']['deleted_baselines'], 2)
            self.assertFalse(b_orphan1.exists())
            self.assertFalse(b_orphan2.exists())
            self.assertTrue(b_live.is_file())
            self.assertTrue(b_old_run.is_file())
            self.assertTrue(b_op_ref.is_file())
            self.assertTrue(b_review.is_file())
            self.assertTrue(corrupt_bin.is_file())
            self.assertTrue(unknown_file.is_file())

    def test_baselines_gc_fails_closed_on_corrupt_managed_symlink_or_broken_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            b_orphan, _ = _write_baseline_bin(state, b'orphan-data')
            (state / 'managed').mkdir(parents=True)
            (state / 'managed' / 'claude-code.json').write_text('{broken', encoding='utf-8')

            p1 = build_gc_plan(state, only=['baselines'])
            self.assertFalse(p1['ready'])
            self.assertEqual(p1['gc']['counts']['delete_baselines'], 0)
            self.assertTrue(any(b['code'] == 'corrupt_managed_file' for b in p1['blockers']))

            # Fix managed, add symlink inside resource-reviews -> Fail-Closed!
            (state / 'managed' / 'claude-code.json').unlink()
            rev_dir = state / 'resource-reviews'
            rev_dir.mkdir(parents=True)
            (rev_dir / 'bad.json').symlink_to(b_orphan)
            p2 = build_gc_plan(state, only=['baselines'])
            self.assertFalse(p2['ready'])
            self.assertEqual(p2['gc']['counts']['delete_baselines'], 0)
            self.assertTrue(any(b['code'] == 'unreadable_resource_reviews' for b in p2['blockers']))
            self.assertTrue(b_orphan.is_file())

    def test_baselines_gc_batching_keeps_report_compact_and_cli_next_step_reproducible(self):
        """P0-A2: 500 orphaned .bin files must produce 1 compact batched decision/result (<20 KiB JSON, <60 lines text)."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            for i in range(500):
                _write_baseline_bin(state, f'orphan-blob-{i:04d}'.encode('utf-8'))

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                rc = cli_entry.main(['gc', '--state-dir', str(state), '--only', 'baselines', '--format', 'text'])
            self.assertEqual(rc, 0, out_prev.getvalue())
            text_out = out_prev.getvalue()
            lines = text_out.splitlines()
            self.assertLess(len(lines), 60, f'Expected compact text output, got {len(lines)} lines')
            next_line = next(line for line in lines if line.startswith('下一步执行：'))
            cmd_tokens = shlex.split(next_line.removeprefix('下一步执行：'))
            self.assertIn('--only', cmd_tokens)
            self.assertIn('baselines', cmd_tokens)

            # Execute exact suggested command and inspect saved report size!
            out_exec = io.StringIO()
            with redirect_stdout(out_exec):
                rc2 = cli_entry.main(cmd_tokens[1:] + ['--format', 'json'])
            self.assertEqual(rc2, 0, out_exec.getvalue())
            rep = json.loads(out_exec.getvalue())
            self.assertEqual(rep['gc']['executed']['deleted_baselines'], 500)
            self.assertEqual(len(rep['decisions']), 1)
            self.assertEqual(len(rep['results']), 1)
            saved_path = Path(rep['artifacts']['json_path'])
            self.assertTrue(saved_path.is_file())
            self.assertLess(saved_path.stat().st_size, 20 * 1024)
            # Confirm all 500 files deleted and re-preview is idempotent
            remaining = list((state / 'resource-baselines').glob('*.bin'))
            self.assertEqual(remaining, [])
            post = build_gc_plan(state, only=['baselines'])
            self.assertTrue(post['ready'])
            self.assertEqual(post['gc']['actions'], [])

    def test_baselines_gc_pre_execution_drift_mid_loop_drift_and_fsync_failure(self):
        """Test pre-execution PlanStale (0 deletes), mid-execution PlanStale (partial), and fsync failure (sync_failed)."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            p1, _ = _write_baseline_bin(state, b'aaaa-payload')
            p2, _ = _write_baseline_bin(state, b'bbbb-payload')
            plan = build_gc_plan(state, only=['baselines'])

            # 1) Pre-execution drift: modify p2 after preview -> PlanStale, 0 deletions!
            p2.write_bytes(b'modified-after-preview')
            with self.assertRaises(PlanStale):
                execute_gc_plan(state, expect_plan_id=plan['plan_id'], only=['baselines'])
            self.assertTrue(p1.is_file() and p2.is_file())

        # 2) Mid-loop drift: delete 1st file then tamper 2nd file before its unlink -> partial, deleted_count=1!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            p1, sha1 = _write_baseline_bin(state, b'first-file')
            p2, sha2 = _write_baseline_bin(state, b'second-file')
            # Sort order by filename determines first & second
            ordered = sorted([p1, p2], key=lambda p: p.name)
            first_p, second_p = ordered[0], ordered[1]

            plan = build_gc_plan(state, only=['baselines'])
            orig_unlink = Path.unlink
            tampered = []

            def tamper_second_on_first_unlink(self_path, *a, **kw):
                orig_unlink(self_path, *a, **kw)
                if self_path.resolve() == first_p.resolve() and not tampered:
                    second_p.write_bytes(b'tampered-mid-loop')
                    tampered.append(True)

            out = io.StringIO()
            with patch.object(Path, 'unlink', tamper_second_on_first_unlink), redirect_stdout(out):
                rc = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'baselines',
                    '--write', '--expect-plan-id', plan['plan_id'], '--format', 'json',
                ])
            self.assertEqual(rc, 2, out.getvalue())
            rep = json.loads(out.getvalue())
            self.assertEqual(rep['execution']['status'], 'partial')
            self.assertEqual(rep['results'][0]['status'], 'started')
            self.assertEqual(rep['results'][0]['deleted_count'], 1)
            self.assertFalse(first_p.exists())
            self.assertTrue(second_p.is_file())

        # 3) fsync failure after all unlinks -> partial + durability='sync_failed'
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            p1, _ = _write_baseline_bin(state, b'sync-fail-file')
            plan = build_gc_plan(state, only=['baselines'])
            out = io.StringIO()
            with patch('claude_config.core.gc_plan.sync_directory', side_effect=OSError('fsync boom')), redirect_stdout(out):
                rc = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'baselines',
                    '--write', '--expect-plan-id', plan['plan_id'], '--format', 'json',
                ])
            self.assertEqual(rc, 2, out.getvalue())
            rep = json.loads(out.getvalue())
            self.assertEqual(rep['execution']['status'], 'partial')
            self.assertEqual(rep['results'][0]['deleted_count'], 1)
            self.assertEqual(rep['results'][0]['durability'], 'sync_failed')
            self.assertFalse(p1.exists())

    def test_stage_a_audit_p1_and_p2_regressions(self):
        """Stage A Audit P1-1..4 & P2-1: first unlink error != partial; unchanged v1 op; reconciled hint order; deferred overview."""
        # 1) P1-1: first unlink() raises PermissionError -> 0 deleted, execution.status == 'failed', no false fsync error
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            p1, _ = _write_baseline_bin(state, b'perm-fail-first')
            plan = build_gc_plan(state, only=['baselines'])
            out = io.StringIO()
            with patch.object(Path, 'unlink', side_effect=PermissionError('denied')), redirect_stdout(out):
                rc = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'baselines',
                    '--write', '--expect-plan-id', plan['plan_id'], '--format', 'json',
                ])
            self.assertEqual(rc, 2, out.getvalue())
            rep = json.loads(out.getvalue())
            self.assertEqual(rep['execution']['status'], 'failed')
            self.assertEqual(rep['results'], [])
            self.assertTrue(p1.is_file())

        # 2) P1-3: valid v1 journal with status='unchanged' managed-baseline op without backup must NOT block baselines GC
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            b_orphan, _ = _write_baseline_bin(state, b'orphan-with-unchanged-v1')
            _make_run(
                state,
                'ab' * 16,
                operations=[{
                    'path': str(state / 'managed' / 'claude-code.json'),
                    'owner': 'managed-baseline',
                    'status': 'unchanged',
                    'before': {'exists': True, 'sha256': '0' * 64, 'mode': 0o600},
                    'after': {'exists': True, 'sha256': '0' * 64, 'mode': 0o600},
                }],
            )
            plan = build_gc_plan(state, only=['baselines'])
            self.assertTrue(plan['ready'], plan['blockers'])
            self.assertEqual(plan['gc']['counts']['delete_baselines'], 1)
            self.assertTrue(b_orphan.is_file())

        # 3) P1-4: reconciled failed run hint preserved even when missing superseding_run < failed_run lexicographically
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            _write_baseline_bin(state, b'blocked-by-reconciled-chain')
            failed_id = 'ff' * 16
            missing_sup = '00' * 16
            rdir = _make_run(
                state,
                failed_id,
                status='failed',
                operations=[{'path': '/tmp/x', 'owner': 'agent-settings', 'status': 'recovery_conflict'}],
            )
            j_sha = hashlib.sha256((rdir / 'journal.json').read_bytes()).hexdigest()
            e_sha = hashlib.sha256((rdir / 'events.jsonl').read_bytes()).hexdigest()
            rec_dir = state / 'run-reconciliations'
            rec_dir.mkdir(parents=True)
            (rec_dir / f'{failed_id}.json').write_text(json.dumps({
                'schema_version': 1,
                'kind': 'superseded-run',
                'run_id': failed_id,
                'journal_sha256': j_sha,
                'events_sha256': e_sha,
                'superseding_run': missing_sup,
                'proofs': [{'resources': ['demo'], 'native_fingerprint': 'a' * 64}],
                'outcome': 'preserved_later_verified_management',
            }), encoding='utf-8')
            plan = build_gc_plan(state, only=['baselines'])
            self.assertFalse(plan['ready'])
            self.assertTrue(
                any('preserved_later_verified_management' in b['reason'] and failed_id in b['reason'] for b in plan['blockers']),
                plan['blockers'],
            )

        # 4) P2-1: deferred baselines when combined with --only trash must set checked=False
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            _write_baseline_bin(state, b'deferred-orphan')
            r = _make_run(state, 'cd' * 16)
            fp, _, sz = directory_content_sha256(r)
            tx = TrashTransaction(state, '2' * 64, [{
                'category': 'runs', 'path': str(r), 'relative_path': f'runs/{r.name}', 'logical_bytes': sz, 'fingerprint': fp,
            }])
            tx.begin()
            tx.stage_entry(0)
            m = json.loads(tx.manifest_path.read_bytes())
            m['owner'] = _exited_owner()
            atomic_write(tx.manifest_path, (json.dumps(m, indent=2) + '\n').encode(), 0o600)

            plan = build_gc_plan(state, only=['baselines', 'trash'])
            self.assertTrue(plan['ready'], plan['blockers'])
            self.assertFalse(plan['gc']['baselines_overview']['checked'])
            self.assertTrue(plan['gc']['baselines_overview']['deferred_by_trash'])


if __name__ == '__main__':
    unittest.main()
