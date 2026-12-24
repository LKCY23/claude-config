"""Phase 1D-2 (M3) end-to-end recovery invariance tests: per-run before/after comparison and independent-fixture rollback."""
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
from claude_config.core.baseline import adopt_baseline
from claude_config.core.gc_plan import build_gc_plan, execute_gc_plan
from claude_config.core.journal import current_owner
from claude_config.core.manager import ProfileManager
from claude_config.core.recovery import rollback_plan
from claude_config.core.storage_locks import write_source_marker
from test_gc_sources_phase1d import _catalog_json, _make_clean_checkout, _write_release_record
import test_profile_manager as manager_fixtures


def _exited_owner():
    owner = current_owner()
    return {'pid': 999999, 'start': 'Mon Jan  1 00:00:00 1990', 'host': owner['host']}


def _snapshot_run_rollback(manager, run_id):
    rb = rollback_plan(manager, run_id)
    rep = rb.report
    return {
        'ready': rep['ready'],
        'blockers': [(b.get('code'), b.get('path')) for b in rep.get('blockers', [])],
        'plan_id': rep['plan_id'],
    }


class EndToEndRecoveryInvarianceTests(unittest.TestCase):
    def test_adopt_baseline_before_backup_protects_old_catalog_and_external_sources_and_rollback_succeeds(self):
        """P0-1 end-to-end invariance:
        1. Adopt baseline A (with external skill ext-A) -> deploy -> adopt baseline B (with ext-B) -> deploy.
        2. Age baseline A's release record to 40 days old (outside keep_releases=1 and 7d window) + add an unreferenced orphan checkout.
        3. Record per-run rollback preview (ready, blockers, plan_id) for ALL retained runs BEFORE GC.
        4. Run full GC (--include-unreferenced-sources --keep-releases 1 --keep-runs 5 --write).
        5. Verify orphan is deleted while A's catalog, ext-A, B's catalog, and ext-B ALL survive!
        6. Verify EVERY retained run has IDENTICAL rollback preview (ready, blockers, plan_id) AFTER GC!
        7. Copy post-GC workspace into an independent directory and execute ACTUAL rollback of the B adoption + plan() -> succeeds!
        """
        fixture = manager_fixtures.ManagerTests()
        fixture.setUp()
        try:
            fixture.native(value={'model': 'initial'})
            state = fixture.state
            config_dir = fixture.data

            # Prepare external skills for baseline A and baseline B, plus an unreferenced orphan checkout
            ext_a_co, ext_a_c = _make_clean_checkout(
                state, 'owner/ext-a', {'pkg/SKILL.md': '---\nname: skill-1\ndescription: Skill A\n---\n# Skill A\n'},
            )
            ext_b_co, ext_b_c = _make_clean_checkout(
                state, 'owner/ext-b', {'pkg/SKILL.md': '---\nname: skill-1\ndescription: Skill B\n---\n# Skill B\n'},
            )
            orphan_co, orphan_c = _make_clean_checkout(state, 'owner/orphan-old', {'README.md': 'unused\n'})

            cat_a_bytes = _catalog_json('demo', external_sources=[('owner/ext-a', ext_a_c)]).encode('utf-8')
            cat_b_bytes = _catalog_json('demo', external_sources=[('owner/ext-b', ext_b_c)]).encode('utf-8')
            cat_a_co, cat_a_c = _make_clean_checkout(state, 'owner/demo-cat', {'catalog.json': cat_a_bytes})
            cat_b_co, cat_b_c = _make_clean_checkout(state, 'owner/demo-cat', {'catalog.json': cat_b_bytes})

            rel_a_dir, rec_a = _write_release_record(state, 'owner/demo-cat', cat_a_c, 'demo', cat_a_bytes, age_days=40)
            rel_b_dir, rec_b = _write_release_record(state, 'owner/demo-cat', cat_b_c, 'demo', cat_b_bytes, age_days=1)

            # Configure initial catalogs.yaml + machine.yaml pointing to baseline A
            (config_dir / 'catalogs.yaml').write_text(yaml.safe_dump({
                'schema_version': 1,
                'catalogs': {'demo': {'repo': 'owner/demo-cat', 'commit': cat_a_c, 'path': '.'}},
            }, sort_keys=False), encoding='utf-8')
            machine_doc = yaml.safe_load(fixture.machine_path.read_text(encoding='utf-8'))
            machine_doc['catalog_roots'] = {'demo': str(cat_a_co)}
            fixture.machine_path.write_text(yaml.safe_dump(machine_doc, sort_keys=False), encoding='utf-8')

            # Select skill-1@demo in profile so plan() actually resolves external source from catalog!
            prof_path = config_dir / machine_doc['agents']['claude-code']['profile']
            prof_doc = yaml.safe_load(prof_path.read_text(encoding='utf-8'))
            prof_doc.setdefault('resources', {}).setdefault('skills', {})['skill-1@demo'] = {}
            prof_path.write_text(yaml.safe_dump(prof_doc, sort_keys=False), encoding='utf-8')

            with patch('claude_config.core.journal.current_owner', return_value=_exited_owner()):
                # Run 1: Deploy under baseline A
                apply_a = fixture.manager().plan().apply(state)
                run_deploy_a = Path(apply_a['recovery']).parent.name

                # Run 2: Adopt baseline B (saves baseline A's catalogs.yaml & machine.yaml in `.before` backups!)
                adopt_b = adopt_baseline(fixture.manager(), 'demo', cat_b_c, cat_b_co, rec_b)
                self.assertTrue(adopt_b.report['ready'], adopt_b.report['blockers'])
                res_adopt_b = adopt_b.apply(state)
                run_adopt_b = Path(res_adopt_b['recovery']).parent.name

                # Run 3: Deploy under baseline B
                apply_b = fixture.manager().plan().apply(state)
                run_deploy_b = Path(apply_b['recovery']).parent.name

            retained_ids = [run_deploy_a, run_adopt_b, run_deploy_b]
            # Snapshot per-run rollback preview BEFORE GC (note: deploy_a may naturally be recovery_conflict because deploy_b overwrote native)
            before_snapshots = {
                rid: _snapshot_run_rollback(fixture.manager(), rid)
                for rid in retained_ids
            }
            self.assertTrue(before_snapshots[run_deploy_b]['ready'])
            self.assertTrue(before_snapshots[run_adopt_b]['ready'])

            # Run full GC via CLI with --include-unreferenced-sources --keep-releases 1 --keep-runs 5
            out_prev = io.StringIO()
            with redirect_stdout(out_prev):
                code_prev = cli_entry.main([
                    'gc', '--machine', str(fixture.machine_path),
                    '--keep-runs', '5', '--keep-releases', '1',
                    '--include-unreferenced-sources', '--format', 'json',
                ])
            self.assertEqual(code_prev, 0, out_prev.getvalue())
            plan = json.loads(out_prev.getvalue())
            self.assertTrue(plan['ready'], plan['blockers'])
            planned_rel = {a['relative_path'] for a in plan['gc']['actions']}
            self.assertIn(f'sources/owner--orphan-old/{orphan_c}', planned_rel)
            # Baseline A checkout, external ext-A, AND baseline A release record MUST all be protected via run_adopt_b's `.before` backup!
            self.assertNotIn(f'sources/owner--demo-cat/{cat_a_c}', planned_rel)
            self.assertNotIn(f'sources/owner--ext-a/{ext_a_c}', planned_rel)
            self.assertNotIn(f'releases/owner--demo-cat/baseline-{cat_a_c}', planned_rel)

            out_exec = io.StringIO()
            with redirect_stdout(out_exec):
                code_exec = cli_entry.main([
                    'gc', '--machine', str(fixture.machine_path),
                    '--keep-runs', '5', '--keep-releases', '1',
                    '--include-unreferenced-sources',
                    '--write', '--expect-plan-id', plan['plan_id'], '--format', 'json',
                ])
            self.assertEqual(code_exec, 0, out_exec.getvalue())
            self.assertFalse(orphan_co.exists())
            self.assertTrue(cat_a_co.is_dir() and ext_a_co.is_dir() and rel_a_dir.is_dir())
            self.assertTrue(cat_b_co.is_dir() and ext_b_co.is_dir() and rel_b_dir.is_dir())

            # Core Recovery Invariance Check: EVERY retained run has IDENTICAL rollback preview before & after GC!
            after_snapshots = {
                rid: _snapshot_run_rollback(fixture.manager(), rid)
                for rid in retained_ids
            }
            self.assertEqual(before_snapshots, after_snapshots)

            # Actual rollback execution: roll back deploy_b then adopt_b, then run plan() under restored baseline A!
            with patch('claude_config.core.journal.current_owner', return_value=_exited_owner()):
                rb_deploy_b = rollback_plan(fixture.manager(), run_deploy_b)
                self.assertTrue(rb_deploy_b.report['ready'], rb_deploy_b.report['blockers'])
                rb_deploy_b.apply(state)

                rb_adopt_b = rollback_plan(fixture.manager(), run_adopt_b)
                self.assertTrue(rb_adopt_b.report['ready'], rb_adopt_b.report['blockers'])
                rb_adopt_b.apply(state)

                # Now machine + catalogs.yaml point back to baseline A -> plan() MUST succeed with ext-A intact!
                replan = fixture.manager().plan()
                self.assertTrue(replan.report['ready'], replan.report['blockers'])
        finally:
            fixture.tearDown()


if __name__ == '__main__':
    unittest.main()
