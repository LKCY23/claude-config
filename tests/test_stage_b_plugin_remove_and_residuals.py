"""Stage B regression tests: Claude Code plugin remove + rollback and hard-gated residuals list/forget."""
from copy import deepcopy
import contextlib
import io
import json
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from claude_config.cli import main as cli_main
from claude_config.core.gc_plan import build_gc_plan
from claude_config.core.native_plugins import PluginOperation
from claude_config.core.plugin_manager import PluginManager
from claude_config.core.recovery import rollback_plan
from claude_config.core.registrations import claude_user_config
from claude_config.core.residuals import forget_residual_plan, list_residuals
from claude_config.core.run_reconciliation import reconcile_plan
from claude_config.core.schema import SchemaError
from claude_config.core.transaction import atomic_write
from claude_config.plugin import main as plugin_main
from claude_config.residuals_cmd import main as residuals_main
from test_profile_plugins import FakeInstaller
from test_profile_resources import ResourceFixture, run_git


class StageBClaudePluginRemoveTests(ResourceFixture):
    def setUp(self):
        super().setUp()
        self.installer = FakeInstaller()
        installer = self.installer
        self.mock_native = patch.object(PluginOperation, '_call', lambda op, args, work: installer(op, args, work))
        self.mock_native.start()
        self.addCleanup(self.mock_native.stop)
        self.plugin_root = self.add('tiny', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'tiny', 'version': '1.0.0'}),
            'body.txt': 'one',
        }, '.claude-plugin/plugin.json')
        self.commit = self.save()
        self.profile_path = self.data / self.machine['agents']['claude-code']['profile']
        self.lock = self.profile_path.with_suffix('.plugins.lock.yaml')
        self.local_pins = self.state / 'local-pins.yaml'

    def fetch(self, root, repo, commit):
        if root.exists():
            return False
        root.parent.mkdir(parents=True, exist_ok=True)
        run_git(self.root, 'clone', '--no-hardlinks', str(self.repo), str(root))
        run_git(root, 'remote', 'set-url', 'origin', 'https://github.com/' + repo + '.git')
        run_git(root, 'checkout', '--detach', commit)
        return True

    def service(self):
        return PluginManager(self.manager(), fetcher=self.fetch)

    def install(self, ref='tiny', **kwargs):
        plan = self.service().plan('install', ref, **kwargs)
        self.assertTrue(plan.report['ready'], plan.report['blockers'])
        plan.apply(self.state)
        return plan

    def update_tiny(self, version='2.0.0'):
        (self.plugin_root / '.claude-plugin/plugin.json').write_text(json.dumps({'name': 'tiny', 'version': version}))
        (self.plugin_root / 'body.txt').write_text('two-' + version)
        self.profile = yaml.safe_load(self.profile_path.read_text())
        return self.save()

    def managed(self):
        return json.loads(self.manager().state_path.read_text())

    def test_remove_sole_active_plugin_and_full_rollback_roundtrip(self):
        self.install('tiny')
        v2_commit = self.update_tiny('2.0.0')
        self.service().plan('upgrade', 'tiny', commit=v2_commit).apply(self.state)

        before_profile = self.profile_path.read_bytes()
        before_lock = self.lock.read_bytes()
        before_state = self.manager().state_path.read_bytes()
        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        manifest_path = Path(receipt['manifest'])
        before_manifest = manifest_path.read_bytes()
        known_path = self.native / 'plugins/known_marketplaces.json'
        inst_path = self.native / 'plugins/installed_plugins.json'
        cache_parent = self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny'
        self.assertTrue(cache_parent.exists())

        # Preview must be read-only
        preview = self.service().plan('remove', 'tiny')
        self.assertTrue(preview.report['ready'], preview.report['blockers'])
        self.assertTrue(any(c.get('name') == 'storage_reclamation_notice' for c in preview.report['checks']))
        self.assertEqual(self.profile_path.read_bytes(), before_profile)
        self.assertEqual(self.manager().state_path.read_bytes(), before_state)

        # Apply removal
        result = preview.apply(self.state)
        remove_run = Path(result['recovery']).parent.name
        self.assertNotIn('tiny@test', self.managed()['resources'])
        self.assertNotIn('tiny@test', (yaml.safe_load(self.profile_path.read_text()).get('resources') or {}).get('plugins', {}))
        self.assertNotIn('tiny@test', yaml.safe_load(self.lock.read_text()).get('plugins', {}))
        self.assertFalse(manifest_path.exists())
        self.assertFalse(cache_parent.exists())
        self.assertNotIn(receipt['marketplace'], json.loads(known_path.read_text()))
        self.assertNotIn(receipt['selector'], json.loads(inst_path.read_text())['plugins'])
        settings = json.loads(self.manager().native_path.read_text())
        self.assertNotIn(receipt['selector'], settings.get('enabledPlugins', {}))
        self.assertNotIn(receipt['marketplace'], settings.get('extraKnownMarketplaces', {}))
        for file_loc in json.loads(before_state)['resources']['tiny@test']['files']:
            self.assertFalse(Path(file_loc).exists())

        # Subsequent plan is ready and clean
        post_plan = self.manager().plan()
        self.assertTrue(post_plan.report['ready'], post_plan.report['blockers'])
        self.assertFalse(post_plan.native_operations)

        # GC runs/sources/baselines must accept native_plugin_remove journal cleanly
        gc_preview = build_gc_plan(self.state, machine_path=self.machine_path, only=('runs', 'sources', 'baselines'), include_unreferenced_sources=True)
        self.assertTrue(gc_preview['ready'], gc_preview.get('blockers'))

        # Rollback must restore EVERYTHING byte-for-byte (files first, native reinstall last)
        rb = rollback_plan(self.manager(), remove_run)
        self.assertTrue(rb.report['ready'], rb.report['blockers'])
        rb.apply(self.state)

        self.assertEqual(self.profile_path.read_bytes(), before_profile)
        self.assertEqual(self.lock.read_bytes(), before_lock)
        self.assertEqual(self.manager().state_path.read_bytes(), before_state)
        self.assertEqual(manifest_path.read_bytes(), before_manifest)
        self.assertIn(receipt['marketplace'], json.loads(known_path.read_text()))
        self.assertIn(receipt['selector'], json.loads(inst_path.read_text())['plugins'])
        self.assertTrue(cache_parent.exists())
        after_plan = self.manager().plan()
        self.assertTrue(after_plan.report['ready'], after_plan.report['blockers'])
        self.assertFalse(after_plan.native_operations)

    def test_remove_shared_marketplace_syncs_sibling_snapshot_and_allows_third_plugin(self):
        self.add('beta', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'beta', 'version': '1.0.0'}),
            'beta.txt': 'b',
        }, '.claude-plugin/plugin.json')
        self.add('gamma', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'gamma', 'version': '1.0.0'}),
            'gamma.txt': 'g',
        }, '.claude-plugin/plugin.json')
        self.profile['resources']['plugins'].pop('gamma@test')
        self.save()
        self.manager().plan().apply(self.state)

        before_state = self.manager().state_path.read_bytes()
        tiny_receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        beta_receipt = self.managed()['resources']['beta@test']['native']['plugin']
        self.assertEqual(tiny_receipt['marketplace'], beta_receipt['marketplace'])
        manifest_path = Path(tiny_receipt['manifest'])

        # Remove tiny while beta remains on shared marketplace
        result = self.service().plan('remove', 'tiny').apply(self.state)
        remove_run = Path(result['recovery']).parent.name

        state_after = self.managed()
        self.assertNotIn('tiny@test', state_after['resources'])
        self.assertIn('beta@test', state_after['resources'])
        self.assertTrue(manifest_path.exists())
        manifest_doc = json.loads(manifest_path.read_text())
        self.assertEqual([e['name'] for e in manifest_doc['plugins']], ['beta'])
        # Shared marketplace stays registered
        known = json.loads((self.native / 'plugins/known_marketplaces.json').read_text())
        self.assertIn(tiny_receipt['marketplace'], known)
        # Sibling manifest_snapshot MUST be updated to match new marketplace.json
        from claude_config.core.transaction import file_fingerprint
        self.assertEqual(
            state_after['resources']['beta@test']['native']['plugin']['manifest_snapshot'],
            file_fingerprint(manifest_path),
        )

        # Rollback restores tiny and beta's old manifest_snapshot cleanly
        rb = rollback_plan(self.manager(), remove_run)
        self.assertTrue(rb.report['ready'], rb.report['blockers'])
        rb.apply(self.state)
        self.assertEqual(self.manager().state_path.read_bytes(), before_state)

        # Remove tiny again, then install gamma on the SAME marketplace (P0-B2 regression!)
        self.service().plan('remove', 'tiny').apply(self.state)
        gamma_plan = self.service().plan('install', 'gamma')
        self.assertTrue(gamma_plan.report['ready'], gamma_plan.report['blockers'])
        gamma_plan.apply(self.state)
        self.assertEqual(
            sorted(e['name'] for e in json.loads(manifest_path.read_text())['plugins']),
            ['beta', 'gamma'],
        )

    def test_remove_inactive_plugin_still_installed_on_shared_marketplace(self):
        # Mirrors Mac mini sanctuary-translate@claudespace-personal scenario!
        self.add('beta', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'beta', 'version': '1.0.0'}),
            'beta.txt': 'b',
        }, '.claude-plugin/plugin.json')
        self.save()
        self.manager().plan().apply(self.state)

        # Unselect tiny -> becomes active=False in managed/*.json while still installed natively
        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['plugins'].pop('tiny@test')
        self.save_profile()
        self.manager().plan().apply(self.state)
        self.assertFalse(self.managed()['resources']['tiny@test']['active'])

        result = self.service().plan('remove', 'tiny').apply(self.state)
        remove_run = Path(result['recovery']).parent.name
        self.assertNotIn('tiny@test', self.managed()['resources'])
        self.assertIn('beta@test', self.managed()['resources'])
        # Subsequent full plan must succeed cleanly
        self.assertTrue(self.manager().plan().report['ready'])
        # Rollback restores active=False tiny + native install
        rb = rollback_plan(self.manager(), remove_run)
        self.assertTrue(rb.report['ready'], rb.report['blockers'])
        rb.apply(self.state)
        self.assertFalse(self.managed()['resources']['tiny@test']['active'])

    def test_remove_inactive_plugin_already_uninstalled_natively_uses_pure_file_cleanup(self):
        self.install('tiny', local_only=True)
        self.assertTrue(self.local_pins.exists())
        receipt = self.managed()['resources']['tiny@test']['native']['plugin']

        # Make tiny active=False
        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['plugins'].pop('tiny@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        # Simulate user manually uninstalling plugin & marketplace natively
        shutil.rmtree(self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny')
        inst_path = self.native / 'plugins/installed_plugins.json'
        inst = json.loads(inst_path.read_text())
        inst['plugins'].pop(receipt['selector'], None)
        inst_path.write_text(json.dumps(inst))
        known_path = self.native / 'plugins/known_marketplaces.json'
        known = json.loads(known_path.read_text())
        known.pop(receipt['marketplace'], None)
        known_path.write_text(json.dumps(known))
        settings = json.loads(self.manager().native_path.read_text())
        settings.get('enabledPlugins', {}).pop(receipt['selector'], None)
        settings.get('extraKnownMarketplaces', {}).pop(receipt['marketplace'], None)
        self.manager().native_path.write_text(json.dumps(settings))

        self.installer.calls.clear()
        plan = self.service().plan('remove', 'tiny')
        self.assertTrue(plan.report['ready'], plan.report['blockers'])
        self.assertFalse(plan.native_operations)
        plan.apply(self.state)
        self.assertEqual(self.installer.calls, [])
        self.assertNotIn('tiny@test', self.managed()['resources'])
        self.assertFalse(Path(receipt['manifest']).exists())
        self.assertFalse(self.local_pins.exists())

    def test_remove_preserves_marketplace_when_other_project_scope_plugin_uses_it_and_blocks_same_selector_project_scope(self):
        self.install('tiny')
        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        inst_path = self.native / 'plugins/installed_plugins.json'

        # Case 1: same selector also installed in project scope -> blocked!
        inst = json.loads(inst_path.read_text())
        inst['plugins'][receipt['selector']].append({
            'scope': 'project',
            'version': '1.0.0',
            'installPath': str(self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny/1.0.0'),
        })
        inst_path.write_text(json.dumps(inst))
        with self.assertRaisesRegex(SchemaError, 'non-user'):
            self.service().plan('remove', 'tiny')

        # Case 2: DIFFERENT plugin in project scope on same marketplace -> tiny removed, marketplace kept!
        inst['plugins'][receipt['selector']] = [r for r in inst['plugins'][receipt['selector']] if r['scope'] == 'user']
        inst['plugins']['other@' + receipt['marketplace']] = [{
            'scope': 'project',
            'version': '1.0.0',
            'installPath': str(self.native / 'plugins/cache' / receipt['marketplace'] / 'other/1.0.0'),
        }]
        inst_path.write_text(json.dumps(inst))
        plan = self.service().plan('remove', 'tiny')
        self.assertTrue(plan.report['ready'], plan.report['blockers'])
        plan.apply(self.state)
        self.assertNotIn('tiny@test', self.managed()['resources'])
        self.assertIn(receipt['marketplace'], json.loads((self.native / 'plugins/known_marketplaces.json').read_text()))
        self.assertTrue(Path(receipt['manifest']).exists())

    def test_remove_failure_midflight_unwinds_files_and_reinstalls_native_plugin(self):
        self.install('tiny')
        before_state = self.manager().state_path.read_bytes()
        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        plan = self.service().plan('remove', 'tiny')

        def failing_writer(path, content, mode=0o600):
            if path.resolve() == self.manager().state_path.resolve():
                raise OSError('simulated disk failure')
            atomic_write(path, content, mode)

        with self.assertRaises(OSError):
            plan.apply(self.state, writer=failing_writer)

        # Native plugin, marketplace, packages/, and managed state must all be restored!
        self.assertEqual(self.manager().state_path.read_bytes(), before_state)
        self.assertTrue(Path(receipt['manifest']).exists())
        inst = json.loads((self.native / 'plugins/installed_plugins.json').read_text())
        self.assertIn(receipt['selector'], inst['plugins'])
        self.assertTrue(self.manager().plan().report['ready'])

    def test_remove_fail_closed_on_drift_unknown_files_and_in_use(self):
        self.install('tiny')
        receipt = self.managed()['resources']['tiny@test']['native']['plugin']

        # 1. .in_use active session marker
        in_use = self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny/1.0.0/.in_use'
        in_use.mkdir(parents=True)
        (in_use / 'session.lock').write_text('active')
        with self.assertRaisesRegex(SchemaError, 'in use'):
            self.service().plan('remove', 'tiny')
        shutil.rmtree(in_use)

        # 2. Unknown extra file in packages/
        extra = Path(receipt['source']) / 'extra.txt'
        extra.write_text('untracked')
        with self.assertRaisesRegex(SchemaError, 'Unknown files'):
            self.service().plan('remove', 'tiny')
        extra.unlink()

        # 3. Drifted marketplace.json
        manifest_path = Path(receipt['manifest'])
        orig_manifest = manifest_path.read_bytes()
        manifest_path.write_text(manifest_path.read_text() + '\n')
        with self.assertRaisesRegex(SchemaError, 'marketplace manifest drifted'):
            self.service().plan('remove', 'tiny')
        manifest_path.write_bytes(orig_manifest)

        # 4. Empty unknown subdirectory under plugins/cache/<mkt>/<plugin>/ (P2-2 regression!)
        rogue_dir = self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny/rogue'
        rogue_dir.mkdir(parents=True)
        with self.assertRaisesRegex(SchemaError, 'unknown version directory'):
            self.service().plan('remove', 'tiny')
        rogue_dir.rmdir()

    def test_remove_shared_marketplace_rejects_accidental_marketplace_deletion(self):
        # P0-2 regression: if native uninstall accidentally deletes a SHARED marketplace, accept_effects rejects & unwinds!
        self.add('beta', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'beta', 'version': '1.0.0'}),
            'beta.txt': 'b',
        }, '.claude-plugin/plugin.json')
        self.save()
        self.manager().plan().apply(self.state)
        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        known_path = self.native / 'plugins/known_marketplaces.json'
        before_known = known_path.read_bytes()

        def buggy_cli(op, args, work):
            self.installer(op, args, work)
            if args[:2] == ['plugin', 'uninstall']:
                known_path.write_text('{}')

        plan = self.service().plan('remove', 'tiny')
        with patch.object(PluginOperation, '_call', buggy_cli):
            with self.assertRaises(SchemaError):
                plan.apply(self.state)
        # Must reject the unowned shared-marketplace mutation (recovery_conflict), never proceed to delete files or managed state!
        self.assertEqual(plan.report['results'][0]['status'], 'recovery_conflict')
        self.assertIn('tiny@test', self.managed()['resources'])
        self.assertTrue(Path(receipt['manifest']).exists())

    def test_remove_orphaned_cache_without_inventory_rolls_back_cleanly(self):
        # P0-3 regression: active=False plugin already absent from installed_plugins.json but with owned cache dir + .orphaned_at
        self.install('tiny')
        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['plugins'].pop('tiny@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        inst_path = self.native / 'plugins/installed_plugins.json'
        inst = json.loads(inst_path.read_text())
        inst['plugins'].pop(receipt['selector'], None)
        inst_path.write_text(json.dumps(inst))
        orphan_marker = self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny/1.0.0/.orphaned_at'
        orphan_marker.write_text('2026-12-24T00:00:00Z')
        before_state = self.manager().state_path.read_bytes()

        res = self.service().plan('remove', 'tiny').apply(self.state)
        run_id = Path(res['recovery']).parent.name
        self.assertFalse(orphan_marker.exists())

        rb = rollback_plan(self.manager(), run_id)
        self.assertTrue(rb.report['ready'], rb.report['blockers'])
        rb.apply(self.state)
        self.assertEqual(self.manager().state_path.read_bytes(), before_state)
        self.assertTrue(orphan_marker.exists())
        self.assertEqual(orphan_marker.read_text(), '2026-12-24T00:00:00Z')

    def test_remove_preserve_native_metadata_and_reconcile_run(self):
        # P1-4 regression: preserve_native_metadata_after on remove run + reconcile_plan on failed remove run
        user_cfg = claude_user_config(self.manager().entry['binding'])
        user_cfg.parent.mkdir(parents=True, exist_ok=True)
        user_cfg.write_text(json.dumps({'firstStartTime': '2026-12-24T00:00:00Z'}))
        self.install('tiny')
        res = self.service().plan('remove', 'tiny').apply(self.state)
        remove_run = Path(res['recovery']).parent.name
        after_evidence = self.root / 'after-claude.json'
        after_evidence.write_bytes(user_cfg.read_bytes())
        # Simulate unrelated user-config startup mutation after remove
        user_doc = json.loads(after_evidence.read_text()) if after_evidence.read_bytes() else {}
        user_doc['firstStartTime'] = '2026-12-24T12:00:00Z'
        user_cfg.write_text(json.dumps(user_doc))

        rb = rollback_plan(self.manager(), remove_run, preserve_native_metadata_after=after_evidence)
        self.assertTrue(rb.report['ready'], rb.report['blockers'])
        rb.apply(self.state)
        self.assertIn('tiny@test', self.managed()['resources'])

        # Test reconcile_plan on a failed remove run superseded by a later verified apply
        failed_plan = self.service().plan('remove', 'tiny')
        def break_restore_too(op, args, work):
            if args[:2] == ['plugin', 'uninstall']:
                self.installer(op, args, work)
                raise RuntimeError('transient native error')
            if args[:2] in (['plugin', 'marketplace'], ['plugin', 'install']):
                raise RuntimeError('restore transiently blocked')
            self.installer(op, args, work)
        with patch.object(PluginOperation, '_call', break_restore_too):
            with self.assertRaises(RuntimeError):
                failed_plan.apply(self.state)
        failed_run = Path(failed_plan.report['recovery']).parent.name
        # Re-establish tiny natively and simulate a later verified apply so reconcile_plan can verify it
        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['settings']['language'] = 'zh-CN'
        self.save_profile()
        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        reinstall_op = self.service().operation('tiny@test', receipt)
        self.installer(reinstall_op, ['plugin', 'marketplace', 'add', receipt['market_root']], self.root)
        self.installer(reinstall_op, ['plugin', 'install', receipt['selector'], '--scope', 'user', '--json'], self.root)
        # Mark the failed journal temporarily ignored only for applying the later verified run in this fixture,
        # or write a verified later applied run via FilePlan bypassing unfinished check for test setup
        later_plan = self.manager().plan()
        self.assertTrue(later_plan.report['ready'], later_plan.report['blockers'])
        with patch('claude_config.core.transaction.unfinished', return_value=[]), \
                patch('claude_config.core.transaction.registered_pending', return_value=[]):
            later_plan.apply(self.state)
        rec_plan = reconcile_plan(self.manager(), failed_run)
        self.assertTrue(rec_plan.report['ready'], rec_plan.report['blockers'])

    def test_remove_cli_preview_and_write_and_no_abbrev(self):
        self.install('tiny')
        with patch('claude_config.plugin.ProfileManager', side_effect=lambda *a: self.manager()):
            # Abbreviated --wri must be rejected (allow_abbrev=False)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = plugin_main(['remove', 'tiny', '--agent', 'claude-code', '--wri', '--format', 'json'])
            self.assertNotEqual(code, 0)
            self.assertIn('tiny@test', self.managed()['resources'])

            # Preview
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = plugin_main(['remove', 'tiny', '--agent', 'claude-code', '--format', 'json'])
            self.assertEqual(code, 0, out.getvalue())
            preview = json.loads(out.getvalue())
            self.assertTrue(preview['preview_only'])

            # Write with reviewed plan_id (using --format text to verify summary() handles resolution=None!)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = plugin_main(['remove', 'tiny', '--agent', 'claude-code', '--write', '--expect-plan-id', preview['plan_id'], '--format', 'text'])
            self.assertEqual(code, 0, out.getvalue())
            self.assertIn('延迟回收说明', out.getvalue())
            self.assertNotIn('tiny@test', self.managed()['resources'])

    def test_remove_missing_executable_fails_at_planning_preflight(self):
        self.install('tiny')
        self.machine['agents']['claude-code']['binding']['executable'] = str(self.root / 'nonexistent-claude')
        self.machine_path.write_text(yaml.safe_dump(self.machine))
        with self.assertRaisesRegex(SchemaError, 'Native installer binary does not exist'):
            self.service().plan('remove', 'tiny')

    def test_claude_code_uninstall_declined_plugins_and_usage_cleanup_is_accepted_and_recoverable(self):
        """Real Claude Code v2.1.x plugin uninstall adds selector to declinedPlugins and deletes pluginUsage[selector]."""
        self.install('tiny')
        selector = self.managed()['resources']['tiny@test']['native']['plugin']['selector']
        user_cfg = claude_user_config(self.machine['agents']['claude-code']['binding'])
        initial_user = {
            'declinedPlugins': ['existing-declined@other'],
            'pluginUsage': {
                selector: {'usageCount': 0, 'lastUsedAt': 1793109198724, 'lastUsedNumStartups': 0},
                'unrelated@other': {'usageCount': 5, 'lastUsedAt': 100, 'lastUsedNumStartups': 2},
            },
            'projects': {'/tmp/keep': {'trust': True}},
        }
        atomic_write(user_cfg, json.dumps(initial_user, indent=2).encode())

        def real_cli_uninstall_side_effects(operation, args):
            if args[:2] == ['plugin', 'uninstall']:
                doc = operation._json(operation.user_config)
                doc.setdefault('declinedPlugins', []).append(selector)
                doc.get('pluginUsage', {}).pop(selector, None)
                atomic_write(operation.user_config, json.dumps(doc, indent=2).encode())

        self.installer.after = real_cli_uninstall_side_effects
        try:
            plan = self.service().plan('remove', 'tiny')
            self.assertTrue(plan.report['ready'], plan.report['blockers'])
            plan.apply(self.state)
        finally:
            self.installer.after = None

        after_user = json.loads(user_cfg.read_text())
        self.assertEqual(after_user['declinedPlugins'], ['existing-declined@other', selector])
        self.assertNotIn(selector, after_user['pluginUsage'])
        self.assertEqual(after_user['pluginUsage']['unrelated@other']['usageCount'], 5)

        # Rollback must cleanly restore ~/.claude.json (removing selector from declinedPlugins and restoring pluginUsage).
        run_id = Path(plan.report['recovery']).parent.name
        rb = rollback_plan(self.manager(), run_id)
        self.assertTrue(rb.report['ready'], rb.report['blockers'])
        rb.apply(self.state)
        self.assertEqual(json.loads(user_cfg.read_text()), initial_user)

    def test_claude_code_uninstall_rejects_unrelated_declined_or_usage_mutation(self):
        """Tampering with unrelated declinedPlugins or pluginUsage entries during uninstall still Fails-Closed."""
        self.install('tiny')
        selector = self.managed()['resources']['tiny@test']['native']['plugin']['selector']
        user_cfg = claude_user_config(self.machine['agents']['claude-code']['binding'])
        initial_user = {
            'declinedPlugins': ['existing-declined@other'],
            'pluginUsage': {
                selector: {'usageCount': 2, 'lastUsedAt': 100, 'lastUsedNumStartups': 1},
                'unrelated@other': {'usageCount': 5, 'lastUsedAt': 100, 'lastUsedNumStartups': 2},
            },
        }
        atomic_write(user_cfg, json.dumps(initial_user, indent=2).encode())

        def tamper_declined(operation, args):
            if args[:2] == ['plugin', 'uninstall']:
                doc = operation._json(operation.user_config)
                doc['declinedPlugins'] = ['unrelated-injected@other', selector]
                atomic_write(operation.user_config, json.dumps(doc).encode())

        self.installer.after = tamper_declined
        try:
            plan = self.service().plan('remove', 'tiny')
            with self.assertRaisesRegex(ValueError, 'side effects'):
                plan.apply(self.state)
        finally:
            self.installer.after = None
        tamper_run = Path(plan.report['recovery']).parent.name
        self.assertFalse(rollback_plan(self.manager(), tamper_run).report['ready'])

    def test_claude_code_uninstall_conflict_revalidates_cleanly_after_adapter_fix(self):
        """A remove run that hit recovery_conflict under an older adapter revalidates & rolls back cleanly."""
        self.install('tiny')
        selector = self.managed()['resources']['tiny@test']['native']['plugin']['selector']
        user_cfg = claude_user_config(self.machine['agents']['claude-code']['binding'])
        initial_user = {
            'pluginUsage': {
                selector: {'usageCount': 0, 'lastUsedAt': 1793109198724, 'lastUsedNumStartups': 0},
                'unrelated@other': {'usageCount': 5, 'lastUsedAt': 100, 'lastUsedNumStartups': 2},
            },
        }
        atomic_write(user_cfg, json.dumps(initial_user, indent=2).encode())

        def real_cli_uninstall(operation, args):
            if args[:2] == ['plugin', 'uninstall']:
                doc = operation._json(operation.user_config)
                doc['declinedPlugins'] = [selector]
                doc.get('pluginUsage', {}).pop(selector, None)
                atomic_write(operation.user_config, json.dumps(doc).encode())

        original_accept = PluginOperation.accept_effects

        def old_adapter_reject(op, row, removed_backups=(), **kwargs):
            original_accept(op, row, removed_backups, **kwargs)
            raise ValueError('simulate old adapter before declinedPlugins support')

        self.installer.after = real_cli_uninstall
        try:
            plan = self.service().plan('remove', 'tiny')
            with patch.object(PluginOperation, 'accept_effects', old_adapter_reject), self.assertRaisesRegex(ValueError, 'side effects'):
                plan.apply(self.state)
        finally:
            self.installer.after = None

        conflict_run = Path(plan.report['recovery']).parent.name
        rb = rollback_plan(self.manager(), conflict_run)
        self.assertTrue(rb.report['ready'], rb.report['blockers'])
        self.assertTrue(any(d.get('action') == 'revalidate' for d in rb.report['decisions']))
        rb.apply(self.state)
        self.assertEqual(json.loads(user_cfg.read_text()), initial_user)


class StageBResidualsTests(ResourceFixture):
    def setUp(self):
        super().setUp()
        self.installer = FakeInstaller()
        installer = self.installer
        self.mock_native = patch.object(PluginOperation, '_call', lambda op, args, work: installer(op, args, work))
        self.mock_native.start()
        self.addCleanup(self.mock_native.stop)
        self.profile_path = self.data / self.machine['agents']['claude-code']['profile']

    def managed(self):
        return json.loads(self.manager().state_path.read_text())

    def test_residuals_list_and_forget_hard_gate_for_plugin(self):
        self.add('tiny', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'tiny', 'version': '1.0.0'}),
            'body.txt': 'one',
        }, '.claude-plugin/plugin.json')
        self.save()
        self.manager().plan().apply(self.state)

        # active=True cannot be forgotten
        with self.assertRaisesRegex(SchemaError, 'active=False'):
            forget_residual_plan(self.manager(), 'tiny@test')

        # Make tiny active=False
        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['plugins'].pop('tiny@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        # residuals list shows tiny with residues and recommends plugin remove
        listing = list_residuals(self.manager())
        self.assertEqual(listing['residuals_summary']['total'], 1)
        self.assertEqual(listing['residuals_summary']['blocked'], 1)
        row = listing['residuals'][0]
        self.assertEqual(row['ref'], 'tiny@test')
        self.assertFalse(row['clean_to_forget'])
        codes = {r['code'] for r in row['residues']}
        self.assertIn('native_plugin_installed', codes)
        self.assertIn('marketplace_manifest_exists', codes)
        self.assertIn('recorded_file_exists', codes)
        self.assertIn('plugin remove tiny@test --agent claude-code', row['recommended_action'])

        # forget_residual_plan MUST block!
        blocked = forget_residual_plan(self.manager(), 'tiny@test')
        self.assertFalse(blocked.report['ready'])
        self.assertTrue(blocked.report['blockers'])

        # Clean EVERY disk & native registration residue manually
        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        shutil.rmtree(Path(receipt['market_root']))
        shutil.rmtree(self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny')
        for name, fn in (
            ('plugins/installed_plugins.json', lambda d: d['plugins'].pop(receipt['selector'], None)),
            ('plugins/known_marketplaces.json', lambda d: d.pop(receipt['marketplace'], None)),
        ):
            p = self.native / name
            d = json.loads(p.read_text())
            fn(d)
            p.write_text(json.dumps(d))
        settings = json.loads(self.manager().native_path.read_text())
        settings.get('enabledPlugins', {}).pop(receipt['selector'], None)
        settings.get('extraKnownMarketplaces', {}).pop(receipt['marketplace'], None)
        self.manager().native_path.write_text(json.dumps(settings))

        # Now residuals list reports clean_to_forget=True and forget succeeds + rolls back!
        listing2 = list_residuals(self.manager())
        self.assertEqual(listing2['residuals_summary']['clean_to_forget'], 1)
        before_state = self.manager().state_path.read_bytes()
        plan = forget_residual_plan(self.manager(), 'tiny@test')
        self.assertTrue(plan.report['ready'], plan.report['blockers'])
        self.assertTrue(any(c.get('name') == 'storage_reclamation_notice' for c in plan.report['checks']))
        res = plan.apply(self.state)
        self.assertNotIn('tiny@test', self.managed()['resources'])

        # Rollback restores the forgotten record cleanly
        run_id = Path(res['recovery']).parent.name
        rb = rollback_plan(self.manager(), run_id)
        self.assertTrue(rb.report['ready'], rb.report['blockers'])
        rb.apply(self.state)
        self.assertEqual(self.manager().state_path.read_bytes(), before_state)

    def test_residuals_forget_blocks_when_instruction_managed_block_remains(self):
        # P0-B2 regression: instruction managed block in CLAUDE.md must block forget!
        self.add('guide', 'instruction', {'CLAUDE.md': 'Always be careful.\n'}, 'CLAUDE.md')
        self.save()
        self.manager().plan().apply(self.state)

        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['instructions'].pop('guide@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        rec = self.managed()['resources']['guide@test']
        # Delete cache dir, but leave <!-- claude-config:begin --> in CLAUDE.md!
        shutil.rmtree(Path(rec['cache']))
        claude_md = self.native / 'CLAUDE.md'
        self.assertIn('<!-- claude-config:begin -->', claude_md.read_text())

        blocked = forget_residual_plan(self.manager(), 'guide@test')
        self.assertFalse(blocked.report['ready'])
        self.assertTrue(any(b['code'] == 'instruction_block_exists' for b in blocked.report['blockers']))

        # After removing the managed block, forget succeeds!
        claude_md.write_text('# User notes only\n')
        plan = forget_residual_plan(self.manager(), 'guide@test')
        self.assertTrue(plan.report['ready'], plan.report['blockers'])
        plan.apply(self.state)
        self.assertNotIn('guide@test', self.managed()['resources'])

    def test_residuals_forget_blocks_when_mcp_registration_remains(self):
        self.add('srv', 'mcp', {
            'mcp.json': json.dumps({'name': 'srv', 'server': {'url': 'https://example.com/mcp'}}),
        }, 'mcp.json')
        self.save()
        self.manager().plan().apply(self.state)

        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['mcp_servers'].pop('srv@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        rec = self.managed()['resources']['srv@test']
        shutil.rmtree(Path(rec['cache']))

        # .claude.json still has mcpServers['srv'] -> MUST block!
        blocked = forget_residual_plan(self.manager(), 'srv@test')
        self.assertFalse(blocked.report['ready'])
        self.assertTrue(any(b['code'] == 'native_registration_exists' for b in blocked.report['blockers']))

        # Remove from .claude.json -> forget succeeds!
        reg_path = Path(rec['native']['registration']['path'])
        doc = json.loads(reg_path.read_text())
        doc['mcpServers'].pop('srv', None)
        reg_path.write_text(json.dumps(doc))
        plan = forget_residual_plan(self.manager(), 'srv@test')
        self.assertTrue(plan.report['ready'], plan.report['blockers'])
        plan.apply(self.state)
        self.assertNotIn('srv@test', self.managed()['resources'])

    def test_residuals_cli_list_readonly_and_forget_expect_plan_id_and_no_abbrev(self):
        self.add('guide', 'instruction', {'CLAUDE.md': 'Rule body.\n'}, 'CLAUDE.md')
        self.save()
        self.manager().plan().apply(self.state)

        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['instructions'].pop('guide@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        rec = self.managed()['resources']['guide@test']
        shutil.rmtree(Path(rec['cache']))
        (self.native / 'CLAUDE.md').unlink()

        with patch('claude_config.residuals_cmd.ProfileManager', side_effect=lambda *a: self.manager()):
            # list is read-only (does not create reports/)
            reports_dir = self.state / 'reports'
            before_reports = set(reports_dir.glob('*')) if reports_dir.exists() else set()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli_main(['residuals', 'list', '--agent', 'claude-code', '--format', 'json'])
            self.assertEqual(code, 0, out.getvalue())
            listing = json.loads(out.getvalue())
            self.assertEqual(listing['residuals_summary']['clean_to_forget'], 1)
            after_reports = set(reports_dir.glob('*')) if reports_dir.exists() else set()
            self.assertEqual(before_reports, after_reports)

            # Abbreviated --wri rejected
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = residuals_main(['forget', 'guide@test', '--agent', 'claude-code', '--wri', '--format', 'json'])
            self.assertNotEqual(code, 0)
            self.assertIn('guide@test', self.managed()['resources'])

            # Preview
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = residuals_main(['forget', 'guide@test', '--agent', 'claude-code', '--format', 'json'])
            self.assertEqual(code, 0, out.getvalue())
            preview = json.loads(out.getvalue())
            self.assertTrue(preview['preview_only'])

            # Wrong plan_id rejected
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = residuals_main(['forget', 'guide@test', '--agent', 'claude-code', '--write', '--expect-plan-id', 'deadbeef0000', '--format', 'json'])
            self.assertNotEqual(code, 0)
            self.assertIn('guide@test', self.managed()['resources'])

            # Exact plan_id succeeds
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = residuals_main(['forget', 'guide@test', '--agent', 'claude-code', '--write', '--expect-plan-id', preview['plan_id'], '--format', 'json'])
            self.assertEqual(code, 0, out.getvalue())
            applied = json.loads(out.getvalue())
            self.assertFalse(applied['preview_only'])
            self.assertNotIn('guide@test', self.managed()['resources'])

    def test_residuals_forget_requires_expect_plan_id_on_write(self):
        # P1-3 regression: residuals forget --write without --expect-plan-id must fail!
        self.add('guide', 'instruction', {'CLAUDE.md': 'Rule body.\n'}, 'CLAUDE.md')
        self.save()
        self.manager().plan().apply(self.state)
        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['instructions'].pop('guide@test')
        self.save_profile()
        self.manager().plan().apply(self.state)
        rec = self.managed()['resources']['guide@test']
        shutil.rmtree(Path(rec['cache']))
        (self.native / 'CLAUDE.md').unlink()
        with patch('claude_config.residuals_cmd.ProfileManager', side_effect=lambda *a: self.manager()):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = residuals_main(['forget', 'guide@test', '--agent', 'claude-code', '--write', '--format', 'json'])
            self.assertNotEqual(code, 0)
            self.assertIn('guide@test', self.managed()['resources'])

    def test_residuals_forget_blocks_empty_exclusive_marketplace_and_missing_shared_marketplace(self):
        # P0-1 regression: exclusive empty marketplace.json & missing shared marketplace.json both block!
        self.add('tiny', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'tiny', 'version': '1.0.0'}),
            'body.txt': 'one',
        }, '.claude-plugin/plugin.json')
        self.save()
        self.manager().plan().apply(self.state)
        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['plugins'].pop('tiny@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        shutil.rmtree(Path(receipt['market_root']) / 'packages/tiny')
        shutil.rmtree(self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny')
        for name, fn in (
            ('plugins/installed_plugins.json', lambda d: d['plugins'].pop(receipt['selector'], None)),
            ('plugins/known_marketplaces.json', lambda d: d.pop(receipt['marketplace'], None)),
        ):
            p = self.native / name
            d = json.loads(p.read_text())
            fn(d)
            p.write_text(json.dumps(d))
        settings = json.loads(self.manager().native_path.read_text())
        settings.get('enabledPlugins', {}).pop(receipt['selector'], None)
        settings.get('extraKnownMarketplaces', {}).pop(receipt['marketplace'], None)
        self.manager().native_path.write_text(json.dumps(settings))
        # Leave empty marketplace.json on disk -> MUST block!
        manifest_path = Path(receipt['manifest'])
        manifest_path.write_text(json.dumps({'name': receipt['marketplace'], 'plugins': []}) + '\n')
        blocked = forget_residual_plan(self.manager(), 'tiny@test')
        self.assertFalse(blocked.report['ready'])
        self.assertTrue(any(b['code'] == 'marketplace_manifest_exists' for b in blocked.report['blockers']))

    def test_residuals_forget_blocks_malformed_native_json_substructures_and_skill_plugin_selector(self):
        # P1-1 & P1-2 regression: malformed sub-structures must Fail-Closed (no crash, no fail-open)
        self.add('tiny', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'tiny', 'version': '1.0.0'}),
            'body.txt': 'one',
        }, '.claude-plugin/plugin.json')
        self.save()
        self.manager().plan().apply(self.state)
        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['plugins'].pop('tiny@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        shutil.rmtree(Path(receipt['market_root']))
        shutil.rmtree(self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny')
        (self.native / 'plugins/known_marketplaces.json').write_text('{}')
        settings = json.loads(self.manager().native_path.read_text())
        settings.get('enabledPlugins', {}).pop(receipt['selector'], None)
        settings.get('extraKnownMarketplaces', {}).pop(receipt['marketplace'], None)
        self.manager().native_path.write_text(json.dumps(settings))

        # Corrupt installed_plugins.json -> plugins is list instead of dict -> must block cleanly (not crash)
        inst_path = self.native / 'plugins/installed_plugins.json'
        inst_path.write_text(json.dumps({'version': 2, 'plugins': ['corrupt']}))
        blocked = forget_residual_plan(self.manager(), 'tiny@test')
        self.assertFalse(blocked.report['ready'])
        self.assertTrue(any(b['code'] == 'native_config_unreadable' for b in blocked.report['blockers']))

        # Corrupt enabledPlugins -> list instead of dict -> must block (not fail-open)
        inst_path.write_text(json.dumps({'version': 2, 'plugins': {}}))
        settings['enabledPlugins'] = ['corrupt']
        self.manager().native_path.write_text(json.dumps(settings))
        blocked2 = forget_residual_plan(self.manager(), 'tiny@test')
        self.assertFalse(blocked2.report['ready'])
        self.assertTrue(any(b['code'] == 'native_config_unreadable' for b in blocked2.report['blockers']))

    def test_residuals_forget_blocks_on_missing_shared_marketplace_manifest(self):
        # P0-1 part 2 regression: missing marketplace.json with sibling on same market must block!
        self.add('tiny', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'tiny', 'version': '1.0.0'}),
            'body.txt': 'one',
        }, '.claude-plugin/plugin.json')
        self.add('beta', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'beta', 'version': '1.0.0'}),
            'beta.txt': 'b',
        }, '.claude-plugin/plugin.json')
        self.save()
        self.manager().plan().apply(self.state)
        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['plugins'].pop('tiny@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        shutil.rmtree(Path(receipt['market_root']) / 'packages/tiny')
        shutil.rmtree(self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny')
        inst_path = self.native / 'plugins/installed_plugins.json'
        inst = json.loads(inst_path.read_text())
        inst['plugins'].pop(receipt['selector'], None)
        inst_path.write_text(json.dumps(inst))
        settings = json.loads(self.manager().native_path.read_text())
        settings.get('enabledPlugins', {}).pop(receipt['selector'], None)
        self.manager().native_path.write_text(json.dumps(settings))
        Path(receipt['manifest']).unlink()

        blocked = forget_residual_plan(self.manager(), 'tiny@test')
        self.assertFalse(blocked.report['ready'])
        self.assertTrue(any(b['code'] == 'sibling_manifest_snapshot_mismatch' for b in blocked.report['blockers']))

    def test_residuals_forget_blocks_skill_control_plugin_selector(self):
        # P1-1 regression: Claude Code skill with .claude-plugin/plugin.json -> enabledPlugins[name@skills-dir]
        self.add('myskill', 'skill', {
            'SKILL.md': '---\nname: myskill\ndescription: test\n---\nbody\n',
            '.claude-plugin/plugin.json': json.dumps({'name': 'myskill', 'version': '1.0.0'}),
        }, 'SKILL.md', options={'control': {'enabled': False}})
        self.save()
        self.manager().plan().apply(self.state)
        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['skills'].pop('myskill@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        rec = self.managed()['resources']['myskill@test']
        shutil.rmtree(Path(rec['cache']))
        shutil.rmtree(Path(rec['native']['root']))
        settings = json.loads(self.manager().native_path.read_text())
        settings.get('skillOverrides', {}).pop('myskill', None)
        self.manager().native_path.write_text(json.dumps(settings))
        # enabledPlugins['myskill@skills-dir'] still present -> MUST block!
        blocked = forget_residual_plan(self.manager(), 'myskill@test')
        self.assertFalse(blocked.report['ready'])
        self.assertTrue(any(b['code'] == 'native_config_entry_exists' for b in blocked.report['blockers']))

    def test_residuals_forget_blocks_on_sibling_manifest_snapshot_mismatch(self):
        self.add('tiny', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'tiny', 'version': '1.0.0'}),
            'body.txt': 'one',
        }, '.claude-plugin/plugin.json')
        self.add('beta', 'plugin', {
            '.claude-plugin/plugin.json': json.dumps({'name': 'beta', 'version': '1.0.0'}),
            'beta.txt': 'b',
        }, '.claude-plugin/plugin.json')
        self.save()
        self.manager().plan().apply(self.state)

        self.profile = yaml.safe_load(self.profile_path.read_text())
        self.profile['resources']['plugins'].pop('tiny@test')
        self.save_profile()
        self.manager().plan().apply(self.state)

        # User manually removes tiny files/registration AND manually edits marketplace.json
        # without updating beta's manifest_snapshot -> residuals forget MUST still block!
        receipt = self.managed()['resources']['tiny@test']['native']['plugin']
        shutil.rmtree(Path(receipt['market_root']) / 'packages/tiny')
        shutil.rmtree(self.native / 'plugins/cache' / receipt['marketplace'] / 'tiny')
        inst_path = self.native / 'plugins/installed_plugins.json'
        inst = json.loads(inst_path.read_text())
        inst['plugins'].pop(receipt['selector'], None)
        inst_path.write_text(json.dumps(inst))
        settings = json.loads(self.manager().native_path.read_text())
        settings.get('enabledPlugins', {}).pop(receipt['selector'], None)
        self.manager().native_path.write_text(json.dumps(settings))
        manifest_path = Path(receipt['manifest'])
        doc = json.loads(manifest_path.read_text())
        doc['plugins'] = [e for e in doc['plugins'] if e['name'] != 'tiny']
        manifest_path.write_text(json.dumps(doc, indent=2) + '\n')

        blocked = forget_residual_plan(self.manager(), 'tiny@test')
        self.assertFalse(blocked.report['ready'])
        self.assertTrue(any(b['code'] == 'sibling_manifest_snapshot_mismatch' for b in blocked.report['blockers']))


if __name__ == '__main__':
    unittest.main()
