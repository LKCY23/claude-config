"""Phase 1A & 1B tests: storage diagnostics, status notice, report dedup/gzip, and reports GC."""
from contextlib import redirect_stdout
import gzip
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from claude_config import cli as cli_entry
from claude_config.core.diagnostics import (
    STORAGE_POLICIES,
    bounded_storage_probe,
    storage_summary,
)
from claude_config.core.gc_plan import build_gc_plan
from claude_config.core.report_viewer import ReportTree
from claude_config.core.reporting import (
    build_report,
    explain_plan_stale,
    list_report_files,
    public_report_v1,
    read_report_bytes,
    render_text,
    save_report,
)
from claude_config.status_cmd import render_status


def _make_saved_report(state_root, *, report_id, plan_id=None, results=None, mtime_offset_seconds=0, now_ts=None):
    raw = {
        'plan_id': plan_id or (report_id * 2),
        'ready': True,
        'checks': [{'name': 'merge', 'status': 'passed'}],
        'decisions': [],
        'blockers': [],
        'results': results if results is not None else [
            {'path': '/fixture/settings.json', 'owner': 'agent-settings', 'action': 'write', 'status': 'applied'}
        ],
    }
    report = build_report(
        raw,
        operation='apply',
        preview_only=False,
        execution_started=True,
        report_id=report_id,
    )
    save_report(report, state_root)
    path = Path(report['artifacts']['json_path'])
    ts = (time.time() if now_ts is None else now_ts) - mtime_offset_seconds
    os.utime(path, (ts, ts))
    return report, path


