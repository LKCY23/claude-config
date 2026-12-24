"""Phase 1C tests: current_owner, --only isolation, runs transitive closure, and transactional .gc-trash."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from claude_config import cli as cli_entry
from claude_config.core.gc_plan import build_gc_plan, execute_gc_plan
from claude_config.core.gc_trash import (
    TrashTransaction,
    directory_content_sha256,
    inspect_trash_transactions,
    validate_manifest,
)
from claude_config.core.journal import JournalWriter, current_owner, owner_status
from claude_config.core.recovery import rollback_plan
from claude_config.core.reporting import build_report, render_text, save_report
from claude_config.core.transaction import PlanStale, atomic_write, file_fingerprint, sync_directory

import test_profile_manager as manager_fixtures


def _exited_owner():
    # A dead PID on current host so owner_status deterministically returns 'exited'
    owner = current_owner()
    return {'pid': 999999, 'start': 'Mon Jan  1 00:00:00 1990', 'host': owner['host']}


def _set_run_owner(run_dir, owner):
    jpath = Path(run_dir) / 'journal.json'
    data = json.loads(jpath.read_bytes())
    data['owner'] = owner
    atomic_write(jpath, (json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False) + '\n').encode(), 0o600)


def _valid_managed_state_json(native_path='/tmp/claude-code/settings.json'):
    return json.dumps({
        'schema_version': 1,
        'kind': 'profile-managed-state',
        'agent_type': 'claude-code',
        'native_path': native_path,
        'profile': 'profiles/agents/claude-code/default.yaml',
        'managed': {},
        'declared': {},
    })


def _make_run(
    state_root,
    run_id,
    *,
    status='applied',
    scopes=('/tmp/scope-a',),
    created_at='2026-10-01T00:00:00+00:00',
    operations=None,
    owner=None,
    backups=None,
):
    run_dir = Path(state_root) / 'runs' / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    ops = []
    for raw_op in (operations or []):
        op = dict(raw_op)
        if op.get('kind') != 'native-plugin' and op.get('action') != 'native_plugin':
            op.setdefault('action', 'write')
            op.setdefault('before', {'exists': False})
            if op['action'] == 'delete':
                op.setdefault('after_sha256', None)
                if op.get('status') not in ('planned', 'unchanged'):
                    op.setdefault('expected_after', {'exists': False})
            else:
                after_val = op.get('after')
                if isinstance(after_val, dict) and after_val.get('exists') and 'sha256' in after_val:
                    op.setdefault('after_sha256', after_val['sha256'])
                    if op.get('status') not in ('planned', 'unchanged'):
                        op.setdefault('expected_after', dict(after_val))
                else:
                    op.setdefault('after_sha256', '0' * 64)
                    if op.get('status') not in ('planned', 'unchanged'):
                        op.setdefault('expected_after', {'exists': True, 'sha256': op['after_sha256'], 'mode': 0o600})
        ops.append(op)
    if backups:
        for idx, (fname, data) in enumerate(backups.items()):
            bpath = run_dir / fname
            bpath.write_bytes(data)
            if idx < len(ops) and 'backup' not in ops[idx]:
                ops[idx]['backup'] = str(bpath)
    journal = {
        'schema_version': 2,
        'kind': 'profile-file-run',
        'plan_id': run_id * 2,
        'created_at': created_at,
        'updated_at': created_at,
        'status': 'running',
        'scopes': list(scopes),
        'operations': [],
    }
    writer = JournalWriter(run_dir / 'journal.json', journal, atomic_write)
    for step, op in enumerate(ops):
        row = {'step': step, **op}
        journal['operations'].append(row)
        writer.operation(row)
    if status != 'running':
        writer.status(status)
    writer.value['owner'] = owner if owner is not None else _exited_owner()
    writer.checkpoint()
    return run_dir


def _make_old_report(state_root, rid, days_old=40):
    raw = {
        'plan_id': rid * 2,
        'ready': True,
        'checks': [{'name': 'merge', 'status': 'passed'}],
        'decisions': [],
        'blockers': [],
        'results': [{'path': '/fixture/a', 'owner': 'agent-settings', 'action': 'write', 'status': 'applied'}],
    }
    rep = build_report(raw, operation='apply', preview_only=False, execution_started=True, report_id=rid)
    save_report(rep, state_root)
    p = Path(rep['artifacts']['json_path'])
    ts = time.time() - days_old * 86400
    os.utime(p, (ts, ts))
    return p


class Phase1CCurrentOwnerTests(unittest.TestCase):
    def test_current_owner_active_then_exited_in_real_subprocess(self):
        code = (
            'import json, sys; '
            'from claude_config.core.journal import current_owner; '
            'print(json.dumps(current_owner()), flush=True); '
            'sys.stdin.readline()'
        )
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
        proc = subprocess.Popen(
            [sys.executable, '-c', code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            line = proc.stdout.readline().strip()
            owner = json.loads(line)
            self.assertIn('host', owner)
            self.assertEqual(owner_status(owner), 'active')
        finally:
            if proc.stdin is not None:
                proc.stdin.write('done\n')
                proc.stdin.flush()
                proc.stdin.close()
            if proc.stdout is not None:
                proc.stdout.close()
            proc.wait(timeout=10)
        self.assertEqual(owner_status(owner), 'exited')


class Phase1CRunsClosureAndCategoryTests(unittest.TestCase):
    def test_only_category_isolation_and_plan_id_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            rep_old = _make_old_report(state, 'a' * 32, days_old=40)
            rep_new = _make_old_report(state, 'b' * 32, days_old=1)
            run_old = _make_run(state, '1' * 32, created_at='2026-10-01T00:00:00+00:00')
            run_new = _make_run(state, '2' * 32, created_at='2026-10-02T00:00:00+00:00')

            # Create a resumable residual .gc-trash transaction
            staged_src = _make_run(state, '3' * 32, created_at='2026-09-01T00:00:00+00:00')
            fp3, _, sz3 = directory_content_sha256(staged_src)
            tx = TrashTransaction(state, '9' * 64, [{
                'category': 'runs',
                'path': str(staged_src),
                'relative_path': f'runs/{staged_src.name}',
                'logical_bytes': sz3,
                'fingerprint': fp3,
            }])
            tx.begin()
            tx.stage_entry(0)
            # Mark owner as exited so it becomes resumable
            m = json.loads(tx.manifest_path.read_bytes())
            m['owner'] = _exited_owner()
            atomic_write(tx.manifest_path, (json.dumps(m, indent=2) + '\n').encode(), 0o600)

            # 1) --only reports schedules ONLY old report, leaves runs and trash untouched
            out_r = io.StringIO()
            with redirect_stdout(out_r):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '1', '--max-report-age-days', '14', '--format', 'json',
                ])
            self.assertEqual(code, 0, out_r.getvalue())
            prev_r = json.loads(out_r.getvalue())
            self.assertEqual(prev_r['gc']['counts']['delete_reports'], 1)
            self.assertEqual(prev_r['gc']['counts']['delete_runs'], 0)
            self.assertEqual(prev_r['gc']['counts']['resume_purge'], 0)

            # Reusing --only reports plan_id for --only runs MUST fail plan_stale
            out_cross = io.StringIO()
            with redirect_stdout(out_cross):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'runs', '--keep-runs', '1',
                    '--write', '--expect-plan-id', prev_r['plan_id'], '--format', 'json',
                ])
            self.assertEqual(code, 1, out_cross.getvalue())
            self.assertEqual(json.loads(out_cross.getvalue())['errors'][0]['code'], 'plan_stale')
            self.assertTrue(run_old.is_dir())
            self.assertTrue(rep_old.is_file())

            # Execute --only reports cleanly -> only rep_old deleted; run_old and trash remain
            out_r_exec = io.StringIO()
            with redirect_stdout(out_r_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '1', '--max-report-age-days', '14',
                    '--write', '--expect-plan-id', prev_r['plan_id'], '--format', 'json',
                ])
            self.assertEqual(code, 0, out_r_exec.getvalue())
            self.assertFalse(rep_old.exists())
            self.assertTrue(rep_new.is_file())
            self.assertTrue(run_old.is_dir())
            self.assertTrue(tx.tx_dir.is_dir())

            # 2) --only runs is blocked while pending trash tx exists (P1-1 safety guard!)
            out_u_blocked = io.StringIO()
            with redirect_stdout(out_u_blocked):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'runs', '--keep-runs', '1', '--format', 'json',
                ])
            self.assertEqual(code, 1)
            self.assertTrue(any(
                b['code'] == 'pending_gc_trash_blocks_runs'
                for b in json.loads(out_u_blocked.getvalue())['blockers']
            ))

            # 3) --only trash resumes and cleans tx_dir without touching run_old
            out_t = io.StringIO()
            with redirect_stdout(out_t):
                code = cli_entry.main(['gc', '--state-dir', str(state), '--only', 'trash', '--format', 'json'])
            self.assertEqual(code, 0)
            prev_t = json.loads(out_t.getvalue())
            self.assertEqual(prev_t['gc']['counts']['resume_purge'], 1)

            out_t_exec = io.StringIO()
            with redirect_stdout(out_t_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'trash',
                    '--write', '--expect-plan-id', prev_t['plan_id'], '--format', 'json',
                ])
            self.assertEqual(code, 0, out_t_exec.getvalue())
            self.assertFalse(tx.tx_dir.exists())
            self.assertTrue(run_old.is_dir())

            # 4) Now --only runs deletes ONLY run_old
            out_u = io.StringIO()
            with redirect_stdout(out_u):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'runs', '--keep-runs', '1', '--format', 'json',
                ])
            self.assertEqual(code, 0)
            prev_u = json.loads(out_u.getvalue())
            self.assertEqual(prev_u['gc']['counts']['delete_runs'], 1)
            self.assertEqual(prev_u['gc']['counts']['resume_purge'], 0)

            out_u_exec = io.StringIO()
            with redirect_stdout(out_u_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'runs', '--keep-runs', '1',
                    '--write', '--expect-plan-id', prev_u['plan_id'], '--format', 'json',
                ])
            self.assertEqual(code, 0, out_u_exec.getvalue())
            self.assertFalse(run_old.exists())
            self.assertTrue(run_new.is_dir())

    def test_tier0_protection_and_per_scope_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            global_root = Path(tmp) / 'global-locks'
            global_root.mkdir()

            # Non-terminal Tier 0 runs
            r_running = _make_run(state, '10' * 16, status='running', created_at='2026-01-01T00:00:00+00:00')
            r_failed = _make_run(
                state, '11' * 16, status='failed', created_at='2026-01-02T00:00:00+00:00',
                operations=[{'path': '/tmp/x', 'owner': 'agent-settings', 'status': 'started'}],
            )
            # Reconciled pair (both ends old, must both stay protected)
            r_rec_fail = _make_run(
                state, '12' * 16, status='failed', created_at='2026-01-03T00:00:00+00:00',
                operations=[{'path': '/tmp/x', 'owner': 'native-plugins', 'status': 'applied'}],
            )
            r_rec_sup = _make_run(state, '13' * 16, status='applied', created_at='2026-01-04T00:00:00+00:00')
            rec_dir = state / 'run-reconciliations'
            rec_dir.mkdir(parents=True)
            receipt = {
                'schema_version': 1,
                'kind': 'superseded-run',
                'run_id': r_rec_fail.name,
                'journal_sha256': hashlib.sha256((r_rec_fail / 'journal.json').read_bytes()).hexdigest(),
                'events_sha256': hashlib.sha256((r_rec_fail / 'events.jsonl').read_bytes()).hexdigest(),
                'superseding_run': r_rec_sup.name,
                'proofs': [{'resources': ['p@c'], 'native_fingerprint': '0' * 64}],
                'outcome': 'preserved_later_verified_management',
            }
            (rec_dir / f'{r_rec_fail.name}.json').write_text(json.dumps(receipt), encoding='utf-8')

            # Pending registry protected run
            r_pending = _make_run(state, '14' * 16, status='applied', created_at='2026-01-05T00:00:00+00:00')
            (global_root / 'pending.json').write_text(
                json.dumps({'/tmp/scope-a': [str(r_pending / 'journal.json')]}), encoding='utf-8'
            )

            # Managed baseline provenance anchor run (old, beyond keep_runs=1)
            managed_dir = state / 'managed'
            managed_dir.mkdir(parents=True)
            managed_file = managed_dir / 'agent.json'
            managed_file.write_text(_valid_managed_state_json(), encoding='utf-8')
            managed_fp = file_fingerprint(managed_file)
            r_prov = _make_run(
                state, '15' * 16, status='applied', created_at='2026-01-06T00:00:00+00:00',
                operations=[{'path': str(managed_file.resolve()), 'owner': 'managed-baseline', 'status': 'applied', 'after': managed_fp}],
            )

            # Ordinary terminal runs in 2 distinct scopes (3 each)
            a1 = _make_run(state, '21' * 16, scopes=('/tmp/scope-a',), created_at='2026-02-01T00:00:00+00:00')
            a2 = _make_run(state, '22' * 16, scopes=('/tmp/scope-a',), created_at='2026-02-02T00:00:00+00:00')
            a3 = _make_run(state, '23' * 16, scopes=('/tmp/scope-a',), created_at='2026-02-03T00:00:00+00:00')
            b1 = _make_run(state, '31' * 16, scopes=('/tmp/scope-b',), created_at='2026-02-01T00:00:00+00:00')
            b2 = _make_run(state, '32' * 16, scopes=('/tmp/scope-b',), created_at='2026-02-02T00:00:00+00:00')
            b3 = _make_run(state, '33' * 16, scopes=('/tmp/scope-b',), created_at='2026-02-03T00:00:00+00:00')

            plan = build_gc_plan(state, keep_runs=1, only=['runs'], global_root=global_root)
            self.assertTrue(plan['ready'])
            planned_delete_ids = {row['run_id'] for row in plan['gc']['actions'] if row['category'] == 'runs'}
            # Only a1, a2, b1, b2 should be deleted; a3, b3 kept by window; all Tier 0 protected
            self.assertEqual(planned_delete_ids, {a1.name, a2.name, b1.name, b2.name})
            for protected in (r_running, r_failed, r_rec_fail, r_rec_sup, r_pending, r_prov, a3, b3):
                self.assertNotIn(protected.name, planned_delete_ids)

    def test_rollback_dependency_transitive_closure_real_fileplan(self):
        fixture = manager_fixtures.ManagerTests()
        fixture.setUp()
        try:
            fixture.native(value={'model': 'old'})
            # Simulate separate exited CLI processes for apply and rollback without modifying journals afterward
            with patch('claude_config.core.journal.current_owner', return_value=_exited_owner()):
                mgr = fixture.manager()
                apply_plan = mgr.plan()
                apply_res = apply_plan.apply(fixture.state)
                run_a = Path(apply_res['recovery']).parent.name

                rb_mgr = fixture.manager()
                rb_plan = rollback_plan(rb_mgr, run_a)
                self.assertTrue(rb_plan.report['ready'])
                rb_res = rb_plan.apply(fixture.state)
                run_b = Path(rb_res['recovery']).parent.name

            # With keep-runs=1, only run_b is in top-1 window; transitive closure MUST protect run_a!
            plan = build_gc_plan(fixture.state, keep_runs=1, only=['runs'])
            self.assertTrue(plan['ready'])
            planned_delete_ids = {row['run_id'] for row in plan['gc']['actions']}
            self.assertNotIn(run_a, planned_delete_ids)
            self.assertNotIn(run_b, planned_delete_ids)
            closure = plan['gc']['runs_overview']['protected_by_closure']
            self.assertTrue(any(item['run_id'] == run_a and item['referenced_by'] == run_b for item in closure))

            # Execute GC (no-op for runs) and verify rollback preview of run_b remains ready=True
            execute_gc_plan(fixture.state, expect_plan_id=plan['plan_id'], keep_runs=1, only=['runs'])
            rb_b_after = rollback_plan(fixture.manager(), run_b)
            self.assertTrue(rb_b_after.report['ready'])
        finally:
            fixture.tearDown()

    def test_unsafe_skipped_candidate_run_b_still_protects_dependency_a(self):
        """P0-1 regression: unsafe candidate B (contains symlink) must protect dependency A via closure."""
        fixture = manager_fixtures.ManagerTests()
        fixture.setUp()
        try:
            fixture.native(value={'model': 'old'})
            with patch('claude_config.core.journal.current_owner', return_value=_exited_owner()):
                apply_res = fixture.manager().plan().apply(fixture.state)
                run_a = Path(apply_res['recovery']).parent.name
                rb_res = rollback_plan(fixture.manager(), run_a).apply(fixture.state)
                run_b = Path(rb_res['recovery']).parent.name

            # Add an extra symlink inside B so B cannot be safely deleted
            (fixture.state / 'runs' / run_b / 'extra-link').symlink_to('/tmp')

            # Add a newer terminal run C in the same scope so A and B both fall outside keep_runs=1
            b_journal = json.loads((fixture.state / 'runs' / run_b / 'journal.json').read_bytes())
            _make_run(
                fixture.state, '99' * 16,
                status='applied',
                scopes=b_journal['scopes'],
                created_at='2099-01-01T00:00:00+00:00',
            )

            self.assertTrue(rollback_plan(fixture.manager(), run_b).report['ready'])
            plan = build_gc_plan(fixture.state, keep_runs=1, only=['runs'])
            self.assertTrue(plan['ready'])
            planned_delete_ids = {row['run_id'] for row in plan['gc']['actions']}
            self.assertNotIn(run_b, planned_delete_ids)
            self.assertNotIn(run_a, planned_delete_ids)

            execute_gc_plan(fixture.state, expect_plan_id=plan['plan_id'], keep_runs=1, only=['runs'])
            self.assertTrue((fixture.state / 'runs' / run_a).is_dir())
            self.assertTrue((fixture.state / 'runs' / run_b).is_dir())
            self.assertTrue(rollback_plan(fixture.manager(), run_b).report['ready'])
        finally:
            fixture.tearDown()

    def test_corrupt_and_schema_invalid_managed_state_blocks_runs_and_sources_gc(self):
        """P0-3 regression: truncated/non-dict/invalid-schema managed JSON must block runs & sources GC."""
        for label, payload in (
            ('truncated', '{"schema_version": 1'),
            ('non_dict', '[]'),
            ('invalid_schema', json.dumps({'schema_version': 1, 'kind': 'wrong'})),
        ):
            with self.subTest(mode=label), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / '.state'
                managed_dir = state / 'managed'
                managed_dir.mkdir(parents=True)
                (managed_dir / 'agent.json').write_text(payload, encoding='utf-8')
                _make_run(state, 'a1' * 16, status='applied', created_at='2026-01-01T00:00:00+00:00')

                plan = build_gc_plan(state, keep_runs=0, only=['runs'], include_unreferenced_sources=True)
                self.assertFalse(plan['ready'])
                self.assertEqual(plan['gc']['counts']['delete_runs'], 0)
                self.assertTrue(any(b['code'] == 'corrupt_managed_file' for b in plan['blockers']))
                self.assertTrue(any(
                    b['code'] == 'corrupt_managed_file'
                    for b in plan['gc']['sources_overview'].get('blocked_reasons', [])
                ))

    def test_malformed_journals_unknown_status_active_owner_and_bad_reconciliation(self):
        """P1-2 regression: unknown status, incomplete v1, [] JSON, active terminal owner, bad reconciliation."""
        # 1) Unknown status -> blocked, NOT Tier 1
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            run_dir = _make_run(state, 'b1' * 16, status='applied')
            j = json.loads((run_dir / 'journal.json').read_bytes())
            j['status'] = 'newstate'
            atomic_write(run_dir / 'journal.json', (json.dumps(j) + '\n').encode(), 0o600)
            plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['delete_runs'], 0)

        # 2) Bare v1 journal missing required fields -> blocked, NOT Tier 1
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            rdir = state / 'runs' / ('b2' * 16)
            rdir.mkdir(parents=True)
            (rdir / 'journal.json').write_text(json.dumps({'schema_version': 1, 'status': 'applied'}), encoding='utf-8')
            plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['delete_runs'], 0)

        # 3) Non-dict journal `[]` -> structured blocker for runs, NO crash; --only reports stays usable!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            rdir = state / 'runs' / ('b3' * 16)
            rdir.mkdir(parents=True)
            (rdir / 'journal.json').write_text('[]', encoding='utf-8')
            _make_old_report(state, 'b4' * 16, days_old=40)

            runs_plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(runs_plan['ready'])
            self.assertEqual(runs_plan['gc']['counts']['delete_runs'], 0)

            out_rep = io.StringIO()
            with redirect_stdout(out_rep):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '0', '--max-report-age-days', '0', '--format', 'json',
                ])
            self.assertEqual(code, 0, out_rep.getvalue())
            self.assertEqual(json.loads(out_rep.getvalue())['gc']['counts']['delete_reports'], 1)

        # 4) Active owner on terminal 'applied' run -> protected until process exits
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r_active = _make_run(state, 'b5' * 16, status='applied', owner=current_owner())
            plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertTrue(plan['ready'])
            self.assertEqual(plan['gc']['counts']['delete_runs'], 0)
            _set_run_owner(r_active, _exited_owner())
            plan2 = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertEqual(plan2['gc']['counts']['delete_runs'], 1)

        # 5) Reconciliation with mismatched journal_sha256 -> blocks runs GC
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r1 = _make_run(state, 'b6' * 16, status='failed', operations=[{'path': '/tmp/x', 'owner': 'native-plugins', 'status': 'applied'}])
            r2 = _make_run(state, 'b7' * 16, status='applied')
            rec_dir = state / 'run-reconciliations'
            rec_dir.mkdir(parents=True)
            bad_receipt = {
                'schema_version': 1,
                'kind': 'superseded-run',
                'run_id': r1.name,
                'journal_sha256': '0' * 64,  # Mismatched!
                'superseding_run': r2.name,
                'proofs': [{'resources': ['p@c']}],
            }
            (rec_dir / f'{r1.name}.json').write_text(json.dumps(bad_receipt), encoding='utf-8')
            plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['delete_runs'], 0)
            self.assertTrue(any(b['code'] == 'corrupt_run_reconciliation' for b in plan['blockers']))

    def test_three_state_fail_closed_transitive_closure(self):
        # Case A: corrupt dependency blocks runs & sources GC
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r_corrupt = state / 'runs' / ('41' * 16)
            r_corrupt.mkdir(parents=True)
            (r_corrupt / 'journal.json').write_text('{corrupt', encoding='utf-8')
            _make_run(
                state, '42' * 16, created_at='2026-03-02T00:00:00+00:00',
                operations=[{'path': str(r_corrupt / 'journal.json'), 'owner': 'recovery-run-status', 'status': 'applied'}],
            )
            _make_run(state, '43' * 16, created_at='2026-01-01T00:00:00+00:00')

            plan = build_gc_plan(state, keep_runs=1, only=['runs'])
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['delete_runs'], 0)
            self.assertTrue(any(b['code'] in ('unreadable_retained_run', 'unreadable_run_dependency') for b in plan['blockers']))

        # Case B: confirmed missing dependency records broken_recovery_chain & blocks sources
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            missing_id = '51' * 16
            _make_run(
                state, '52' * 16, created_at='2026-03-02T00:00:00+00:00',
                operations=[{'path': str(state / 'runs' / missing_id / 'journal.json'), 'owner': 'recovery-run-status', 'status': 'applied'}],
            )
            plan = build_gc_plan(state, keep_runs=1, only=['runs'], include_unreferenced_sources=True)
            self.assertTrue(plan['gc']['runs_overview']['broken_recovery_chains'])
            self.assertTrue(any(w['code'] == 'broken_recovery_chain' for w in plan['gc']['warnings']))
            self.assertTrue(any(
                b['code'] == 'missing_run_dependency_for_reachability'
                for b in plan['gc']['sources_overview'].get('blocked_reasons', [])
            ))

    def test_recursive_before_backup_fingerprint_detects_tamper_preserving_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            old_run = _make_run(
                state, '61' * 16, created_at='2026-01-01T00:00:00+00:00',
                operations=[{'path': '/tmp/x', 'owner': 'agent-settings', 'status': 'applied'}],
                backups={'0.before': b'original-backup-bytes'},
            )
            _make_run(state, '62' * 16, created_at='2026-02-01T00:00:00+00:00')

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main(['gc', '--state-dir', str(state), '--only', 'runs', '--keep-runs', '1', '--format', 'json'])
            self.assertEqual(code, 0)
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            # Tamper 1 byte in 0.before and restore both file & dir mtime_ns
            bfile = old_run / '0.before'
            st_file = bfile.lstat()
            st_dir = old_run.lstat()
            bfile.write_bytes(b'original-backup-byteX')
            os.utime(bfile, ns=(st_file.st_atime_ns, st_file.st_mtime_ns))
            os.utime(old_run, ns=(st_dir.st_atime_ns, st_dir.st_mtime_ns))

            out_exec = io.StringIO()
            with redirect_stdout(out_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'runs', '--keep-runs', '1',
                    '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 1, out_exec.getvalue())
            self.assertEqual(json.loads(out_exec.getvalue())['errors'][0]['code'], 'plan_stale')
            self.assertTrue(old_run.is_dir())


class Phase1CTrashCrashRecoveryTests(unittest.TestCase):
    def _setup_staged_tx(self, state, run_id, *, entry_state='staged', owner=None):
        run_dir = _make_run(
            state, run_id, created_at='2026-01-01T00:00:00+00:00',
            backups={'0.before': b'payload-data'},
        )
        fp, _, sz = directory_content_sha256(run_dir)
        tx = TrashTransaction(state, 'f' * 64, [{
            'category': 'runs',
            'path': str(run_dir),
            'relative_path': f'runs/{run_id}',
            'logical_bytes': sz,
            'fingerprint': fp,
        }])
        tx.begin()
        trash_path = tx.stage_entry(0)
        manifest = json.loads(tx.manifest_path.read_bytes())
        manifest['entries'][0]['state'] = entry_state
        manifest['owner'] = owner if owner is not None else _exited_owner()
        atomic_write(tx.manifest_path, (json.dumps(manifest, indent=2) + '\n').encode(), 0o600)
        return tx, run_dir, trash_path

    def test_four_quadrant_reconciliation_cases(self):
        # 1) SIGKILL between rename and manifest update (state='moving', fingerprint matches) -> resumable
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            tx, _, _ = self._setup_staged_tx(state, '71' * 16, entry_state='moving')
            info = inspect_trash_transactions(state)
            self.assertEqual(len(info['resumable']), 1)
            self.assertEqual(info['resumable'][0]['entries'][0]['reconciled'], 'ready_to_purge')

            plan = build_gc_plan(state, only=['trash'])
            execute_gc_plan(state, expect_plan_id=plan['plan_id'], only=['trash'])
            self.assertFalse(tx.tx_dir.exists())

        # 2) Partial rmtree interrupted (state='deleting', half files removed) -> partial_purge_in_trash -> resumable
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            tx, _, trash_path = self._setup_staged_tx(state, '72' * 16, entry_state='deleting')
            (trash_path / '0.before').unlink()
            info = inspect_trash_transactions(state)
            self.assertEqual(len(info['resumable']), 1)
            self.assertEqual(info['resumable'][0]['entries'][0]['reconciled'], 'partial_purge_in_trash')

            plan = build_gc_plan(state, only=['trash'])
            execute_gc_plan(state, expect_plan_id=plan['plan_id'], only=['trash'])
            self.assertFalse(tx.tx_dir.exists())

        # 3) Fingerprint mismatch in staged trash -> conflict, never resumable
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            tx, _, trash_path = self._setup_staged_tx(state, '73' * 16, entry_state='staged')
            (trash_path / '0.before').write_bytes(b'tampered')
            info = inspect_trash_transactions(state)
            self.assertEqual(info['resumable'], [])
            self.assertTrue(any(w['code'] == 'gc_trash_conflict' for w in info['warnings']))

        # 4) Both original and trash exist -> conflict, never resumable
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            tx, orig_dir, _ = self._setup_staged_tx(state, '74' * 16, entry_state='staged')
            orig_dir.mkdir(parents=True)
            info = inspect_trash_transactions(state)
            self.assertEqual(info['resumable'], [])
            self.assertTrue(any(w['code'] == 'gc_trash_conflict' for w in info['warnings']))

        # 5) Neither exists in staged state -> conflict, never resumable
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            tx, _, trash_path = self._setup_staged_tx(state, '75' * 16, entry_state='staged')
            shutil.rmtree(trash_path)
            info = inspect_trash_transactions(state)
            self.assertEqual(info['resumable'], [])
            self.assertTrue(any(w['code'] == 'gc_trash_conflict' for w in info['warnings']))

        # 6) Fake unmanifested directory in .gc-trash -> warning, never deleted
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            fake = state / '.gc-trash' / 'fake-dir'
            fake.mkdir(parents=True)
            (fake / 'keep.txt').write_text('precious', encoding='utf-8')
            plan = build_gc_plan(state, only=['trash'])
            self.assertEqual(plan['gc']['counts']['resume_purge'], 0)
            self.assertTrue(any(w['code'] == 'unknown_gc_trash_entry' for w in plan['gc']['warnings']))
            execute_gc_plan(state, expect_plan_id=plan['plan_id'], only=['trash'])
            self.assertTrue((fake / 'keep.txt').is_file())

        # 7) Active owner process -> skipped, never touched
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            tx, _, _ = self._setup_staged_tx(state, '76' * 16, entry_state='staged', owner=current_owner())
            info = inspect_trash_transactions(state)
            self.assertEqual(info['resumable'], [])
            self.assertTrue(any(w['code'] == 'active_gc_trash_transaction' for w in info['warnings']))

    def test_mid_execution_interrupt_during_runs_purge_preserves_partial_state_and_manifest_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r1 = _make_run(state, '81' * 16, created_at='2026-01-01T00:00:00+00:00', backups={'0.before': b'aaa'})
            r2 = _make_run(state, '82' * 16, created_at='2026-01-02T00:00:00+00:00', backups={'0.before': b'bbb'})
            r3 = _make_run(state, '83' * 16, created_at='2026-01-03T00:00:00+00:00', backups={'0.before': b'ccc'})

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main(['gc', '--state-dir', str(state), '--only', 'runs', '--keep-runs', '1', '--format', 'json'])
            self.assertEqual(code, 0)
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            real_rmtree = shutil.rmtree
            calls = []

            def interrupt_second_purge(path, *args, **kwargs):
                calls.append(path)
                if len(calls) == 2:
                    raise KeyboardInterrupt()
                return real_rmtree(path, *args, **kwargs)

            out_exec = io.StringIO()
            with patch('claude_config.core.gc_trash.shutil.rmtree', interrupt_second_purge), redirect_stdout(out_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'runs', '--keep-runs', '1',
                    '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 130, out_exec.getvalue())
            res = json.loads(out_exec.getvalue())
            self.assertEqual(res['plan_id'], plan_id)
            self.assertEqual(res['execution']['status'], 'partial')
            self.assertEqual(res['summary']['applied'], 1)
            self.assertTrue(res['artifacts']['saved'])
            self.assertTrue(res['errors'][0]['detail']['trash_manifests'])
            rendered = render_text(res, color=False)
            self.assertIn('--only trash', rendered)
            self.assertIn(str(state), rendered)
            self.assertFalse(r1.exists())
            self.assertFalse(r2.exists())
            self.assertTrue(r3.is_dir())

            # Simulate process having exited by updating manifest owner to exited, then resume cleanly via CLI
            manifest_path = Path(res['errors'][0]['detail']['trash_manifests'][0])
            m = json.loads(manifest_path.read_bytes())
            m['owner'] = _exited_owner()
            atomic_write(manifest_path, (json.dumps(m, indent=2) + '\n').encode(), 0o600)

            out_res_prev = io.StringIO()
            with redirect_stdout(out_res_prev):
                code = cli_entry.main(['gc', '--state-dir', str(state), '--only', 'trash', '--format', 'json'])
            self.assertEqual(code, 0, out_res_prev.getvalue())
            resume_plan = json.loads(out_res_prev.getvalue())
            self.assertEqual(resume_plan['gc']['counts']['resume_purge'], 1)

            out_res_exec = io.StringIO()
            with redirect_stdout(out_res_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'trash',
                    '--write', '--expect-plan-id', resume_plan['plan_id'], '--format', 'json',
                ])
            self.assertEqual(code, 0, out_res_exec.getvalue())
            self.assertFalse(manifest_path.parent.exists())

    def test_deleting_trash_same_length_tamper_triggers_plan_stale(self):
        """P0-2 regression: equal-length content edit in `deleting` trash MUST trigger plan_stale."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            tx, _, trash_path = self._setup_staged_tx(state, 'c1' * 16, entry_state='deleting')
            # Remove one file to simulate partial purge, leaving 0.before
            (trash_path / 'events.jsonl').unlink()

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main(['gc', '--state-dir', str(state), '--only', 'trash', '--format', 'json'])
            self.assertEqual(code, 0, out_prev.getvalue())
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            # Replace 0.before with same-length different content and preserve mtime
            bfile = trash_path / '0.before'
            st = bfile.lstat()
            orig_bytes = bfile.read_bytes()
            tampered = b'X' * len(orig_bytes)
            self.assertEqual(len(tampered), len(orig_bytes))
            bfile.write_bytes(tampered)
            os.utime(bfile, ns=(st.st_atime_ns, st.st_mtime_ns))

            out_exec = io.StringIO()
            with redirect_stdout(out_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'trash',
                    '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 1, out_exec.getvalue())
            self.assertEqual(json.loads(out_exec.getvalue())['errors'][0]['code'], 'plan_stale')
            self.assertTrue(bfile.is_file())
            self.assertEqual(bfile.read_bytes(), tampered)

    def test_pending_trash_tx_prevents_overlapping_new_runs_tx(self):
        """P1-1 regression: interrupted tx with A staged & B planned must not be broken by a new runs tx."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            run_a = _make_run(state, 'd1' * 16, created_at='2026-01-01T00:00:00+00:00', backups={'0.before': b'aaa'})
            run_b = _make_run(state, 'd2' * 16, created_at='2026-01-02T00:00:00+00:00', backups={'0.before': b'bbb'})
            _make_run(state, 'd3' * 16, created_at='2026-01-03T00:00:00+00:00')

            fpa, _, sza = directory_content_sha256(run_a)
            fpb, _, szb = directory_content_sha256(run_b)
            tx = TrashTransaction(state, 'e' * 64, [
                {'category': 'runs', 'path': str(run_a), 'relative_path': f'runs/{run_a.name}', 'logical_bytes': sza, 'fingerprint': fpa},
                {'category': 'runs', 'path': str(run_b), 'relative_path': f'runs/{run_b.name}', 'logical_bytes': szb, 'fingerprint': fpb},
            ])
            tx.begin()
            tx.stage_entry(0)  # A staged, B still planned & in place
            m = json.loads(tx.manifest_path.read_bytes())
            m['owner'] = _exited_owner()
            atomic_write(tx.manifest_path, (json.dumps(m, indent=2) + '\n').encode(), 0o600)

            # Explicit --only runs must be blocked while pending tx exists
            runs_only = build_gc_plan(state, keep_runs=1, only=['runs'])
            self.assertFalse(runs_only['ready'])
            self.assertEqual(runs_only['gc']['counts']['delete_runs'], 0)
            self.assertTrue(any(b['code'] == 'pending_gc_trash_blocks_runs' for b in runs_only['blockers']))

            # Default GC finishes old tx first without deleting B, then subsequent GC deletes B cleanly
            default_plan = build_gc_plan(state, keep_runs=1)
            self.assertTrue(default_plan['ready'])
            self.assertEqual(default_plan['gc']['counts']['resume_purge'], 1)
            self.assertEqual(default_plan['gc']['counts']['delete_runs'], 0)
            execute_gc_plan(state, expect_plan_id=default_plan['plan_id'], keep_runs=1)
            self.assertFalse(tx.tx_dir.exists())
            self.assertTrue(run_b.is_dir())

            next_plan = build_gc_plan(state, keep_runs=1, only=['runs'])
            self.assertEqual(next_plan['gc']['counts']['delete_runs'], 1)
            execute_gc_plan(state, expect_plan_id=next_plan['plan_id'], keep_runs=1, only=['runs'])
            self.assertFalse(run_b.exists())

    def test_fsync_failure_after_unlink_and_rename_reports_partial_with_exact_results(self):
        """P1-3 regression: fsync failure after unlink/rename must report partial + actual mutated results."""
        # Case A: Reports unlink succeeds, then sync_directory fails
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            old_rep = _make_old_report(state, 'e1' * 16, days_old=40)
            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '0', '--max-report-age-days', '0', '--format', 'json',
                ])
            self.assertEqual(code, 0)
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            out_exec = io.StringIO()
            with patch('claude_config.core.gc_plan.sync_directory', side_effect=OSError('fsync boom')), redirect_stdout(out_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '0', '--max-report-age-days', '0',
                    '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 2, out_exec.getvalue())
            res = json.loads(out_exec.getvalue())
            self.assertFalse(old_rep.exists())
            self.assertEqual(res['execution']['status'], 'partial')
            self.assertEqual(res['summary']['applied'], 1)
            self.assertEqual(res['results'][0]['durability'], 'sync_failed')
            self.assertEqual(res['errors'][0]['detail'].get('durability'), 'unconfirmed')

        # Case B: Runs os.rename into .gc-trash succeeds, then sync_directory fails
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r1 = _make_run(state, 'e2' * 16, created_at='2026-01-01T00:00:00+00:00', backups={'0.before': b'aaa'})
            _make_run(state, 'e3' * 16, created_at='2026-01-02T00:00:00+00:00')
            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main(['gc', '--state-dir', str(state), '--only', 'runs', '--keep-runs', '1', '--format', 'json'])
            self.assertEqual(code, 0)
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            real_sync = sync_directory
            sync_calls = []

            def fail_after_rename(path):
                sync_calls.append(path)
                # 1st sync_directory in gc_trash is tx.begin(); 2nd is right after os.rename(orig, trash)
                if len(sync_calls) >= 2:
                    raise OSError('dir fsync failed')
                return real_sync(path)

            out_exec = io.StringIO()
            with patch('claude_config.core.gc_trash.sync_directory', fail_after_rename), redirect_stdout(out_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'runs', '--keep-runs', '1',
                    '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 2, out_exec.getvalue())
            res = json.loads(out_exec.getvalue())
            self.assertFalse(r1.exists())
            self.assertEqual(res['execution']['status'], 'partial')
            self.assertEqual(len(res['results']), 1)
            self.assertEqual(res['results'][0]['status'], 'started')
            self.assertEqual(res['results'][0]['durability'], 'sync_failed')
            self.assertTrue(res['errors'][0]['detail'].get('trash_manifests'))

    def test_next_steps_preserves_state_dir_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            _make_old_report(state, 'f1' * 16, days_old=40)
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '0', '--max-report-age-days', '0', '--format', 'text',
                ])
            self.assertEqual(code, 0)
            self.assertIn('--state-dir', out.getvalue())
            self.assertIn(str(state), out.getvalue())

    def test_resume_purge_blocks_when_surviving_run_depends_on_staged_run_and_stages_dependents_first(self):
        """M1 Review P0-1: resume_purge MUST NOT permanently delete A if surviving B still depends on A."""
        fixture = manager_fixtures.ManagerTests()
        fixture.setUp()
        try:
            fixture.native(value={'model': 'old'})
            with patch('claude_config.core.journal.current_owner', return_value=_exited_owner()):
                apply_res = fixture.manager().plan().apply(fixture.state)
                run_a = Path(apply_res['recovery']).parent.name
                rb_res = rollback_plan(fixture.manager(), run_a).apply(fixture.state)
                run_b = Path(rb_res['recovery']).parent.name

            # Verify topological staging order: when deleting both A and B, B (dependent) stages BEFORE A
            plan_both = build_gc_plan(fixture.state, keep_runs=0, only=['runs'])
            self.assertEqual(plan_both['gc']['counts']['delete_runs'], 2)
            from claude_config.core.gc_plan import _order_runs_dependents_first
            ordered = _order_runs_dependents_first(plan_both['gc']['actions'])
            self.assertEqual([r['run_id'] for r in ordered], [run_b, run_a])

            # Simulate crash where A was staged into .gc-trash while B remained in .state/runs/B
            run_a_dir = fixture.state / 'runs' / run_a
            run_b_dir = fixture.state / 'runs' / run_b
            fpa, _, sza = directory_content_sha256(run_a_dir)
            fpb, _, szb = directory_content_sha256(run_b_dir)
            tx = TrashTransaction(fixture.state, 'a' * 64, [
                {'category': 'runs', 'path': str(run_a_dir), 'relative_path': f'runs/{run_a}', 'logical_bytes': sza, 'fingerprint': fpa},
                {'category': 'runs', 'path': str(run_b_dir), 'relative_path': f'runs/{run_b}', 'logical_bytes': szb, 'fingerprint': fpb},
            ])
            tx.begin()
            tx.stage_entry(0)  # A moved to trash, B still in runs/
            m = json.loads(tx.manifest_path.read_bytes())
            m['owner'] = _exited_owner()
            atomic_write(tx.manifest_path, (json.dumps(m, indent=2) + '\n').encode(), 0o600)

            # Running --only trash MUST block instead of permanently deleting A!
            out_trash = io.StringIO()
            with redirect_stdout(out_trash):
                code = cli_entry.main(['gc', '--state-dir', str(fixture.state), '--only', 'trash', '--format', 'json'])
            self.assertEqual(code, 1, out_trash.getvalue())
            res = json.loads(out_trash.getvalue())
            self.assertFalse(res['ready'])
            self.assertEqual(res['gc']['counts']['resume_purge'], 0)
            self.assertTrue(any(b['code'] == 'trash_entry_required_by_existing_run' for b in res['blockers']))
            self.assertTrue((tx.tx_dir / f'0001-{run_a}').is_dir())
        finally:
            fixture.tearDown()

    def test_corrupt_op_status_and_foreign_v1_kind_blocked_not_deleted(self):
        """M1 Review P0-2: op status 'startedd' in failed v2 run and v1 kind='foreign' must block runs GC."""
        # 1) v2 failed journal with corrupted op status 'startedd'
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            rdir = _make_run(
                state, 'aa' * 16, status='failed',
                operations=[{'path': '/tmp/x', 'owner': 'agent-settings', 'status': 'started'}],
            )
            # Corrupt checkpoint op status to 'startedd' & update events log digest? Even simpler: corrupt checkpoint directly
            j = json.loads((rdir / 'journal.json').read_bytes())
            j['operations'][0]['status'] = 'startedd'
            atomic_write(rdir / 'journal.json', (json.dumps(j) + '\n').encode(), 0o600)
            plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['delete_runs'], 0)

        # 2) v1 journal with kind='foreign'
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            rdir = state / 'runs' / ('ab' * 16)
            rdir.mkdir(parents=True)
            v1_foreign = {
                'schema_version': 1,
                'kind': 'foreign',
                'plan_id': '0' * 64,
                'created_at': '2026-01-01T00:00:00+00:00',
                'status': 'applied',
                'scopes': ['/tmp/x'],
                'operations': [],
            }
            (rdir / 'journal.json').write_text(json.dumps(v1_foreign), encoding='utf-8')
            plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['delete_runs'], 0)

    def test_unreadable_trash_dir_blocks_runs_but_allows_independent_reports(self):
        """M1 Review P1-1: PermissionError inspecting .gc-trash must block --only runs while allowing --only reports."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            run_a = _make_run(state, 'ac' * 16, created_at='2026-01-01T00:00:00+00:00')
            run_b = _make_run(state, 'ad' * 16, created_at='2026-01-02T00:00:00+00:00')
            _make_old_report(state, 'ae' * 16, days_old=40)

            fpa, _, sza = directory_content_sha256(run_a)
            fpb, _, szb = directory_content_sha256(run_b)
            tx = TrashTransaction(state, 'b' * 64, [
                {'category': 'runs', 'path': str(run_a), 'relative_path': f'runs/{run_a.name}', 'logical_bytes': sza, 'fingerprint': fpa},
                {'category': 'runs', 'path': str(run_b), 'relative_path': f'runs/{run_b.name}', 'logical_bytes': szb, 'fingerprint': fpb},
            ])
            tx.begin()
            tx.stage_entry(0)

            with patch('claude_config.core.gc_plan.inspect_trash_transactions', side_effect=PermissionError('denied')):
                runs_plan = build_gc_plan(state, keep_runs=0, only=['runs'])
                self.assertFalse(runs_plan['ready'])
                self.assertEqual(runs_plan['gc']['counts']['delete_runs'], 0)
                self.assertTrue(any(b['code'] == 'gc_trash_inspection_failed' for b in runs_plan['blockers']))

                reports_plan = build_gc_plan(state, keep_reports=0, max_report_age_days=0, only=['reports'])
                self.assertTrue(reports_plan['ready'])
                self.assertEqual(reports_plan['gc']['counts']['delete_reports'], 1)

    def test_malformed_owner_missing_pid_blocks_runs_independently(self):
        """M1 Review Round-3 P1-2: local owner missing pid alone must block runs and not crash --only reports."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            _make_old_report(state, 'af' * 16, days_old=40)

            r1 = _make_run(state, 'b0' * 16, status='applied')
            j1 = json.loads((r1 / 'journal.json').read_bytes())
            j1['owner'] = {'host': socket.gethostname()}
            atomic_write(r1 / 'journal.json', (json.dumps(j1) + '\n').encode(), 0o600)

            out = io.StringIO()
            with redirect_stdout(out):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '0', '--max-report-age-days', '0', '--format', 'json',
                ])
            self.assertEqual(code, 0, out.getvalue())
            self.assertEqual(json.loads(out.getvalue())['gc']['counts']['delete_reports'], 1)

            runs_plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(runs_plan['ready'])
            self.assertEqual(runs_plan['gc']['counts']['delete_runs'], 0)
            self.assertTrue(r1.is_dir())

    def test_huge_pid_in_owner_never_raises_overflow_and_blocks_runs(self):
        """M1 Review Round-3 P1-2: huge integer pid must never raise OverflowError and must block runs."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            _make_old_report(state, 'b2' * 16, days_old=40)

            r1 = _make_run(state, 'b3' * 16, status='applied')
            j1 = json.loads((r1 / 'journal.json').read_bytes())
            j1['owner'] = {'host': socket.gethostname(), 'pid': 10 ** 20, 'start': 'Mon Jan  1 00:00:00 1990'}
            atomic_write(r1 / 'journal.json', (json.dumps(j1) + '\n').encode(), 0o600)

            self.assertEqual(owner_status(j1['owner']), 'unknown')

            out = io.StringIO()
            with redirect_stdout(out):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '0', '--max-report-age-days', '0', '--format', 'json',
                ])
            self.assertEqual(code, 0, out.getvalue())
            self.assertEqual(json.loads(out.getvalue())['gc']['counts']['delete_reports'], 1)

            runs_plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(runs_plan['ready'])
            self.assertEqual(runs_plan['gc']['counts']['delete_runs'], 0)

    def test_v2_operation_missing_step_blocks_runs_independently(self):
        """M1 Review Round-3 P1-2: v2 checkpoint op missing step alone blocks runs without crashing reports."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            _make_old_report(state, 'b4' * 16, days_old=40)

            r2 = _make_run(state, 'b1' * 16, status='applied', operations=[{'path': '/tmp/x', 'owner': 'agent-settings', 'status': 'applied'}])
            j2 = json.loads((r2 / 'journal.json').read_bytes())
            j2['operations'][0].pop('step', None)
            atomic_write(r2 / 'journal.json', (json.dumps(j2) + '\n').encode(), 0o600)

            out = io.StringIO()
            with redirect_stdout(out):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '0', '--max-report-age-days', '0', '--format', 'json',
                ])
            self.assertEqual(code, 0, out.getvalue())
            self.assertEqual(json.loads(out.getvalue())['gc']['counts']['delete_reports'], 1)

            runs_plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(runs_plan['ready'])
            self.assertEqual(runs_plan['gc']['counts']['delete_runs'], 0)

    def test_fsync_failure_during_compress_and_resume_purge_records_partial_and_durability(self):
        """M1 Review P1-3: compress (both fsync points) and resume_purge must record partial + durability."""
        # 1) Compress fsync failure right after os.replace (.gz exists, orig .json still exists)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            now_ts = time.time()
            paths = []
            for idx in range(6):
                rid = f'{idx + 90:02x}' + ('7' * 30)
                rep = build_report(
                    {'plan_id': rid * 2, 'ready': True, 'checks': [], 'decisions': [], 'blockers': [], 'results': []},
                    operation='plan', report_id=rid,
                )
                save_report(rep, state)
                p = Path(rep['artifacts']['json_path'])
                os.utime(p, (now_ts - (idx + 1) * 60, now_ts - (idx + 1) * 60))
                paths.append(p)

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '20', '--max-report-age-days', '14',
                    '--compress-reports', '--format', 'json',
                ])
            self.assertEqual(code, 0)
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            # Fail on 1st sync_directory (right after os.replace -> .gz exists, .json still exists)
            out_c1 = io.StringIO()
            with patch('claude_config.core.gc_plan.sync_directory', side_effect=OSError('fsync 1 failed')), redirect_stdout(out_c1):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '20', '--max-report-age-days', '14',
                    '--compress-reports', '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 2, out_c1.getvalue())
            res1 = json.loads(out_c1.getvalue())
            self.assertEqual(res1['execution']['status'], 'partial')
            self.assertEqual(len(res1['results']), 1)
            self.assertEqual(res1['results'][0]['status'], 'started')
            self.assertEqual(res1['results'][0]['durability'], 'sync_failed')
            self.assertTrue(paths[5].is_file())
            self.assertTrue(paths[5].with_name(paths[5].name + '.gz').is_file())

        # 2) Compress fsync failure right after orig .json unlink (only .gz remains)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            now_ts = time.time()
            paths = []
            for idx in range(6):
                rid = f'{idx + 96:02x}' + ('8' * 30)
                rep = build_report(
                    {'plan_id': rid * 2, 'ready': True, 'checks': [], 'decisions': [], 'blockers': [], 'results': []},
                    operation='plan', report_id=rid,
                )
                save_report(rep, state)
                p = Path(rep['artifacts']['json_path'])
                os.utime(p, (now_ts - (idx + 1) * 60, now_ts - (idx + 1) * 60))
                paths.append(p)

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '20', '--max-report-age-days', '14',
                    '--compress-reports', '--format', 'json',
                ])
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            real_sync = sync_directory
            sync_calls = []

            def fail_second_sync(d):
                sync_calls.append(d)
                if len(sync_calls) == 2:
                    raise OSError('fsync 2 failed')
                return real_sync(d)

            out_c2 = io.StringIO()
            with patch('claude_config.core.gc_plan.sync_directory', fail_second_sync), redirect_stdout(out_c2):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '20', '--max-report-age-days', '14',
                    '--compress-reports', '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 2, out_c2.getvalue())
            res2 = json.loads(out_c2.getvalue())
            self.assertEqual(res2['execution']['status'], 'partial')
            self.assertEqual(res2['summary']['applied'], 1)
            self.assertEqual(res2['results'][0]['status'], 'applied')
            self.assertEqual(res2['results'][0]['durability'], 'sync_failed')
            self.assertFalse(paths[5].exists())
            self.assertTrue(paths[5].with_name(paths[5].name + '.gz').is_file())

        # 3) resume_purge fsync failure right after rmtree marks durability='sync_failed'
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            tx, _, _ = self._setup_staged_tx(state, 'c9' * 16, entry_state='staged')
            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main(['gc', '--state-dir', str(state), '--only', 'trash', '--format', 'json'])
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            out_r = io.StringIO()
            with patch('claude_config.core.gc_trash.sync_directory', side_effect=OSError('resume fsync failed')), redirect_stdout(out_r):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'trash',
                    '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 2, out_r.getvalue())
            res_r = json.loads(out_r.getvalue())
            self.assertEqual(res_r['execution']['status'], 'partial')
            self.assertEqual(res_r['summary']['applied'], 1)
            self.assertEqual(res_r['results'][0]['durability'], 'sync_failed')

    def test_next_steps_command_reproduces_exact_plan_id_with_all_flags(self):
        """M1 Review P2-1: executing the printed next-step command directly must succeed without plan_stale."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            old_rep = _make_old_report(state, 'f2' * 16, days_old=40)
            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state),
                    '--keep-reports', '0', '--max-report-age-days', '0',
                    '--include-unreferenced-sources', '--keep-releases', '5',
                    '--format', 'text',
                ])
            self.assertEqual(code, 0, out_prev.getvalue())
            next_line = next(line for line in out_prev.getvalue().splitlines() if line.startswith('下一步执行：'))
            cmd_tokens = shlex.split(next_line.removeprefix('下一步执行：'))
            self.assertEqual(cmd_tokens[0], 'claude-config')
            self.assertIn('--include-unreferenced-sources', cmd_tokens)
            self.assertIn('--keep-releases', cmd_tokens)

            out_exec = io.StringIO()
            with redirect_stdout(out_exec):
                code = cli_entry.main(cmd_tokens[1:] + ['--format', 'json'])
            self.assertEqual(code, 0, out_exec.getvalue())
            self.assertFalse(old_rep.exists())

    def test_manifest_missing_category_or_mismatched_identity_forbids_resume_purge(self):
        """M1 Review Round-3 P0-1: removing category or mismatching relative_path/trash_name rejects manifest."""
        fixture = manager_fixtures.ManagerTests()
        fixture.setUp()
        try:
            fixture.native(value={'model': 'old'})
            with patch('claude_config.core.journal.current_owner', return_value=_exited_owner()):
                apply_res = fixture.manager().plan().apply(fixture.state)
                run_a = Path(apply_res['recovery']).parent.name
                rb_res = rollback_plan(fixture.manager(), run_a).apply(fixture.state)
                run_b = Path(rb_res['recovery']).parent.name

            state = fixture.state
            run_a_dir = state / 'runs' / run_a
            run_b_dir = state / 'runs' / run_b
            fpa, _, sza = directory_content_sha256(run_a_dir)
            fpb, _, szb = directory_content_sha256(run_b_dir)

            tx = TrashTransaction(state, 'c' * 64, [
                {'category': 'runs', 'path': str(run_a_dir), 'relative_path': f'runs/{run_a}', 'logical_bytes': sza, 'fingerprint': fpa},
                {'category': 'runs', 'path': str(run_b_dir), 'relative_path': f'runs/{run_b}', 'logical_bytes': szb, 'fingerprint': fpb},
            ])
            tx.begin()
            tx.stage_entry(0)
            orig_manifest = json.loads(tx.manifest_path.read_bytes())
            orig_manifest['owner'] = _exited_owner()

            # 1) Missing 'category' field -> manifest rejected, zero resume_purge, staged A untouched
            m1 = json.loads(json.dumps(orig_manifest))
            m1['entries'][0].pop('category', None)
            atomic_write(tx.manifest_path, (json.dumps(m1, indent=2) + '\n').encode(), 0o600)
            inspected1 = inspect_trash_transactions(state)
            self.assertEqual(inspected1['resumable'], [])
            self.assertTrue(any(w['code'] == 'invalid_gc_trash_manifest' for w in inspected1['warnings']))
            plan1 = build_gc_plan(state, keep_runs=0, only=['trash'])
            self.assertEqual(plan1['gc']['counts']['resume_purge'], 0)

            # 2) Forged category='sources' with runs original_path -> rejected as identity mismatch
            m2 = json.loads(json.dumps(orig_manifest))
            m2['entries'][0]['category'] = 'sources'
            atomic_write(tx.manifest_path, (json.dumps(m2, indent=2) + '\n').encode(), 0o600)
            inspected2 = inspect_trash_transactions(state)
            self.assertEqual(inspected2['resumable'], [])
            self.assertTrue(any(w['code'] == 'invalid_gc_trash_manifest' for w in inspected2['warnings']))

            # 3) Mismatched trash_name suffix -> rejected
            m3 = json.loads(json.dumps(orig_manifest))
            m3['entries'][0]['trash_name'] = '0001-different'
            atomic_write(tx.manifest_path, (json.dumps(m3, indent=2) + '\n').encode(), 0o600)
            inspected3 = inspect_trash_transactions(state)
            self.assertEqual(inspected3['resumable'], [])
            self.assertTrue(any(w['code'] == 'invalid_gc_trash_manifest' for w in inspected3['warnings']))
            self.assertTrue((tx.tx_dir / f'0001-{run_a}').is_dir())
        finally:
            fixture.tearDown()

    def test_managed_baseline_run_without_after_still_protected_and_mismatched_after_blocked(self):
        """M1 Review Round-3 P0-2: expected_after fallback protects current deployment; mismatched after blocks GC."""
        # 1) Real deployment with `after` removed (valid `expected_after` kept) -> rollback works AND GC protects it!
        fixture1 = manager_fixtures.ManagerTests()
        fixture1.setUp()
        try:
            fixture1.native(value={'model': 'old'})
            with patch('claude_config.core.journal.current_owner', return_value=_exited_owner()):
                apply_res = fixture1.manager().plan().apply(fixture1.state)
            run_a_dir = Path(apply_res['recovery']).parent
            run_a = run_a_dir.name

            jpath = run_a_dir / 'journal.json'
            data = json.loads(jpath.read_bytes())
            for op in data['operations']:
                op.pop('after', None)
            data['events'] = {'count': 0, 'digest': '0' * 64}
            atomic_write(run_a_dir / 'events.jsonl', b'', 0o600)
            atomic_write(jpath, (json.dumps(data, sort_keys=True, separators=(',', ':')) + '\n').encode(), 0o600)

            self.assertTrue(rollback_plan(fixture1.manager(), run_a).report['ready'])

            gc_plan = build_gc_plan(fixture1.state, keep_runs=0, only=['runs'])
            self.assertTrue(gc_plan['ready'])
            self.assertEqual(gc_plan['gc']['counts']['delete_runs'], 0)
            self.assertTrue(run_a_dir.is_dir())
        finally:
            fixture1.tearDown()

        # 2) Mismatched `after.sha256` vs `expected_after.sha256` -> recovery rejects AND GC blocks deletion!
        fixture2 = manager_fixtures.ManagerTests()
        fixture2.setUp()
        try:
            fixture2.native(value={'model': 'old'})
            with patch('claude_config.core.journal.current_owner', return_value=_exited_owner()):
                apply_res = fixture2.manager().plan().apply(fixture2.state)
            run_a_dir = Path(apply_res['recovery']).parent

            jpath = run_a_dir / 'journal.json'
            data = json.loads(jpath.read_bytes())
            for op in data['operations']:
                if isinstance(op.get('after'), dict) and op['after'].get('exists'):
                    op['after']['sha256'] = ('f' if op['after']['sha256'][0] != 'f' else '0') + op['after']['sha256'][1:]
                    break
            data['events'] = {'count': 0, 'digest': '0' * 64}
            atomic_write(run_a_dir / 'events.jsonl', b'', 0o600)
            atomic_write(jpath, (json.dumps(data, sort_keys=True, separators=(',', ':')) + '\n').encode(), 0o600)

            gc_plan = build_gc_plan(fixture2.state, keep_runs=0, only=['runs'])
            self.assertFalse(gc_plan['ready'])
            self.assertEqual(gc_plan['gc']['counts']['delete_runs'], 0)
        finally:
            fixture2.tearDown()

    def test_pending_registry_blocks_resume_purge_of_staged_run(self):
        """M1 Review Round-3 P1-1: global pending.json referencing staged run A must block --only trash."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            global_root = Path(tmp) / 'global-exec'
            global_root.mkdir()
            run_a = _make_run(state, 'd1' * 16, created_at='2026-01-01T00:00:00+00:00')
            fpa, _, sza = directory_content_sha256(run_a)

            tx = TrashTransaction(state, 'd' * 64, [{
                'category': 'runs',
                'path': str(run_a),
                'relative_path': f'runs/{run_a.name}',
                'logical_bytes': sza,
                'fingerprint': fpa,
            }])
            tx.begin()
            tx.stage_entry(0)
            m = json.loads(tx.manifest_path.read_bytes())
            m['owner'] = _exited_owner()
            atomic_write(tx.manifest_path, (json.dumps(m, indent=2) + '\n').encode(), 0o600)

            # Register staged run A's original journal path in pending.json
            (global_root / 'pending.json').write_text(
                json.dumps({'/tmp/scope-a': [str((run_a / 'journal.json').resolve())]}),
                encoding='utf-8',
            )

            plan = build_gc_plan(state, keep_runs=0, only=['trash'], global_root=global_root)
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['resume_purge'], 0)
            self.assertTrue(any(b['code'] == 'trash_entry_required_by_existing_run' for b in plan['blockers']))
            self.assertTrue((tx.tx_dir / f'0001-{run_a.name}').is_dir())

    def test_partial_rmtree_failure_during_resume_purge_reports_partial_not_failed(self):
        """M1 Review Round-3 P1-3: deleting 1 file inside rmtree then raising OSError must report partial."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            run_id = 'e1' * 16
            run_dir = _make_run(
                state,
                run_id,
                operations=[{'path': '/tmp/x', 'owner': 'agent-settings', 'status': 'applied'}],
                backups={'0.before': b'important-backup-data-1234567890'},
            )
            fp, _, size = directory_content_sha256(run_dir)
            tx = TrashTransaction(state, 'e' * 64, [{
                'category': 'runs',
                'path': str(run_dir),
                'relative_path': f'runs/{run_id}',
                'logical_bytes': size,
                'fingerprint': fp,
            }])
            tx.begin()
            tx.stage_entry(0)
            m = json.loads(tx.manifest_path.read_bytes())
            m['owner'] = _exited_owner()
            atomic_write(tx.manifest_path, (json.dumps(m, indent=2) + '\n').encode(), 0o600)

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code = cli_entry.main(['gc', '--state-dir', str(state), '--only', 'trash', '--format', 'json'])
            self.assertEqual(code, 0)
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            def partial_rmtree(path):
                backup_file = Path(path) / '0.before'
                if backup_file.exists():
                    backup_file.unlink()
                raise OSError('simulated mid-rmtree disk error')

            out_exec = io.StringIO()
            with patch('claude_config.core.gc_trash.shutil.rmtree', side_effect=partial_rmtree), redirect_stdout(out_exec):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'trash',
                    '--write', '--expect-plan-id', plan_id, '--format', 'json',
                ])
            self.assertEqual(code, 2, out_exec.getvalue())
            res = json.loads(out_exec.getvalue())
            self.assertEqual(res['execution']['status'], 'partial')
            self.assertEqual(len(res['results']), 1)
            self.assertEqual(res['results'][0]['status'], 'started')
            self.assertEqual(res['results'][0]['durability'], 'partial_delete')
            self.assertEqual(res['execution']['result_counts'], {'started': 1})
            self.assertGreater(res['gc']['reclaimed_bytes'], 0)
            self.assertFalse((tx.tx_dir / f'0001-{run_id}' / '0.before').exists())

    def test_trash_resume_purge_fail_closed_on_non_resumable_corrupt_or_non_terminal_staged_runs(self):
        """Adversarial P0-1: non-resumable tx, unreadable staged dependency, unmatched managed, or running staged run blocks purge."""
        # 1) Non-resumable conflicted tx1 holding B blocks resumable tx2 holding A
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            ra = _make_run(state, 'a1' * 16)
            rb = _make_run(state, 'b1' * 16, operations=[{'path': str((ra / 'journal.json').resolve()), 'owner': 'recovery-run-status', 'status': 'applied'}])
            _make_run(state, 'c1' * 16, operations=[{'path': str((rb / 'journal.json').resolve()), 'owner': 'recovery-run-status', 'status': 'applied'}])

            fpa, _, sza = directory_content_sha256(ra)
            fpb, _, szb = directory_content_sha256(rb)
            tx1 = TrashTransaction(state, '1' * 64, [{'category': 'runs', 'path': str(rb), 'relative_path': f'runs/{rb.name}', 'logical_bytes': szb, 'fingerprint': fpb}])
            tx1.begin(); tx1.stage_entry(0)
            m1 = json.loads(tx1.manifest_path.read_bytes()); m1['owner'] = _exited_owner()
            atomic_write(tx1.manifest_path, (json.dumps(m1) + '\n').encode(), 0o600)
            (tx1.tx_dir / 'stray.txt').write_text('x', encoding='utf-8')  # makes tx1 conflicted/non-resumable

            tx2 = TrashTransaction(state, '2' * 64, [{'category': 'runs', 'path': str(ra), 'relative_path': f'runs/{ra.name}', 'logical_bytes': sza, 'fingerprint': fpa}])
            tx2.begin(); tx2.stage_entry(0)
            m2 = json.loads(tx2.manifest_path.read_bytes()); m2['owner'] = _exited_owner()
            atomic_write(tx2.manifest_path, (json.dumps(m2) + '\n').encode(), 0o600)

            plan = build_gc_plan(state, keep_runs=0, only=['trash'])
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['resume_purge'], 0)
            self.assertTrue(any(b['code'] == 'non_resumable_trash_blocks_run_purge' for b in plan['blockers']))

        # 2) Intact staged run with status='running' -> blocked from resume_purge
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r_run = _make_run(state, 'a2' * 16, status='running')
            fp, _, sz = directory_content_sha256(r_run)
            tx = TrashTransaction(state, '3' * 64, [{'category': 'runs', 'path': str(r_run), 'relative_path': f'runs/{r_run.name}', 'logical_bytes': sz, 'fingerprint': fp}])
            tx.begin(); tx.stage_entry(0)
            m = json.loads(tx.manifest_path.read_bytes()); m['owner'] = _exited_owner()
            atomic_write(tx.manifest_path, (json.dumps(m) + '\n').encode(), 0o600)

            plan = build_gc_plan(state, keep_runs=0, only=['trash'])
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['resume_purge'], 0)
            self.assertTrue(any(b['code'] == 'unsafe_staged_run_blocks_purge' for b in plan['blockers']))

        # 3) Partial staged run B (missing journal) required by live C blocks resumable tx2 (A)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            ra = _make_run(state, 'a3' * 16)
            rb = _make_run(state, 'b3' * 16)
            _make_run(state, 'c3' * 16, operations=[{'path': str((rb / 'journal.json').resolve()), 'owner': 'recovery-run-status', 'status': 'applied'}])
            fpa, _, sza = directory_content_sha256(ra)
            fpb, _, szb = directory_content_sha256(rb)
            tx1 = TrashTransaction(state, '4' * 64, [{'category': 'runs', 'path': str(rb), 'relative_path': f'runs/{rb.name}', 'logical_bytes': szb, 'fingerprint': fpb}])
            tx1.begin(); tx1.stage_entry(0)
            (tx1.tx_dir / f'0001-{rb.name}' / 'journal.json').unlink()
            m1 = json.loads(tx1.manifest_path.read_bytes()); m1['owner'] = _exited_owner(); m1['entries'][0]['state'] = 'deleting'
            atomic_write(tx1.manifest_path, (json.dumps(m1) + '\n').encode(), 0o600)

            tx2 = TrashTransaction(state, '5' * 64, [{'category': 'runs', 'path': str(ra), 'relative_path': f'runs/{ra.name}', 'logical_bytes': sza, 'fingerprint': fpa}])
            tx2.begin(); tx2.stage_entry(0)
            m2 = json.loads(tx2.manifest_path.read_bytes()); m2['owner'] = _exited_owner()
            atomic_write(tx2.manifest_path, (json.dumps(m2) + '\n').encode(), 0o600)

            plan = build_gc_plan(state, keep_runs=0, only=['trash'])
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['resume_purge'], 0)
            self.assertTrue(any(b['code'] == 'unreadable_staged_dependency_blocks_purge' for b in plan['blockers']))

    def test_missing_runs_dir_resolves_alias_for_pending_registry_and_rejects_file_at_runs(self):
        """Adversarial P0-2: missing runs/ under /tmp alias still blocks via pending.json; regular file at runs blocks."""
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            # Deliberately use unresolved /tmp/... lexical path
            state = Path('/tmp') / Path(tmp).name / '.state'
            global_root = Path(tmp) / 'global-exec'
            global_root.mkdir()
            ra = _make_run(state, 'a4' * 16)
            fpa, _, sza = directory_content_sha256(ra)
            tx = TrashTransaction(state, '6' * 64, [{'category': 'runs', 'path': str(ra), 'relative_path': f'runs/{ra.name}', 'logical_bytes': sza, 'fingerprint': fpa}])
            tx.begin(); tx.stage_entry(0)
            m = json.loads(tx.manifest_path.read_bytes()); m['owner'] = _exited_owner()
            atomic_write(tx.manifest_path, (json.dumps(m) + '\n').encode(), 0o600)
            # Remove runs/ directory completely; register canonical /private/tmp/... path in pending.json
            (state / 'runs').rmdir()
            canonical_journal = str(state.resolve() / 'runs' / ra.name / 'journal.json')
            (global_root / 'pending.json').write_text(json.dumps({'/tmp/scope-a': [canonical_journal]}), encoding='utf-8')

            plan = build_gc_plan(state, keep_runs=0, only=['trash'], global_root=global_root)
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['resume_purge'], 0)
            self.assertTrue(any(b['code'] == 'trash_entry_required_by_existing_run' for b in plan['blockers']))

            # Regular file at state/runs must fail-closed
            (state / 'runs').write_text('not a dir', encoding='utf-8')
            plan2 = build_gc_plan(state, keep_runs=0, only=['trash'], global_root=global_root)
            self.assertFalse(plan2['ready'])
            self.assertEqual(plan2['gc']['counts']['resume_purge'], 0)

    def test_broken_symlink_in_trash_raises_and_preserves_manifest(self):
        """Adversarial P1-1: broken symlink at trash_path must fail before deleting manifest.json."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r = _make_run(state, 'a5' * 16)
            fp, _, sz = directory_content_sha256(r)
            tx = TrashTransaction(state, '7' * 64, [{'category': 'runs', 'path': str(r), 'relative_path': f'runs/{r.name}', 'logical_bytes': sz, 'fingerprint': fp}])
            tx.begin()
            trash_path = tx.stage_entry(0)
            shutil.rmtree(trash_path)
            trash_path.symlink_to(Path(tmp) / 'nonexistent-target')
            with self.assertRaises(PlanStale):
                tx.purge_staged()
            self.assertTrue(tx.manifest_path.is_file())

    def test_corrupt_native_plugin_row_and_invalid_backup_field_block_runs_gc(self):
        """Adversarial P1-2: malformed native-plugin row and non-string/escaping backup field must block runs GC."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r1 = _make_run(state, 'a6' * 16)
            j1 = json.loads((r1 / 'journal.json').read_bytes())
            j1['operations'] = [{'step': 0, 'kind': 'native-plugin', 'status': 'applied', 'definition': {}, 'before': {}}]
            j1['events'] = {'count': 0, 'digest': '0' * 64}
            atomic_write(r1 / 'events.jsonl', b'', 0o600)
            atomic_write(r1 / 'journal.json', (json.dumps(j1) + '\n').encode(), 0o600)
            p1 = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(p1['ready'])
            self.assertEqual(p1['gc']['counts']['delete_runs'], 0)

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r2 = _make_run(state, 'a7' * 16, operations=[{'path': '/tmp/x', 'owner': 'agent-settings', 'status': 'applied', 'backup': 12345}])
            p2 = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(p2['ready'])
            self.assertEqual(p2['gc']['counts']['delete_runs'], 0)

    def test_invalid_expect_plan_id_never_writes_report_or_sets_execution_started(self):
        """Adversarial P1-3: invalid --expect-plan-id must not mutate .state/reports/ or invalidate pending plan_id."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            _make_old_report(state, 'a8' * 16, days_old=40)
            _make_old_report(state, 'a9' * 16, days_old=40)
            before_files = sorted(p.name for p in (state / 'reports').iterdir())
            p1 = build_gc_plan(state, keep_reports=1, max_report_age_days=0, only=['reports'])

            out = io.StringIO()
            with redirect_stdout(out):
                code = cli_entry.main([
                    'gc', '--state-dir', str(state), '--only', 'reports',
                    '--keep-reports', '1', '--max-report-age-days', '0',
                    '--write', '--expect-plan-id', 'not-hex', '--format', 'json',
                ])
            self.assertNotEqual(code, 0)
            res = json.loads(out.getvalue())
            self.assertFalse(res['execution']['started'])
            after_files = sorted(p.name for p in (state / 'reports').iterdir())
            self.assertEqual(before_files, after_files)
            p2 = build_gc_plan(state, keep_reports=1, max_report_age_days=0, only=['reports'])
            self.assertEqual(p1['plan_id'], p2['plan_id'])

    def test_timezone_offset_sorting_keeps_newer_utc_run_and_rejects_bool_schema_version(self):
        """Adversarial P1-4 + hardening: UTC-aware timestamp sorting keeps newer run; bool schema_version rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            # 10:00+08:00 == 02:00 UTC (older); 05:00+00:00 == 05:00 UTC (newer)
            r_older = _make_run(state, '10' * 16, created_at='2026-01-01T10:00:00+08:00')
            r_newer = _make_run(state, '20' * 16, created_at='2026-01-01T05:00:00+00:00')

            plan = build_gc_plan(state, keep_runs=1, only=['runs'])
            self.assertTrue(plan['ready'])
            delete_ids = {a['run_id'] for a in plan['gc']['actions'] if a['category'] == 'runs'}
            self.assertEqual(delete_ids, {r_older.name})
            self.assertNotIn(r_newer.name, delete_ids)

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            r = _make_run(state, '30' * 16)
            j = json.loads((r / 'journal.json').read_bytes())
            j['schema_version'] = True
            atomic_write(r / 'journal.json', (json.dumps(j) + '\n').encode(), 0o600)
            plan = build_gc_plan(state, keep_runs=0, only=['runs'])
            self.assertFalse(plan['ready'])
            self.assertEqual(plan['gc']['counts']['delete_runs'], 0)

    def test_mid_execution_file_injected_into_staged_run_or_trash_aborts_with_plan_stale(self):
        """9fc9dc3 Review Blocker 4 (race_runs & race_trash): file added before rmtree aborts with PlanStale and preserves manifest."""
        from claude_config.core import gc_trash as gt

        # 1) race_runs: inject unreviewed file right after stage_entry() sets state='staged'
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            _make_run(state, '11' * 16, backups={'0.before': b'was file'})
            _make_run(state, '22' * 16)
            kw = dict(only=['runs'], keep_runs=0)
            plan = build_gc_plan(state, **kw)
            self.assertTrue(plan['ready'])

            real_write = gt.atomic_write
            injected = []

            def mutate_runs(where, content, *a, **kw_inner):
                real_write(where, content, *a, **kw_inner)
                if Path(where).name == 'manifest.json' and not injected:
                    manifest = json.loads(content)
                    row = manifest['entries'][0]
                    if row['state'] == 'staged':
                        extra = Path(where).parent / row['trash_name'] / 'added-after-preview'
                        extra.write_text('unreviewed', encoding='utf-8')
                        injected.append((extra, Path(where)))

            with patch.object(gt, 'atomic_write', mutate_runs):
                with self.assertRaises(PlanStale):
                    execute_gc_plan(state, expect_plan_id=plan['plan_id'], **kw)
            self.assertEqual(len(injected), 1)
            self.assertTrue(injected[0][0].is_file())
            self.assertTrue(injected[0][1].is_file())

        # 2) race_trash (both intact 'staged' AND partial 'deleting' entries)
        for entry_state in ('staged', 'deleting'):
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / '.state'
                tx, _, trash_dir = self._setup_staged_tx(state, 'a' * 32, entry_state=entry_state)
                if entry_state == 'deleting':
                    # Simulate partial deletion by removing one file before preview
                    (trash_dir / '0.before').unlink()
                kw = dict(only=['trash'], keep_runs=0)
                plan = build_gc_plan(state, **kw)
                self.assertTrue(plan['ready'], plan['blockers'])

                real_write = gt.atomic_write
                injected = []

                def mutate_trash(where, content, *a, **kw_inner):
                    real_write(where, content, *a, **kw_inner)
                    if Path(where).name == 'manifest.json' and not injected:
                        manifest = json.loads(content)
                        row = manifest['entries'][0]
                        if manifest['status'] == 'purging':
                            extra = Path(where).parent / row['trash_name'] / 'added-after-preview'
                            extra.write_text('unreviewed', encoding='utf-8')
                            injected.append((extra, Path(where)))

                with patch.object(gt, 'atomic_write', mutate_trash):
                    with self.assertRaises(PlanStale):
                        execute_gc_plan(state, expect_plan_id=plan['plan_id'], **kw)
                self.assertEqual(len(injected), 1)
                self.assertTrue(injected[0][0].is_file())
                self.assertTrue(injected[0][1].is_file())

    def test_ten_thousand_entry_trash_manifest_round_trips_cleanly(self):
        """9fc9dc3 Review Regression 6 (scale): 5-digit trash_name index (10000-...) passes validate_manifest."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            tx = TrashTransaction(
                state,
                'a' * 64,
                [
                    {
                        'category': 'runs',
                        'path': str(state / 'runs' / f'{k:032x}'),
                        'relative_path': f'runs/{k:032x}',
                        'logical_bytes': 0,
                        'fingerprint': 'a' * 64,
                    }
                    for k in range(1, 10001)
                ],
            )
            tx.begin()
            tx.manifest['owner'] = _exited_owner()
            tx._save_manifest()
            self.assertTrue(tx.manifest['entries'][-1]['trash_name'].startswith('10000-'))
            validate_manifest(tx.manifest, tx.tx_id, state)
            info = inspect_trash_transactions(state)
            self.assertFalse(any(w['code'] == 'invalid_gc_trash_manifest' for w in info['warnings']), info['warnings'])

    def test_permission_denied_unreadable_remaining_tree_reports_zero_reclaimed_and_unknown_durability(self):
        """9fc9dc3 Review Regression 7 (denied): unreadable remaining tree must not fabricate reclaimed_bytes."""
        from claude_config.core import gc_trash as gt

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            _, _, trash_path = self._setup_staged_tx(state, 'a' * 32, entry_state='staged')
            size_before = directory_content_sha256(trash_path)[2]
            self.assertGreater(size_before, 0)

            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                rc_prev = cli_entry.main(['gc', '--state-dir', str(state), '--only', 'trash', '--format', 'json'])
            self.assertEqual(rc_prev, 0, out_prev.getvalue())
            plan_id = json.loads(out_prev.getvalue())['plan_id']

            def fail_and_lock(p, *a, **kw):
                Path(p).chmod(0)
                raise PermissionError('permission denied')

            out_exec = io.StringIO()
            try:
                with patch.object(gt.shutil, 'rmtree', side_effect=fail_and_lock), redirect_stdout(out_exec):
                    rc_exec = cli_entry.main([
                        'gc', '--state-dir', str(state), '--only', 'trash',
                        '--write', '--expect-plan-id', plan_id, '--format', 'json',
                    ])
            finally:
                trash_path.chmod(0o700)

            self.assertEqual(rc_exec, 2, out_exec.getvalue())
            rep = json.loads(out_exec.getvalue())
            self.assertEqual(rep['gc']['reclaimed_bytes'], 0)
            self.assertEqual(rep['results'][0]['durability'], 'partial_delete_unknown')
            self.assertEqual(directory_content_sha256(trash_path)[2], size_before)

    def test_partial_deleting_entry_with_increased_size_is_flagged_as_conflict(self):
        """Independent Audit P2-2: state='deleting' directory whose size grew above logical_bytes must conflict, not resume."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / '.state'
            tx, _, trash_path = self._setup_staged_tx(state, 'b' * 32, entry_state='deleting')
            # Inject extra bytes so current_bytes > row['logical_bytes']
            (trash_path / 'unexpected-added-file.txt').write_text('x' * 2048, encoding='utf-8')
            info = inspect_trash_transactions(state)
            self.assertEqual(info['resumable'], [])
            self.assertTrue(any(
                w['code'] == 'gc_trash_conflict' and 'partial_trash_size_increased' in w['reason']
                for w in info['warnings']
            ), info['warnings'])
            plan = build_gc_plan(state, only=['trash'])
            self.assertEqual(plan['gc']['counts']['resume_purge'], 0)


if __name__ == '__main__':
    unittest.main()