def _init_temp_git_checkout(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(
        GIT_AUTHOR_NAME='Test',
        GIT_AUTHOR_EMAIL='test@example.com',
        GIT_COMMITTER_NAME='Test',
        GIT_COMMITTER_EMAIL='test@example.com',
    )
    subprocess.run(['git', 'init', '--quiet', str(directory)], env=env, check=True)
    subprocess.run(['git', '-C', str(directory), 'remote', 'add', 'origin', 'https://github.com/owner/repo.git'], env=env, check=True)
    tracked = directory / 'SKILL.md'
    tracked.write_text('hello\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(directory), 'add', 'SKILL.md'], env=env, check=True)
    subprocess.run(['git', '-C', str(directory), 'commit', '--quiet', '-m', 'init'], env=env, check=True)
    sha = subprocess.run(['git', '-C', str(directory), 'rev-parse', 'HEAD'], env=env, capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(['git', '-C', str(directory), 'checkout', '--quiet', '--detach', sha], env=env, check=True)
    return sha, tracked


class Phase1AStorageDiagnosticsTests(unittest.TestCase):
    def test_storage_summary_covers_all_10_categories_and_other_directory_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / '.state'
            root.mkdir()
            for category in STORAGE_POLICIES:
                (root / category).mkdir()
            (root / 'locks' / 'execution.lock').write_bytes(b'lock')
            (root / 'releases' / 'r.baseline.json').write_bytes(b'{}')
            (root / 'run-reconciliations' / 'rec.json').write_bytes(b'{}')
            (root / 'resource-reviews' / 'rev.json').write_bytes(b'{}')
            (root / 'local-pins.yaml').write_text('schema_version: 1\n', encoding='utf-8')

            trash_tx = root / '.gc-trash' / ('a' * 32)
            trash_tx.mkdir(parents=True)
            (trash_tx / 'manifest.json').write_text('{}', encoding='utf-8')

            now_ts = time.time()
            # 35 days old directory with inner file 31 days old -> stale=True
            stale_dir = root / 'repair-20261026'
            stale_dir.mkdir()
            stale_file = stale_dir / 'dump.txt'
            stale_file.write_bytes(b'x' * 100)
            os.utime(stale_file, (now_ts - 31 * 86400, now_ts - 31 * 86400))
            os.utime(stale_dir, (now_ts - 35 * 86400, now_ts - 35 * 86400))

            # Top-level dir 40 days old, but inner file touched 2 days ago -> stale=False
            recent_dir = root / 'recent-inner'
            recent_dir.mkdir()
            recent_file = recent_dir / 'fresh.txt'
            recent_file.write_bytes(b'y' * 50)
            os.utime(recent_file, (now_ts - 2 * 86400, now_ts - 2 * 86400))
            os.utime(recent_dir, (now_ts - 40 * 86400, now_ts - 40 * 86400))

            result = storage_summary(root, now=now_ts)
            self.assertFalse(result['automatic_deletion'])
            cats = {row['category']: row for row in result['categories']}
            self.assertEqual(set(cats), set(STORAGE_POLICIES))
            self.assertEqual(cats['locks']['files'], 1)
            self.assertEqual(cats['releases']['files'], 1)
            self.assertEqual(cats['run-reconciliations']['files'], 1)
            self.assertEqual(cats['resource-reviews']['files'], 1)

            self.assertEqual(result['other_directories'], ['recent-inner', 'repair-20261026'])
            details = {item['name']: item for item in result['other_directory_details']}
            self.assertTrue(details['repair-20261026']['stale'])
            self.assertEqual(details['repair-20261026']['age_days'], 31)
            self.assertEqual(details['repair-20261026']['logical_bytes'], 100)
            self.assertFalse(details['recent-inner']['stale'])
            self.assertEqual(details['recent-inner']['age_days'], 2)

            self.assertEqual(len(result['pending_gc_trash']), 1)
            self.assertEqual(result['pending_gc_trash'][0]['name'], 'a' * 32)
            self.assertTrue(any(f['name'] == 'local-pins.yaml' for f in result['top_level_files']))

    def test_storage_summary_never_follows_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / 'outside'
            outside.mkdir()
            secret = outside / 'big.bin'
            secret.write_bytes(b'z' * 5000)

            root = Path(tmp) / '.state'
            (root / 'other-dir').mkdir(parents=True)
            (root / 'other-dir' / 'link.bin').symlink_to(secret)
            (root / 'link-dir').symlink_to(outside, target_is_directory=True)

            result = storage_summary(root)
            self.assertEqual(result['other_directories'], ['other-dir'])
            self.assertEqual(result['other_directory_details'][0]['files'], 0)
            self.assertEqual(result['other_directory_details'][0]['logical_bytes'], 0)

    def test_doctor_storage_renders_readable_table_and_highlights_stale_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / '.state'
            stale = root / 'repair-old'
            stale.mkdir(parents=True)
            f = stale / 'a.txt'
            f.write_bytes(b'12345')
            old_ts = time.time() - 40 * 86400
            os.utime(f, (old_ts, old_ts))
            os.utime(stale, (old_ts, old_ts))

            report = build_report({'storage': storage_summary(root)}, operation='doctor')
            plain = render_text(report, color=False)
            self.assertIn('自动删除：关闭', plain)
            self.assertIn('repair-old', plain)
            self.assertIn('超过30天未动', plain)

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop('NO_COLOR', None)
                colored = render_text(report, color=True)
                self.assertIn('\x1b[', colored)

            with patch.dict(os.environ, {'NO_COLOR': '1'}):
                no_color = render_text(report, color=True)
                self.assertNotIn('\x1b[', no_color)

    def test_bounded_storage_probe_cooperative_deadline_and_status_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / '.state'
            (root / 'reports').mkdir(parents=True)
            (root / 'reports' / 'a.json').write_bytes(b'a' * 2048)

            timed_out = bounded_storage_probe(root, deadline_seconds=0.0)
            self.assertEqual(timed_out['status'], 'not_checked')
            self.assertEqual(timed_out['reason'], 'deadline_exceeded')
            self.assertFalse(timed_out['exceeds_threshold'])

            checked_over = bounded_storage_probe(root, threshold_bytes=1024, deadline_seconds=5.0)
            self.assertEqual(checked_over['status'], 'checked')
            self.assertTrue(checked_over['exceeds_threshold'])

            base_status = {
                'machine_id': 'test-mac',
                'machine_file': '/tmp/machine.yaml',
                'mismatches': [],
                'data_repo': {'is_git': False},
                'baselines': {'aligned': True, 'groups': []},
                'targets': [],
                'storage': checked_over,
            }
            rendered_over = render_status(base_status, color=False)
            self.assertIn('本机状态目录 .state 已占用', rendered_over)
            self.assertIn('claude-config gc', rendered_over)

            checked_under = bounded_storage_probe(root, threshold_bytes=10 * 1024 * 1024, deadline_seconds=5.0)
            base_status['storage'] = checked_under
            rendered_under = render_status(base_status, color=False)
            self.assertNotIn('本机状态目录 .state 已占用', rendered_under)
            self.assertNotIn('claude-config gc', rendered_under)

    def test_gc_preview_is_readonly_and_does_not_mutate_git_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'catalogs.yaml').write_text('schema_version: 1\ncatalogs: {}\n', encoding='utf-8')
            state = Path(tmp) / '.state'
            (state / 'reports').mkdir(parents=True)
            tmp_git = Path(tmp) / 'checkout-init'
            commit, _ = _init_temp_git_checkout(tmp_git)
            checkout = state / 'sources' / 'owner--repo' / commit
            checkout.parent.mkdir(parents=True)
            tmp_git.rename(checkout)

            # Touch tracked file mtime without changing content (triggers index refresh in ordinary git status)
            tracked = checkout / 'SKILL.md'
            future_ts = time.time() + 120
            os.utime(tracked, (future_ts, future_ts))

            index_path = checkout / '.git' / 'index'
            before_bytes = index_path.read_bytes()
            before_mtime_ns = index_path.lstat().st_mtime_ns

            out = io.StringIO()
            with redirect_stdout(out):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--include-unreferenced-sources', '--format', 'json',
                ])
            self.assertEqual(code, 0, out.getvalue())
            payload = json.loads(out.getvalue())
            self.assertTrue(payload['preview_only'])
            self.assertFalse(payload['artifacts']['saved'])
            self.assertEqual(list((state / 'reports').iterdir()), [])
            self.assertEqual(payload['gc']['sources_overview']['checkouts'], 1)
            self.assertEqual(index_path.read_bytes(), before_bytes)
            self.assertEqual(index_path.lstat().st_mtime_ns, before_mtime_ns)


class Phase1BReportDedupGzipAndGcTests(unittest.TestCase):
    def test_dedup_on_disk_and_public_report_v1_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            rid = '1' * 32
            report, path = _make_saved_report(state, report_id=rid)

            # In-memory keeps v1 execution.results; on-disk deduplicates it
            self.assertEqual(report['execution']['results'], report['results'])
            disk_obj = json.loads(path.read_text(encoding='utf-8'))
            self.assertNotIn('results', disk_obj['execution'])
            self.assertTrue(disk_obj['execution']['results_deduplicated'])
            self.assertEqual(disk_obj['results'], report['results'])

            # Replay via `claude-config report last --format json` restores execution.results
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli_entry.main(['report', 'last', '--state-dir', str(state), '--format', 'json'])
            self.assertEqual(code, 0, out.getvalue())
            replayed = json.loads(out.getvalue())
            self.assertEqual(replayed['execution']['results'], report['results'])
            self.assertNotIn('results_deduplicated', replayed['execution'])

            # Legacy report (only execution.results) still renders in text & TUI
            legacy = public_report_v1(disk_obj)
            legacy['results'] = []
            self.assertIn('已修改 1 项', render_text(legacy))
            tree = ReportTree(legacy)
            self.assertTrue(any(n.title.startswith('逐文件执行') for n in tree.nodes))

    def test_gc_compress_preserves_mtime_dedupes_id_and_replay_fixes_json_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            now_ts = time.time()
            created = []
            for idx in range(8):
                rid = f'{idx + 1:02x}' + ('a' * 30)
                plan_id = f'{idx + 100:04x}' + ('b' * 60)
                rep, path = _make_saved_report(
                    state,
                    report_id=rid,
                    plan_id=plan_id,
                    mtime_offset_seconds=(idx + 1) * 3600,
                    now_ts=now_ts,
                )
                created.append((rid, plan_id, path, path.lstat().st_mtime_ns))

            # Preview compress (ranks 6, 7, 8 -> indices 5, 6, 7)
            out_preview = io.StringIO()
            with redirect_stdout(out_preview):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '20', '--max-report-age-days', '14',
                    '--compress-reports', '--format', 'json',
                ])
            self.assertEqual(code, 0, out_preview.getvalue())
            preview = json.loads(out_preview.getvalue())
            self.assertEqual(preview['gc']['counts']['compress'], 3)
            self.assertEqual(preview['gc']['counts']['delete'], 0)
            plan_id = preview['plan_id']

            # Execute with exact plan_id
            out_write = io.StringIO()
            with redirect_stdout(out_write):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '20', '--max-report-age-days', '14',
                    '--compress-reports', '--write', '--expect-plan-id', plan_id,
                    '--format', 'json',
                ])
            self.assertEqual(code, 0, out_write.getvalue())
            exec_report = json.loads(out_write.getvalue())
            self.assertEqual(exec_report['gc']['executed']['compressed'], 3)
            self.assertTrue(exec_report['artifacts']['saved'])

            # Ranks 6..8 compressed with preserved mtime_ns; ranks 1..5 stay .json
            for idx in range(5):
                self.assertTrue(created[idx][2].is_file())
            for idx in range(5, 8):
                rid, hist_plan_id, orig_path, orig_mtime_ns = created[idx]
                gz_path = orig_path.with_name(orig_path.name + '.gz')
                self.assertFalse(orig_path.exists())
                self.assertTrue(gz_path.is_file())
                self.assertEqual(gz_path.lstat().st_mtime_ns, orig_mtime_ns)

                # Replay compressed report fixes artifacts.json_path & restores execution.results
                out_rep = io.StringIO()
                with redirect_stdout(out_rep):
                    rc = cli_entry.main(['report', rid[:10], '--state-dir', str(state), '--format', 'json'])
                self.assertEqual(rc, 0, out_rep.getvalue())
                replayed = json.loads(out_rep.getvalue())
                self.assertEqual(replayed['artifacts']['json_path'], str(gz_path))
                self.assertTrue(replayed['artifacts'].get('compressed'))
                self.assertIn('results', replayed['execution'])

                # explain_plan_stale transparently reads .json.gz
                stale = explain_plan_stale(state, hist_plan_id[:16], build_report({}, operation='plan'))
                self.assertEqual(stale['previous_report_id'], rid)

            # Dedupe when both .json and .json.gz exist for the same report_id
            dup_rid, _, dup_json, _ = created[0]
            dup_gz = dup_json.with_name(dup_json.name + '.gz')
            dup_gz.write_bytes(gzip.compress(dup_json.read_bytes()))
            listed = list_report_files(state / 'reports')
            matches = [p.resolve() for p in listed if dup_rid in p.name]
            self.assertEqual(matches, [dup_json.resolve()])

    def test_compress_skips_oversized_and_reader_rejects_gzip_bomb_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            now_ts = time.time()
            paths = []
            for idx in range(6):
                rid = f'{idx + 10:032x}'
                _, path = _make_saved_report(state, report_id=rid, mtime_offset_seconds=(idx + 1) * 60, now_ts=now_ts)
                paths.append(path)

            # With a 512-byte cap, the 6th report (~3 KB) must be skipped from compression
            with patch('claude_config.core.gc_plan.MAX_REPORT_DECOMPRESS_BYTES', 512):
                plan = build_gc_plan(state, keep_reports=20, max_report_age_days=14, compress_reports=True, now=now_ts)
            self.assertEqual(plan['gc']['counts']['compress'], 0)
            self.assertTrue(any(w['code'] == 'report_too_large_for_gzip' for w in plan['gc']['warnings']))
            # Uncompressed .json > cap remains readable
            self.assertGreater(len(read_report_bytes(paths[5], max_bytes=512)), 512)

            # Crafted .json.gz exceeding decompression limit is rejected
            bomb = state / 'reports' / ('f' * 32 + '.json.gz')
            bomb.write_bytes(gzip.compress(b'{"a":"' + b'x' * 2048 + b'"}'))
            with self.assertRaises(ValueError):
                read_report_bytes(bomb, max_bytes=512)

            # Symlinked .json.gz is rejected
            link = state / 'reports' / ('e' * 32 + '.json.gz')
            link.symlink_to(bomb)
            with self.assertRaises(ValueError):
                read_report_bytes(link)

    def test_gc_action_bound_plan_id_and_retention_and_tamper_and_other_dirs_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            now_ts = time.time()
            # Create 6 old reports (>30 days old)
            old_paths = []
            for idx in range(6):
                rid = f'{idx + 20:032x}'
                _, path = _make_saved_report(
                    state,
                    report_id=rid,
                    mtime_offset_seconds=(31 + idx) * 86400,
                    now_ts=now_ts,
                )
                old_paths.append(path)

            # Also create a stale uncategorized directory that GC must NEVER touch
            stale_other = state / 'repair-20261026'
            stale_other.mkdir()
            (stale_other / 'keep.txt').write_text('manual', encoding='utf-8')
            os.utime(stale_other / 'keep.txt', (now_ts - 40 * 86400, now_ts - 40 * 86400))
            os.utime(stale_other, (now_ts - 40 * 86400, now_ts - 40 * 86400))

            # 1) Mandatory P0-2 Action-Bound test:
            # Preview A: keep-reports=6, compress-reports -> 6th report action is 'compress'
            out_a = io.StringIO()
            with redirect_stdout(out_a):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '6', '--max-report-age-days', '0',
                    '--compress-reports', '--format', 'json',
                ])
            self.assertEqual(code, 0, out_a.getvalue())
            preview_a = json.loads(out_a.getvalue())
            self.assertEqual(preview_a['gc']['counts']['compress'], 1)
            self.assertEqual(preview_a['gc']['counts']['delete'], 0)
            plan_id_a = preview_a['plan_id']

            # Attempt Write B with plan_id_a but keep-reports=5 (6th report would be 'delete'!) -> MUST fail plan_stale
            out_b = io.StringIO()
            with redirect_stdout(out_b):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '5', '--max-report-age-days', '0',
                    '--write', '--expect-plan-id', plan_id_a, '--format', 'json',
                ])
            self.assertEqual(code, 1, out_b.getvalue())
            err_b = json.loads(out_b.getvalue())
            self.assertEqual(err_b['errors'][0]['code'], 'plan_stale')
            self.assertTrue(all(p.is_file() for p in old_paths))

            # 2) --write without --expect-plan-id -> exit code 2, zero deletion
            out_missing = io.StringIO()
            with redirect_stdout(out_missing):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '2', '--max-report-age-days', '0',
                    '--write', '--format', 'json',
                ])
            self.assertEqual(code, 2, out_missing.getvalue())
            self.assertTrue(all(p.is_file() for p in old_paths))

            # 3) Preview delete plan -> tamper candidate bytes (keeping mtime_ns!) -> plan_stale, zero deletion
            out_del_prev = io.StringIO()
            with redirect_stdout(out_del_prev):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '2', '--max-report-age-days', '14',
                    '--format', 'json',
                ])
            self.assertEqual(code, 0)
            del_preview = json.loads(out_del_prev.getvalue())
            self.assertEqual(del_preview['gc']['counts']['delete'], 4)
            stale_plan_id = del_preview['plan_id']

            victim = old_paths[5]
            st = victim.lstat()
            victim.write_bytes(victim.read_bytes() + b' ')
            os.utime(victim, ns=(st.st_atime_ns, st.st_mtime_ns))

            out_tamper = io.StringIO()
            with redirect_stdout(out_tamper):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '2', '--max-report-age-days', '14',
                    '--write', '--expect-plan-id', stale_plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 1)
            self.assertTrue(all(p.is_file() for p in old_paths))

            # 4) Re-preview and execute cleanly -> deletes 4 oldest, keeps 2 newest + 1 new gc report, never touches repair-20261026
            out_del_prev2 = io.StringIO()
            with redirect_stdout(out_del_prev2):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '2', '--max-report-age-days', '14',
                    '--format', 'json',
                ])
            self.assertEqual(code, 0)
            fresh_plan_id = json.loads(out_del_prev2.getvalue())['plan_id']

            out_exec = io.StringIO()
            with redirect_stdout(out_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '2', '--max-report-age-days', '14',
                    '--write', '--expect-plan-id', fresh_plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 0, out_exec.getvalue())
            exec_res = json.loads(out_exec.getvalue())
            self.assertEqual(exec_res['gc']['executed']['deleted'], 4)
            self.assertGreater(exec_res['gc']['reclaimed_bytes'], 0)
            self.assertTrue(old_paths[0].is_file())
            self.assertTrue(old_paths[1].is_file())
            for p in old_paths[2:]:
                self.assertFalse(p.exists())
            self.assertTrue((stale_other / 'keep.txt').is_file())

    def test_gc_rejects_abbreviated_write_flag_and_deletes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            now_ts = time.time()
            paths = []
            for idx in range(3):
                rid = f'{idx + 40:02x}' + ('c' * 30)
                _, path = _make_saved_report(state, report_id=rid, mtime_offset_seconds=(31 + idx) * 86400, now_ts=now_ts)
                paths.append(path)

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '1', '--max-report-age-days', '0', '--format', 'json',
                ])
            self.assertEqual(code, 0)
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            # Abbreviated --wri MUST be rejected (allow_abbrev=False), zero deletion
            out_abbr = io.StringIO()
            with redirect_stdout(out_abbr):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '1', '--max-report-age-days', '0',
                    '--wri', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 2, out_abbr.getvalue())
            payload = json.loads(out_abbr.getvalue())
            self.assertTrue(payload['preview_only'])
            self.assertFalse(payload['artifacts']['saved'])
            self.assertEqual(payload['errors'][0]['code'], 'invalid_arguments')
            self.assertTrue(all(p.is_file() for p in paths))

    def test_gc_partial_failure_on_io_error_preserves_applied_results_and_plan_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            now_ts = time.time()
            paths = []
            for idx in range(3):
                rid = f'{idx + 50:02x}' + ('d' * 30)
                _, path = _make_saved_report(state, report_id=rid, mtime_offset_seconds=(31 + idx) * 86400, now_ts=now_ts)
                paths.append(path)

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '1', '--max-report-age-days', '0', '--format', 'json',
                ])
            self.assertEqual(code, 0)
            preview = json.loads(out_prev.getvalue())
            self.assertEqual(preview['gc']['counts']['delete'], 2)
            plan_id = preview['plan_id']
            planned_targets = [Path(a['path']) for a in preview['gc']['actions']]

            real_unlink = Path.unlink
            calls = []

            def flaky_unlink(self_path, *args, **kwargs):
                if self_path.resolve() in {p.resolve() for p in planned_targets}:
                    calls.append(self_path)
                    if len(calls) == 2:
                        raise OSError('simulated I/O error on second delete')
                return real_unlink(self_path, *args, **kwargs)

            out_exec = io.StringIO()
            with patch.object(Path, 'unlink', flaky_unlink), redirect_stdout(out_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '1', '--max-report-age-days', '0',
                    '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 2, out_exec.getvalue())
            res = json.loads(out_exec.getvalue())
            self.assertEqual(res['plan_id'], plan_id)
            self.assertEqual(res['execution']['status'], 'partial')
            self.assertTrue(res['execution']['started'])
            self.assertEqual(res['summary']['applied'], 1)
            self.assertEqual(res['gc']['executed']['deleted'], 1)
            self.assertGreater(res['gc']['reclaimed_bytes'], 0)
            self.assertTrue(res['artifacts']['saved'])
            self.assertFalse(planned_targets[0].exists())
            self.assertTrue(planned_targets[1].is_file())

    def test_gc_partial_failure_on_mid_execution_drift_preserves_applied_results_and_plan_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            now_ts = time.time()
            for idx in range(3):
                rid = f'{idx + 60:02x}' + ('e' * 30)
                _make_saved_report(state, report_id=rid, mtime_offset_seconds=(31 + idx) * 86400, now_ts=now_ts)

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '1', '--max-report-age-days', '0', '--format', 'json',
                ])
            self.assertEqual(code, 0)
            preview = json.loads(out_prev.getvalue())
            plan_id = preview['plan_id']
            planned_targets = [Path(a['path']) for a in preview['gc']['actions']]

            real_unlink = Path.unlink

            def drift_after_first(self_path, *args, **kwargs):
                res = real_unlink(self_path, *args, **kwargs)
                if self_path.resolve() == planned_targets[0].resolve():
                    # Tamper second target mid-execution after first file is deleted
                    planned_targets[1].write_bytes(planned_targets[1].read_bytes() + b' ')
                return res

            out_exec = io.StringIO()
            with patch.object(Path, 'unlink', drift_after_first), redirect_stdout(out_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '1', '--max-report-age-days', '0',
                    '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 2, out_exec.getvalue())
            res = json.loads(out_exec.getvalue())
            self.assertEqual(res['plan_id'], plan_id)
            self.assertEqual(res['execution']['status'], 'partial')
            self.assertTrue(res['execution']['started'])
            self.assertEqual(res['summary']['applied'], 1)
            self.assertEqual(res['gc']['executed']['deleted'], 1)
            self.assertGreater(res['gc']['reclaimed_bytes'], 0)
            self.assertTrue(res['artifacts']['saved'])
            self.assertEqual(res['errors'][0]['code'], 'plan_stale')
            self.assertEqual(res['errors'][0]['phase'], 'execution')
            self.assertFalse(planned_targets[0].exists())
            self.assertTrue(planned_targets[1].is_file())

    def test_gc_partial_failure_on_keyboard_interrupt_preserves_applied_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            now_ts = time.time()
            for idx in range(3):
                rid = f'{idx + 70:02x}' + ('f' * 30)
                _make_saved_report(state, report_id=rid, mtime_offset_seconds=(31 + idx) * 86400, now_ts=now_ts)

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '1', '--max-report-age-days', '0', '--format', 'json',
                ])
            self.assertEqual(code, 0)
            preview = json.loads(out_prev.getvalue())
            plan_id = preview['plan_id']
            planned_targets = [Path(a['path']) for a in preview['gc']['actions']]

            real_unlink = Path.unlink
            calls = []

            def interrupt_on_second(self_path, *args, **kwargs):
                if self_path.resolve() in {p.resolve() for p in planned_targets}:
                    calls.append(self_path)
                    if len(calls) == 2:
                        raise KeyboardInterrupt()
                return real_unlink(self_path, *args, **kwargs)

            out_exec = io.StringIO()
            with patch.object(Path, 'unlink', interrupt_on_second), redirect_stdout(out_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '1', '--max-report-age-days', '0',
                    '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 130, out_exec.getvalue())
            res = json.loads(out_exec.getvalue())
            self.assertEqual(res['plan_id'], plan_id)
            self.assertEqual(res['execution']['status'], 'partial')
            self.assertEqual(res['summary']['applied'], 1)
            self.assertGreater(res['gc']['reclaimed_bytes'], 0)
            self.assertTrue(res['artifacts']['saved'])

    def test_compress_mkstemp_never_deletes_preexisting_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            now_ts = time.time()
            paths = []
            for idx in range(6):
                rid = f'{idx + 80:02x}' + ('9' * 30)
                _, path = _make_saved_report(state, report_id=rid, mtime_offset_seconds=(idx + 1) * 60, now_ts=now_ts)
                paths.append(path)

            # Pre-create a file with the old predictable PID-based temp name
            preexisting = paths[5].with_name(f'.{paths[5].name}.gz.tmp.{os.getpid()}')
            preexisting.write_bytes(b'do-not-delete-me')

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '20', '--max-report-age-days', '14',
                    '--compress-reports', '--format', 'json',
                ])
            self.assertEqual(code, 0)
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            # Even if mkstemp fails, preexisting file is untouched
            out_fail = io.StringIO()
            with patch('claude_config.core.gc_plan.tempfile.mkstemp', side_effect=OSError('ENOSPC')), redirect_stdout(out_fail):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '20', '--max-report-age-days', '14',
                    '--compress-reports', '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 2)
            fail_res = json.loads(out_fail.getvalue())
            self.assertEqual(fail_res['execution']['status'], 'failed')
            self.assertEqual(fail_res['summary']['applied'], 0)
            self.assertTrue(preexisting.is_file())
            self.assertEqual(preexisting.read_bytes(), b'do-not-delete-me')

            # Normal execution succeeds using a unique mkstemp path and leaves preexisting file untouched
            out_ok = io.StringIO()
            with redirect_stdout(out_ok):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '20', '--max-report-age-days', '14',
                    '--compress-reports', '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 0, out_ok.getvalue())
            self.assertTrue(preexisting.is_file())
            self.assertEqual(preexisting.read_bytes(), b'do-not-delete-me')
            self.assertTrue(paths[5].with_name(paths[5].name + '.gz').is_file())


if __name__ == '__main__':
    unittest.main()
