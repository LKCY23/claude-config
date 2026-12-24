"""One checked transaction for plugin declaration, version pin and native installation."""
from copy import deepcopy
import hashlib
from pathlib import Path
import json
import re

import yaml

from .catalog import CatalogResolver, verify_git
from .data_repo import check_data_repo_sync_for_paths
from .deployment_scope import DeploymentScope
from .merge import fingerprint
from .native import parse_json, parse_native, parse_yaml, render_native, snapshot_read
from .native_plugins import PluginOperation, cache_version, image_fingerprint, image_in_use
from .plugin_locks import (apply_pin, empty_locks, locator, merge_locks, read_local_pins,
                           read_locks, validate_local_pins, validate_locks)
from .registrations import claude_user_config
from .schema import COMMIT, REF, SchemaError, require, validate_catalogs, validate_profile, within
from .source_transport import DEFAULT_GIT_TRANSPORT, validate_git_transport
from .storage_locks import current_storage_lease
from .transaction import FileChange, FilePlan, UnfinishedRun, directory_fingerprint, file_fingerprint
from .journal import unfinished

_PRERELEASE = r'(?:0|[1-9]\d*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)'
SEMVER = re.compile(r'(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-(' + _PRERELEASE +
                    r'(?:\.' + _PRERELEASE + r')*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?\Z')


def version_order(value):
    m = SEMVER.fullmatch(value)
    require(m is not None, 'Version ordering requires SemVer; an upgrade cannot guess a downgrade')
    pre = m[4]
    return (*map(int, m.group(1, 2, 3)), (1,) if pre is None else (0, tuple(
        (0, int(x)) if x.isdigit() else (1, x) for x in pre.split('.'))))


def release_commit(repo, version):
    """Only published GitHub releases; never treat a mutable branch as a version."""
    from ..fetch_baseline import api
    require(SEMVER.fullmatch(version) is not None, '--version requires an exact SemVer')
    # Search published release tags, not source branches or manifest guesses.
    # GitHub's paginated API is bounded so a missing version cannot hang planning.
    matches = []
    for page in range(1, 21):
        batch = api(f'repos/{repo}/releases?per_page=100&page={page}')
        require(isinstance(batch, list), 'Invalid release response')
        matches.extend(x for x in batch if not x.get('draft') and x.get('tag_name') in (version, 'v' + version))
        if len(batch) < 100:
            break
    require(len(matches) == 1, 'Version requires one published release; use --commit for an explicit unpublished revision')
    tag = matches[0]['tag_name']
    obj = api(f'repos/{repo}/git/ref/tags/{tag}')['object']
    for _ in range(8):
        if obj.get('type') != 'tag':
            break
        require(isinstance(obj.get('sha'), str) and COMMIT.fullmatch(obj['sha']), 'Invalid release tag object')
        obj = api(f'repos/{repo}/git/tags/{obj["sha"]}')['object']
    require(obj.get('type') == 'commit' and isinstance(obj.get('sha'), str) and COMMIT.fullmatch(obj['sha']),
            'Release tag does not resolve to a full commit')
    return obj['sha']


def decision(path, before, after, reason):
    return {'path': path, 'source': {'kind': 'plugin-intent'}, 'target': {'kind': 'profile-and-native'},
            'before_exists': before is not None, 'before': before, 'incoming_exists': True, 'incoming': after,
            'after_exists': True, 'after': after, 'action': 'unchanged' if before == after else 'update',
            'category': 'unchanged' if before == after else 'policy_merge', 'reason': reason,
            'check_status': 'passed', 'policy': 'explicit-plugin-operation', 'policy_origin': 'command'}


class PluginManager:
    def __init__(self, manager, *, fetcher=None, resolve_release=None, git_transport=DEFAULT_GIT_TRANSPORT, lease=None):
        require(manager.agent in ('claude-code', 'antigravity'), 'Plugin commands currently support Claude Code and Antigravity only')
        self.manager = manager
        self.fetcher = fetcher
        self.resolve_release = resolve_release or release_commit
        self.git_transport = validate_git_transport(git_transport)
        self.lease = lease
        self.prepared = []
        self.referenced_sources = []

    def context(self):
        m = self.manager
        self.profile_path, self.profile, self.profile_raw, self.profile_expected, self.name = m._profile()
        self.lock_path, self.locks, self.lock_raw, self.lock_expected = read_locks(m, self.name)
        self.local_pins_path, self.local_pins, self.local_pins_raw, self.local_pins_expected = read_local_pins(m)
        self.effective_locks, self.lock_origins = merge_locks(self.locks, self.local_pins, m.agent, self.name)
        self.state, self.state_expected = m._state()
        self.resolver = CatalogResolver(m)

    def resolve_ref(self, ref, *, registered=False, include_retained=False):
        selected = dict(self.profile.get('resources', {}).get('plugins', {}))
        if include_retained:
            selected.update({key: {} for key, row in self.state.get('resources', {}).items() if row['kind'] == 'plugin'})
        if '@' in ref:
            require(REF.fullmatch(ref) is not None, 'Invalid plugin reference')
            require(registered or ref in selected, 'Plugin is not selected; use plugin install first')
            return ref
        require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', ref) is not None, 'Invalid plugin name')
        matches = [r for r in selected if r.split('@')[0] == ref]
        if registered and not matches:
            # Install may add a catalog resource that is not in the Profile yet.
            for alias in self.manager.machine['catalog_roots']:
                catalog = self.resolver._catalog(alias)[3]
                if catalog['resources'].get(ref, {}).get('kind') == 'plugin':
                    matches.append(ref + '@' + alias)
        require(len(matches) == 1, 'Plugin name is missing or ambiguous; specify name@catalog')
        return matches[0]

    def ensure_catalog(self, alias):
        m = self.manager
        catalogs, _, _ = m._read(m.root / 'catalogs.yaml', lambda raw: validate_catalogs(parse_yaml(raw)))
        require(alias in catalogs['catalogs'] and alias in m.machine['catalog_roots'], 'Catalog must be declared and bound')
        declared = catalogs['catalogs'][alias]
        from .schema import resolve_catalog_root
        bound = resolve_catalog_root(m.machine, alias, declared, state_root=m.state_root)
        expected = m.state_root / 'sources' / declared['repo'].replace('/', '--') / declared['commit']
        is_private_cache = bound.absolute().resolve() == expected.resolve()
        if is_private_cache:
            active_lease = self.lease if self.lease is not None else current_storage_lease()
            if active_lease is not None:
                active_lease.add_commit(declared['repo'], declared['commit'])
            self.referenced_sources.append((declared['repo'], declared['commit']))
        needs_prepare = not bound.exists()
        if not needs_prepare and is_private_cache and bound.is_dir():
            from .sparse_checkout import sparse_paths_covered
            from .storage_locks import read_source_marker
            try:
                marker = read_source_marker(bound)
            except (OSError, ValueError, SchemaError):
                marker = None
            if marker is not None and marker.get('checkout_mode') == 'sparse':
                if not sparse_paths_covered(marker.get('sparse_paths'), [declared['path']]):
                    needs_prepare = True
        if needs_prepare:
            require(is_private_cache,
                    'Missing custom catalog checkout must be prepared explicitly; automatic fetching only writes private source cache')
            self.prepare_source({**declared})
        return self.resolver._catalog(alias)

    def prepare_dependencies(self, profile, ref):
        available = {r for rows in profile.get('resources', {}).values() for r in rows}
        queue, seen = [ref], set()
        while queue:
            current = queue.pop()
            if current in seen:
                continue
            seen.add(current)
            name, alias = current.split('@')
            _, _, declared, catalog = self.ensure_catalog(alias)
            item = catalog['resources'].get(name)
            require(item is not None, 'Required resource is not registered: ' + current)
            if current != ref:
                pin = self.effective_locks['plugins'].get(current)
                if pin:
                    apply_pin(item, declared, pin)
                    self.prepare_source(pin['source'])
                elif item['source']['kind'] == 'external':
                    self.prepare_source(locator(item, declared))
            for dependency in item['requires'].get('resources', []):
                require(dependency in available, 'Dependency must be explicitly selected in Profile: ' + dependency)
                queue.append(dependency)

    def definition(self, ref):
        name, alias = ref.split('@')
        repo, directory, declared, catalog = self.ensure_catalog(alias)
        item = catalog['resources'].get(name)
        require(item is not None and item['kind'] == 'plugin', 'Resource is not a registered plugin')
        require(self.manager.agent in item['compatibility'] and item['compatibility'][self.manager.agent]['mode'] == 'native',
                'Plugin has no supported native entry for this agent')
        return deepcopy(item), declared

    def operation(self, ref, previous, desired=None, *, mode='install', remove_marketplace=False):
        m = self.manager
        executable = Path(m.entry['binding']['executable']).resolve()
        m.sources[executable] = file_fingerprint(executable)
        item = {'ref': ref, 'previous': deepcopy(previous), 'desired': deepcopy(desired or previous)}
        definition = {'agent': m.agent, 'root': str(m.native_path.parent.resolve()),
            'user_config': str(claude_user_config(m.entry['binding']).resolve()), 'executable': str(executable),
            'executable_snapshot': m.sources[executable], 'plugins': [item]}
        if mode != 'install':
            definition['mode'] = mode
            item['remove_marketplace'] = bool(remove_marketplace)
        return PluginOperation(definition)

    def installed(self, ref):
        if self.manager.agent == 'antigravity':
            old = self.state.get('resources', {}).get(ref, {})
            plugin_state = old.get('native', {}).get('antigravity_plugin')
            if plugin_state is None:
                return None, None
            before = {
                'version': plugin_state.get('version') or '0.0.0',
                'image': old['rendered_fingerprint'],
                'enabled': plugin_state.get('enabled', True),
                'dir': plugin_state['dir'],
                'root': plugin_state['root'],
                'entry': plugin_state['entry'],
                'config_enabled': plugin_state.get('config_enabled'),
            }
            plugin_root = Path(plugin_state['root'])
            manifest_path = plugin_root / plugin_state['entry']
            if not plugin_root.is_dir() or plugin_root.is_symlink() or not manifest_path.is_file() or manifest_path.is_symlink():
                return before, {'installed': False, 'marketplace': False, 'version': None, 'image': None, 'enabled': None, 'config_enabled': None}
            snapshot = directory_fingerprint(plugin_root)
            if any('sha256' not in info for info in snapshot['entries'].values()):
                return before, {'installed': False, 'marketplace': False, 'version': None, 'image': None, 'enabled': None, 'config_enabled': None}
            files, modes = {}, {}
            for relative, info in snapshot['entries'].items():
                data, actual = snapshot_read(plugin_root / relative)
                if actual != info:
                    return before, {'installed': False, 'marketplace': False, 'version': None, 'image': None, 'enabled': None, 'config_enabled': None}
                files[relative], modes[relative] = data, info['mode']
            from .resources import tree_digest
            manifest = parse_json(files[plugin_state['entry']])
            native, _, _ = self.manager._read(self.manager.native_path, lambda raw: parse_native('antigravity', raw))
            config_enabled = native.get('plugins', {}).get(plugin_state['dir'], {}).get('enabled')
            manifest_disabled = manifest.get('disabled') if type(manifest.get('disabled')) is bool else None
            effective_enabled = config_enabled if config_enabled is not None else (not manifest_disabled if manifest_disabled is not None else True)
            return before, {
                'installed': True,
                'marketplace': True,
                'version': manifest.get('version') or '0.0.0',
                'image': tree_digest(files, modes),
                'enabled': effective_enabled,
                'config_enabled': config_enabled,
            }
        previous = self.state.get('resources', {}).get(ref, {}).get('native', {}).get('plugin')
        if previous is None:
            return None, None
        operation = self.operation(ref, previous)
        return previous, operation.native(previous)

    def prepare_source(self, source):
        from ..fetch_baseline import _accepts_sparse_paths, prepare_git
        from .sparse_checkout import normalize_sparse_paths
        active_lease = self.lease if self.lease is not None else current_storage_lease()
        if active_lease is not None:
            active_lease.add_commit(source['repo'], source['commit'])
        self.referenced_sources.append((source['repo'], source['commit']))
        root = self.manager.state_root / 'sources' / source['repo'].replace('/', '--') / source['commit']
        sparse_paths = normalize_sparse_paths([source['path']]) if source.get('path') else None
        if self.fetcher is not None:
            created = (
                self.fetcher(root, source['repo'], source['commit'], sparse_paths=sparse_paths)
                if sparse_paths is not None and _accepts_sparse_paths(self.fetcher)
                else self.fetcher(root, source['repo'], source['commit'])
            )
        else:
            kwargs = {}
            if self.git_transport != DEFAULT_GIT_TRANSPORT:
                kwargs['git_transport'] = self.git_transport
            if sparse_paths is not None and _accepts_sparse_paths(prepare_git):
                kwargs['sparse_paths'] = sparse_paths
            created = prepare_git(root, source['repo'], source['commit'], **kwargs)
        verify_git(root, source['repo'], source['commit'])
        if created:
            self.prepared.append({'repo': source['repo'], 'commit': source['commit'], 'path': str(root)})
            if hasattr(self, 'resolver') and self.resolver is not None:
                self.resolver.invalidate_repo(root)
        return root.resolve()

    def package_pin(self, ref, item, declared, source, resolution, expected_version=None):
        root = self.prepare_source(source)
        self.resolver._verify(root, source['repo'], source['commit'])
        entry, files, modes, digest = self.resolver._tree(root, within(root, source['path']),
                                                         item['compatibility'][self.manager.agent]['entry'])
        manifest = parse_json(files[entry])
        require(isinstance(manifest.get('name'), str) and isinstance(manifest.get('version'), str), 'Plugin manifest needs name and version')
        require(expected_version is None or manifest['version'] == expected_version, 'Release version and plugin manifest disagree')
        pin = {'catalog': {k: declared[k] for k in ('repo', 'commit', 'path')}, 'source': source,
               'version': manifest['version'], 'source_fingerprint': digest, 'resolution': resolution}
        validate_locks({**empty_locks(self.manager.agent, self.name), 'plugins': {ref: pin}}, self.manager.agent, self.name)
        apply_pin(item, declared, pin)
        return pin

    @staticmethod
    def _remove_local_pin(local_pins, profile_name, ref):
        entry = local_pins.get('profiles', {}).get(profile_name)
        if not entry:
            return
        entry.get('plugins', {}).pop(ref, None)
        if not entry.get('plugins'):
            local_pins['profiles'].pop(profile_name, None)

    def _resolve_extra_profile(self, spec, ref, pin):
        m = self.manager
        require(isinstance(spec, str) and bool(spec.strip()), '--also-profiles requires a non-empty Profile name or path')
        raw = spec.strip()
        if '/' not in raw:
            other_name = f'profiles/agents/{m.agent}/{raw}.yaml'
        elif raw.startswith('profiles/'):
            other_name = raw if raw.endswith('.yaml') else raw + '.yaml'
        else:
            other_name = 'profiles/agents/' + (raw if raw.endswith('.yaml') else raw + '.yaml')
        parts = Path(other_name).parts
        require(len(parts) == 4 and parts[:3] == ('profiles', 'agents', m.agent) and Path(other_name).suffix == '.yaml',
                '--also-profiles target must belong to the same agent directory: ' + spec)
        require(other_name != self.name, '--also-profiles cannot reference the active Profile itself: ' + other_name)
        other_path = within(m.root, other_name, must_exist=True)
        other_profile, _, _ = m._read(other_path, lambda content: validate_profile(parse_yaml(content), expected=m.agent))
        require(ref in other_profile.get('resources', {}).get('plugins', {}),
                f'Plugin {ref} is not selected in target Profile {other_name}; add it with profiles copy-item first')
        other_lock_path, other_locks, _, other_lock_expected = read_locks(m, other_name)
        updated_locks = deepcopy(other_locks)
        old_other_pin = other_locks['plugins'].get(ref)
        chosen_pin = old_other_pin if (old_other_pin and all(pin[k] == old_other_pin[k] for k in ('source', 'version', 'source_fingerprint'))) else deepcopy(pin)
        updated_locks['plugins'][ref] = chosen_pin
        validate_locks(updated_locks, m.agent, other_name)
        return other_name, other_lock_path, updated_locks, other_lock_expected, updated_locks != other_locks

    def plan(self, action, ref, *, version=None, commit=None, enable=False, disabled=False, bindings=None,
             local_only=False, promote=False, also_profiles=None):
        require(action in ('install', 'upgrade', 'enable', 'disable', 'remove', 'unlock'), 'Unknown plugin operation')
        require(action != 'remove' or self.manager.agent in ('antigravity', 'claude-code'), 'Unknown plugin operation')
        require(not (version and commit), 'Choose --version or --commit, not both')
        require(not enable or action == 'upgrade', '--enable is only for upgrade')
        require(not disabled or action == 'install', '--disabled is only for install')
        require(not (local_only and promote), 'Choose --local-only or --promote, not both')
        require(not (local_only and also_profiles), '--also-profiles cannot be combined with --local-only')
        require(not (local_only or promote or also_profiles) or action in ('install', 'upgrade'),
                '--local-only/--promote/--also-profiles are only for install/upgrade')
        require(action in ('install', 'upgrade') or not (version or commit or bindings), 'Enable/disable/remove/unlock cannot select versions or bindings')
        require(commit is None or isinstance(commit, str) and COMMIT.fullmatch(commit), '--commit requires a full 40-character SHA')
        require(version is None or isinstance(version, str) and SEMVER.fullmatch(version), '--version requires exact SemVer')
        require(not bindings or action == 'install', 'Bindings can only be declared during install')
        pending = unfinished(self.manager.state_root, [str(self.manager.native_path.resolve())])
        if pending:
            raise UnfinishedRun(pending)
        self.context()
        require(not self.state or self.state['profile'] == self.name, 'Complete the Profile switch before managing one plugin')
        ref = self.resolve_ref(ref, registered=action == 'install', include_retained=action == 'remove')
        before, actual = self.installed(ref)
        candidate = deepcopy(self.profile)
        if action == 'remove' and self.manager.agent == 'claude-code':
            return self.remove_claude_code_plan(ref, candidate, before, actual)
        if action not in ('install', 'unlock'):
            require(before is not None and actual['installed'], 'Plugin is not a managed installation; use install or explicit adoption first')
        if before is not None:
            require(actual['installed'] and actual['marketplace'] and all(actual[k] == before[k] for k in ('version', 'image')),
                    'Installed plugin version or content drifted; use the existing conflict/adoption workflow')
        if action == 'remove':
            return self.remove_plan(ref, candidate, before, actual)
        if action == 'unlock':
            return self.unlock_plan(ref, candidate, before, actual)
        selected = candidate.setdefault('resources', {}).setdefault('plugins', {}).setdefault(ref, {})
        if bindings:
            require(not before, 'Existing plugin bindings require explicit Profile migration')
            selected.setdefault('bindings', {}).update(bindings)
        if action in ('enable', 'disable'):
            selected.setdefault('options', {})['enabled'] = action == 'enable'
            return self.toggle_plan(action, ref, candidate, before, actual)
        item, declared = self.definition(ref)
        old_effective = self.effective_locks['plugins'].get(ref)
        old_lock_pin = self.locks['plugins'].get(ref)
        old_local_pin = self.local_pins.get('profiles', {}).get(self.name, {}).get('plugins', {}).get(ref)
        if promote and not (version or commit):
            require(old_local_pin is not None, 'No --local-only pin found to promote; specify --version or --commit to pin explicitly')
            pin = self.package_pin(ref, item, declared, deepcopy(old_local_pin['source']),
                                   deepcopy(old_local_pin['resolution']), expected_version=old_local_pin['version'])
        elif action == 'install' and old_effective and not (version or commit):
            # Install without a selector must honor an existing lock/local pin, as legacy apply does.
            apply_pin(item, declared, old_effective)
            pin = old_effective
            self.prepare_source(pin['source'])
        else:
            source = locator(item, declared)
            if commit:
                source['commit'] = commit
            elif version:
                source['commit'] = self.resolve_release(source['repo'], version)
            pin = self.package_pin(ref, item, declared, source,
                {'kind': 'commit' if commit else 'release' if version else 'catalog',
                 'requested': commit or version or declared['commit']}, version)
        if before:
            if action == 'install':
                require(pin['version'] == before['version'], 'Plugin already installed at another version; use plugin upgrade')
                require(not disabled or not actual['enabled'], 'Plugin is installed and enabled; use plugin disable')
            elif pin['version'] != before['version']:
                require(version_order(pin['version']) > version_order(before['version']), 'Upgrade cannot downgrade; choose a newer pinned version')
            desired_enabled = True if enable else selected.get('options', {}).get('enabled', actual['enabled'])
        else:
            desired_enabled = not disabled
        selected.setdefault('options', {})['enabled'] = desired_enabled
        locks = deepcopy(self.locks)
        local_pins = deepcopy(self.local_pins)
        if local_only:
            chosen_pin = old_local_pin if (old_local_pin and all(pin[k] == old_local_pin[k] for k in ('source', 'version', 'source_fingerprint'))) else pin
            profile_entry = local_pins['profiles'].setdefault(self.name, {'agent_type': self.manager.agent, 'plugins': {}})
            profile_entry['agent_type'] = self.manager.agent
            profile_entry['plugins'][ref] = chosen_pin
            pin = chosen_pin
            pin_scope = 'local'
        else:
            # Semantically identical requests retain provenance, for true idempotency.
            if old_lock_pin and all(pin[k] == old_lock_pin[k] for k in ('source', 'version', 'source_fingerprint')):
                pin = old_lock_pin
            locks['plugins'][ref] = pin
            self._remove_local_pin(local_pins, self.name, ref)
            pin_scope = 'lock'
            # Old tools must not silently ignore the new lock and reinstall the catalog pin.
            if tuple(map(int, candidate.get('minimum_tool_version', '0.0.0').split('.'))) < (0, 8, 0):
                candidate['minimum_tool_version'] = '0.8.0'
        extra_locks = []
        seen_extra = set()
        for spec in (also_profiles or ()):
            info = self._resolve_extra_profile(spec, ref, pin)
            require(info[0] not in seen_extra, 'Duplicate --also-profiles target: ' + info[0])
            seen_extra.add(info[0])
            extra_locks.append(info)
        effective_candidate_locks, _ = merge_locks(locks, local_pins, self.manager.agent, self.name)
        self.prepare_dependencies(candidate, ref)
        deployment = self.manager.plan(selection=DeploymentScope(resources=(ref,)), prepare=False,
                                       profile_value=candidate, plugin_lock_value=effective_candidate_locks)
        return self.combine(action, ref, candidate, locks, deployment, before, pin['version'], desired_enabled,
                            local_pins=local_pins, effective_locks=effective_candidate_locks,
                            pin_scope=pin_scope, extra_locks=extra_locks)

    def unlock_plan(self, ref, candidate, before, actual):
        """Remove Profile lock and local pin for ref so it tracks catalogs.yaml again."""
        selected = candidate.get('resources', {}).get('plugins', {}).get(ref)
        require(selected is not None, 'Plugin is not selected in current Profile')
        item, declared = self.definition(ref)
        if item['source']['kind'] == 'external':
            self.prepare_source(locator(item, declared))
        locks = deepcopy(self.locks)
        locks['plugins'].pop(ref, None)
        local_pins = deepcopy(self.local_pins)
        self._remove_local_pin(local_pins, self.name, ref)
        effective_candidate_locks, _ = merge_locks(locks, local_pins, self.manager.agent, self.name)
        desired_enabled = selected.get('options', {}).get('enabled', actual['enabled'] if actual and actual['installed'] else True)
        self.prepare_dependencies(candidate, ref)
        deployment = self.manager.plan(selection=DeploymentScope(resources=(ref,)), prepare=False,
                                       profile_value=candidate, plugin_lock_value=effective_candidate_locks)
        catalog_version = None
        last_res = getattr(self.manager, 'last_resources', None)
        if last_res is not None and ref in getattr(last_res, 'rendered', {}):
            pkg = last_res.rendered[ref]['package']
            catalog_version = parse_json(pkg.files[pkg.entry]).get('version')
        return self.combine('unlock', ref, candidate, locks, deployment, before, catalog_version, desired_enabled,
                            local_pins=local_pins, effective_locks=effective_candidate_locks, pin_scope='unlocked')

    def toggle_plan(self, action, ref, candidate, before, actual):
        """Use known native ownership only; unavailable Git sources cannot prevent disabling."""
        m = self.manager
        # Enabling must not silently activate a version different from the declared lock.
        pin = self.effective_locks['plugins'].get(ref)
        if action == 'enable' and not pin:
            catalogs, _, _ = m._read(m.root / 'catalogs.yaml', lambda raw: validate_catalogs(parse_yaml(raw)))
            declared = catalogs['catalogs'].get(ref.split('@')[1])
            require(declared is not None and self.state['resources'][ref]['catalog_commit'] == declared['commit'],
                    'Catalog selection changed since installation; run install/upgrade to verify the selected version first')
        if action == 'enable' and pin:
            require(pin['version'] == before['version'] and self.state['resources'][ref]['source_fingerprint'] == pin['source_fingerprint'],
                    'Installed plugin differs from the selected lock; upgrade/install it first')
        if m.agent == 'antigravity':
            native, original, native_expected = m._read(m.native_path, lambda raw: parse_native('antigravity', raw))
            require(actual.get('config_enabled') == before.get('config_enabled'),
                    'Antigravity plugin enablement drifted outside managed state')
            desired_enabled = action == 'enable'
            updated = deepcopy(native)
            updated.setdefault('plugins', {})[before['dir']] = {'enabled': desired_enabled}
            state = deepcopy(self.state)
            plugin_state = state['resources'][ref]['native']['antigravity_plugin']
            plugin_state['enabled'] = desired_enabled
            plugin_state['config_enabled'] = desired_enabled
            changes = [
                FileChange(m.native_path, render_native('antigravity', original, updated), 'agent-settings',
                           lambda raw: parse_native('antigravity', raw), native_expected),
                FileChange(m.state_path, (json.dumps(state, indent=2, ensure_ascii=False) + '\n').encode(),
                           'managed-baseline', lambda raw: m._validate_state(parse_json(raw)), self.state_expected),
            ]
            def guard():
                _, observed = self.installed(ref)
                require(observed is not None and all(observed[k] == actual[k] for k in ('installed', 'marketplace', 'version', 'image')),
                        'Plugin changed since the usage plan was prepared')
            report = {'ready': True, 'checks': [{'name': 'managed_plugin_identity', 'status': 'passed'},
                {'name': 'effective_session', 'status': 'not_verified', 'reason': 'Existing sessions may need to reload the plugin'}],
                'blockers': [], 'decisions': [], 'activation': [{'resource': ref, 'mode': 'reload_plugins', 'verified': False}],
                'deployment_scope': DeploymentScope(resources=(ref,)).report({ref}, set(), {ref}, set()),
                'plan_id': fingerprint({'action': action, 'ref': ref, 'state': self.state_expected, 'native': native_expected})}
            deployment = FilePlan(changes, sources=m.sources, scopes=[str(m.native_path.resolve())], report=report,
                                  guards=[guard], prepare=False)
            return self.combine(action, ref, candidate, self.locks, deployment, before, before['version'], desired_enabled)
        desired = {**before, 'enabled': action == 'enable'}
        previous = {**before, 'enabled': actual['enabled']}
        operation = self.operation(ref, previous, desired)
        state = deepcopy(self.state)
        state['resources'][ref]['native']['plugin'] = desired
        state_change = FileChange(m.state_path, (json.dumps(state, indent=2, ensure_ascii=False) + '\n').encode(),
                                  'managed-baseline', lambda raw: m._validate_state(parse_json(raw)), self.state_expected)
        def guard():
            observed = operation.native(previous)
            require(all(observed[k] == actual[k] for k in ('installed', 'marketplace', 'version', 'image')),
                    'Plugin changed since the usage plan was prepared')
        report = {'ready': True, 'checks': [{'name': 'managed_plugin_identity', 'status': 'passed'},
            {'name': 'effective_session', 'status': 'not_verified', 'reason': 'Existing sessions may need to reload the plugin'}],
            'blockers': [], 'decisions': [], 'activation': [{'resource': ref, 'mode': 'reload_plugins', 'verified': False}],
            'deployment_scope': DeploymentScope(resources=(ref,)).report({ref}, set(), {ref}, set())}
        deployment = FilePlan([state_change], sources=m.sources, scopes=[str(m.native_path.resolve())], report=report,
                              native_operations=[operation], native_index=0, guards=[guard], prepare=False)
        return self.combine(action, ref, candidate, self.locks, deployment, previous, before['version'], desired['enabled'])

    def remove_plan(self, ref, candidate, before, actual):
        m = self.manager
        require(actual.get('config_enabled') == before.get('config_enabled'),
                'Antigravity plugin enablement drifted outside managed state')
        old = self.state['resources'][ref]
        plugin_root = Path(before['root'])
        require(plugin_root.resolve() == plugin_root and plugin_root == (m.native_path.parent / 'plugins' / before['dir']).resolve(),
                'Recorded plugin root differs from the bound Antigravity plugins directory')
        other_files = {path for other, row in self.state.get('resources', {}).items() if other != ref for path in row['files']}
        require(not other_files.intersection(old['files']), 'Another managed resource shares plugin files')
        world = directory_fingerprint(plugin_root)
        require(all(str(plugin_root / rel) in old['files'] for rel in world['entries']),
                'Unknown files remain in the plugin directory; remove cannot delete them')
        candidate.get('resources', {}).get('plugins', {}).pop(ref, None)
        if candidate.get('resources', {}).get('plugins') == {}:
            candidate['resources'].pop('plugins', None)
        if candidate.get('resources') == {}:
            candidate.pop('resources', None)
        locks = deepcopy(self.locks)
        locks['plugins'].pop(ref, None)
        local_pins = deepcopy(self.local_pins)
        self._remove_local_pin(local_pins, self.name, ref)
        changes = []
        for location, expected in sorted(old['files'].items()):
            path = Path(location)
            require(path.is_relative_to(plugin_root), 'Recorded plugin file escapes plugin directory')
            actual_fp = file_fingerprint(path)
            m.sources[path] = actual_fp
            require(actual_fp == expected, 'Plugin file changed since installation; resolve drift before removal')
            changes.append(FileChange(path, b'', 'plugin-remove', lambda data: None, expected, delete=True))
        native, original, native_expected = m._read(m.native_path, lambda raw: parse_native('antigravity', raw))
        if before['dir'] in native.get('plugins', {}):
            updated = deepcopy(native)
            updated['plugins'].pop(before['dir'], None)
            if not updated['plugins']:
                updated.pop('plugins', None)
            changes.append(FileChange(m.native_path, render_native('antigravity', original, updated), 'plugin-remove-config',
                                      lambda raw: parse_native('antigravity', raw), native_expected))
        state = deepcopy(self.state)
        del state['resources'][ref]
        changes.append(FileChange(m.state_path, (json.dumps(state, indent=2, ensure_ascii=False) + '\n').encode(),
                                  'managed-baseline', lambda raw: m._validate_state(parse_json(raw)), self.state_expected))
        def guard():
            world_now = directory_fingerprint(plugin_root)
            unexpected = [rel for rel in world_now['entries'] if str(plugin_root / rel) not in old['files']]
            require(not unexpected, 'Unknown files appeared in plugin directory after removal was planned')
        report = {
            'ready': True,
            'checks': [
                {'name': 'managed_plugin_identity', 'status': 'passed'},
                {'name': 'effective_session', 'status': 'not_verified', 'reason': 'Existing sessions may need to reload plugins'},
                {'name': 'storage_reclamation_notice', 'status': 'passed',
                 'reason': '本次移除生成的执行记录将作为当前 managed 状态的 Tier 0 溯源锚点保留，其 .before 备份会继续保护原 resource-baselines/*.bin 与旧源码缓存以支持 rollback；待后续有新的非空 apply 更新 managed 状态且本次运行滚出 --keep-runs 窗口后，运行 gc --only baselines 与 gc --only sources --include-unreferenced-sources 即可释放空间。'},
            ],
            'blockers': [], 'decisions': [],
            'activation': [{'resource': ref, 'mode': 'reload_plugins', 'verified': False}],
            'deployment_scope': DeploymentScope(resources=(ref,)).report({ref}, set(), {ref}, set()),
            'plan_id': fingerprint({'action': 'remove', 'ref': ref, 'state': self.state_expected, 'native': native_expected}),
        }
        deployment = FilePlan(changes, sources=m.sources, scopes=[str(m.native_path.resolve())], report=report,
                              directories={plugin_root}, guards=[guard], prepare=False)
        return self.combine('remove', ref, candidate, locks, deployment, before, None, None, local_pins=local_pins)

    def remove_claude_code_plan(self, ref, candidate, before, actual):
        m = self.manager
        record = self.state.get('resources', {}).get(ref)
        require(record is not None and record.get('kind') == 'plugin' and before is not None and actual is not None,
                'Plugin is not a managed installation; use install or explicit adoption first')
        for dest, decl in (candidate.get('bindings') or {}).items():
            for arg in decl.get('args', []):
                if isinstance(arg, dict) and arg.get('resource') == ref:
                    raise SchemaError(f'Profile binding {dest} still references plugin {ref}; remove the binding first')
        for dest, decl in (self.state.get('bindings') or {}).items():
            for arg in decl.get('args', []):
                if isinstance(arg, dict) and arg.get('resource') == ref:
                    raise SchemaError(f'Managed binding {dest} still references plugin {ref}; remove the binding first')
        is_active = bool(record.get('active', True))
        if is_active:
            require(actual['installed'] and actual['marketplace']
                    and all(actual[k] == before[k] for k in ('version', 'image', 'enabled')),
                    'Installed plugin version, content, or enabled state drifted; resolve drift before removal')
        elif actual['installed']:
            require(actual['marketplace'] and all(actual[k] == before[k] for k in ('version', 'image')),
                    'Installed plugin version or content drifted; resolve drift before removal')
        probe_op = self.operation(ref, before)
        parent = probe_op.cache_parent(before)
        current_cache = directory_fingerprint(parent)
        retained = set(before.get('retained_versions', []))
        allowed_history_dirs = {cache_version('claude-code', pin) for pin in before['history']}
        if parent.exists():
            for child in sorted(parent.iterdir()):
                if child.name in ('__pycache__', '.DS_Store', '.in_use'):
                    continue
                require(child.is_dir() and not child.is_symlink(),
                        'Native plugin cache contains unexpected non-directory or symlink entry')
                require(child.name not in retained,
                        'Unowned historical images remain; review native cache cleanup before removing this plugin')
                require(child.name in allowed_history_dirs,
                        'Native plugin cache contains unknown version directory: ' + child.name)
        versions = {name.split('/')[0] for name in current_cache['entries']}
        require(not versions.intersection(retained),
                'Unowned historical images remain; review native cache cleanup before removing this plugin')
        for version in sorted(versions):
            matching = [pin for pin in before['history'] if cache_version('claude-code', pin) == version]
            require(len(matching) == 1 and image_fingerprint(parent / version) == before['history'][matching[0]]['image'],
                    'Historical native plugin image has unknown content')
            require(not image_in_use(parent / version), 'Plugin image is in use; stop the session before removing')
        if parent.exists():
            require(not image_in_use(parent), 'Plugin image is in use; stop the session before removing')

        market = before['marketplace']
        market_root = Path(before['market_root'])
        manifest_path = Path(before['manifest'])
        plugin_name = before['selector'].split('@')[0]
        expected_market_root = (m.native_path.parent / '.claude-config-resources/marketplaces' / market).resolve()
        require(market_root.resolve() == expected_market_root
                and manifest_path.resolve() == (expected_market_root / '.claude-plugin/marketplace.json').resolve(),
                'Recorded plugin marketplace escapes the bound Claude Code directory')

        siblings = [
            (other_ref, row)
            for other_ref, row in self.state.get('resources', {}).items()
            if other_ref != ref and row.get('native', {}).get('plugin', {}).get('marketplace') == market
        ]
        installed_all = probe_op.installed_selectors()
        same_selector_other_scopes = [
            row for row in installed_all.get(before['selector'], [])
            if row.get('scope') != 'user'
        ]
        require(not same_selector_other_scopes,
                'Plugin also has a non-user (project/local) scope installation on this marketplace; remove that scope first')
        other_installed_on_market = {
            sel: rows
            for sel, rows in installed_all.items()
            if sel.endswith('@' + market)
            and sel != before['selector']
        }
        remove_marketplace = (not siblings) and (not other_installed_on_market)

        manifest_content, manifest_expected = snapshot_read(manifest_path)
        m.sources[manifest_path] = manifest_expected
        new_manifest_snapshot = None
        manifest_change = None
        if manifest_expected['exists']:
            require(before['manifest_snapshot'] == manifest_expected,
                    'Generated marketplace manifest drifted outside managed state')
            for _, sib_row in siblings:
                require(sib_row['native']['plugin']['manifest_snapshot'] == manifest_expected,
                        'Sibling plugin marketplace manifest snapshot disagrees with disk')
            manifest_doc = parse_json(manifest_content)
            require(manifest_doc.get('name') == market and isinstance(manifest_doc.get('plugins'), list),
                    'Invalid generated native marketplace')
            remaining_entries = [entry for entry in manifest_doc['plugins'] if entry.get('name') != plugin_name]
            if remove_marketplace:
                require(not remaining_entries,
                        'Generated marketplace contains unmanaged plugin entries; cannot remove marketplace')
                manifest_change = FileChange(manifest_path, b'', 'native-plugin-source', lambda data: None,
                                             manifest_expected, delete=True)
            else:
                updated_doc = deepcopy(manifest_doc)
                updated_doc['plugins'] = remaining_entries
                new_manifest_bytes = (json.dumps(updated_doc, indent=2, ensure_ascii=False) + '\n').encode()
                manifest_mode = manifest_expected.get('mode', 0o600)
                new_manifest_snapshot = {
                    'exists': True,
                    'sha256': hashlib.sha256(new_manifest_bytes).hexdigest(),
                    'mode': manifest_mode,
                }
                manifest_change = FileChange(manifest_path, new_manifest_bytes, 'native-plugin-source',
                                             parse_json, manifest_expected, manifest_mode)
        else:
            require(not is_active and not actual['installed'] and not siblings,
                    'Generated marketplace manifest is missing')

        other_files = {
            path
            for other, row in self.state.get('resources', {}).items()
            if other != ref
            for path in row.get('files', {})
        }
        require(not other_files.intersection(record.get('files', {})), 'Another managed resource shares plugin files')
        packages_root = (expected_market_root / 'packages' / plugin_name).resolve()
        directories = set()
        if packages_root.exists() or packages_root.is_symlink():
            pkg_world = directory_fingerprint(packages_root)
            require(all('sha256' in info for info in pkg_world['entries'].values()),
                    'Prepared plugin package directory contains symlinks')
            require(all(str(packages_root / rel) in record['files'] for rel in pkg_world['entries']),
                    'Unknown files remain in the prepared plugin package directory; remove cannot delete them')
            directories.add(packages_root)

        changes = []
        for location, expected in sorted(record.get('files', {}).items()):
            path = Path(location)
            require(path.resolve().is_relative_to(packages_root),
                    'Recorded plugin file escapes prepared packages directory')
            actual_fp = file_fingerprint(path)
            m.sources[path] = actual_fp
            if is_active or actual_fp['exists']:
                require(actual_fp == expected,
                        'Prepared plugin file changed since installation; resolve drift before removal')
            if actual_fp['exists']:
                changes.append(FileChange(path, b'', 'plugin-remove', lambda data: None, expected, delete=True))
        if manifest_change is not None:
            changes.append(manifest_change)

        candidate.get('resources', {}).get('plugins', {}).pop(ref, None)
        if candidate.get('resources', {}).get('plugins') == {}:
            candidate['resources'].pop('plugins', None)
        if candidate.get('resources') == {}:
            candidate.pop('resources', None)
        locks = deepcopy(self.locks)
        locks['plugins'].pop(ref, None)
        local_pins = deepcopy(self.local_pins)
        self._remove_local_pin(local_pins, self.name, ref)

        state = deepcopy(self.state)
        del state['resources'][ref]
        if new_manifest_snapshot is not None:
            for sib_ref, _ in siblings:
                state['resources'][sib_ref]['native']['plugin']['manifest_snapshot'] = deepcopy(new_manifest_snapshot)
        changes.append(FileChange(
            m.state_path,
            (json.dumps(state, indent=2, ensure_ascii=False) + '\n').encode(),
            'managed-baseline',
            lambda raw: m._validate_state(parse_json(raw)),
            self.state_expected,
        ))

        remove_op = self.operation(ref, before, mode='remove', remove_marketplace=remove_marketplace)
        needs_native = not remove_op.unchanged()
        native_operations = []
        if needs_native:
            remove_op.preflight()
            for path in remove_op.paths:
                _, snap = snapshot_read(path)
                require(path not in m.sources or m.sources[path] == snap, 'Native metadata changed during planning')
                m.sources[path] = snap
            directories.update(remove_op.directories)
            native_operations.append(remove_op)

        def guard():
            if packages_root.exists() or packages_root.is_symlink():
                world_now = directory_fingerprint(packages_root)
                unexpected = [rel for rel in world_now['entries'] if str(packages_root / rel) not in record['files']]
                require(not unexpected, 'Unknown files appeared in prepared plugin package directory after removal was planned')
            observed_installed = remove_op.installed_selectors()
            observed_same_other = [
                row for row in observed_installed.get(before['selector'], [])
                if row.get('scope') != 'user'
            ]
            require(not observed_same_other,
                    'A non-user scope installation appeared for this plugin after removal was planned')
            observed_other = {
                sel: rows
                for sel, rows in observed_installed.items()
                if sel.endswith('@' + market)
                and sel != before['selector']
            }
            require(observed_other == other_installed_on_market,
                    'Installed plugins on this marketplace changed after removal was planned')
            if not needs_native:
                require(remove_op.unchanged(), 'Native plugin state changed after removal was planned')

        report = {
            'ready': True,
            'checks': [
                {'name': 'managed_plugin_identity', 'status': 'passed'},
                {'name': 'effective_session', 'status': 'not_verified', 'reason': 'Existing sessions may need to reload plugins'},
                {'name': 'storage_reclamation_notice', 'status': 'passed',
                 'reason': '本次移除生成的执行记录将作为当前 managed 状态的 Tier 0 溯源锚点保留，其 .before 备份会继续保护原 resource-baselines/*.bin 与旧源码缓存以支持 rollback；待后续有新的非空 apply 更新 managed 状态且本次运行滚出 --keep-runs 窗口后，运行 gc --only baselines 与 gc --only sources --include-unreferenced-sources 即可释放空间。'},
            ],
            'blockers': [],
            'decisions': [],
            'activation': [{'resource': ref, 'mode': 'reload_plugins', 'verified': False}],
            'deployment_scope': DeploymentScope(resources=(ref,)).report({ref}, set(), {ref}, set()),
            'plan_id': fingerprint({
                'action': 'remove',
                'agent': 'claude-code',
                'ref': ref,
                'state': self.state_expected,
                'manifest': manifest_expected,
                'remove_marketplace': remove_marketplace,
                'needs_native': needs_native,
            }),
        }
        # Put PluginOperation(mode='remove') at native_index=0 (BEFORE all FileChange
        # deletions of packages/, marketplace.json, managed/*.json and declarations) so
        # reversed rollback restores files first and reinstalls the native plugin last.
        deployment = FilePlan(
            changes,
            sources=m.sources,
            scopes=[str(m.native_path.resolve())],
            report=report,
            directories=directories,
            native_operations=native_operations,
            native_index=0,
            guards=[guard],
            prepare=False,
        )
        before_summary = {
            'version': before['version'],
            'enabled': actual['enabled'] if actual['installed'] else before['enabled'],
        }
        return self.combine('remove', ref, candidate, locks, deployment, before_summary, None, None, local_pins=local_pins)

    def combine(self, action, ref, candidate, locks, deployment, before, version, enabled,
                *, local_pins=None, effective_locks=None, pin_scope=None, extra_locks=None):
        m = self.manager
        validate_profile(candidate, expected=m.agent)
        validate_locks(locks, m.agent, self.name)
        if local_pins is not None:
            validate_local_pins(local_pins)
        declarations = []
        if candidate != self.profile:
            declarations.append(FileChange(self.profile_path, yaml.safe_dump(candidate, allow_unicode=True, sort_keys=False).encode(),
                'plugin-profile', lambda raw: validate_profile(parse_yaml(raw), expected=m.agent), self.profile_expected))
        if locks != self.locks:
            declarations.append(FileChange(self.lock_path, yaml.safe_dump(locks, allow_unicode=True, sort_keys=False).encode(),
                'plugin-lock', lambda raw: validate_locks(parse_yaml(raw), m.agent, self.name), self.lock_expected))
        if local_pins is not None and local_pins != self.local_pins:
            if not local_pins.get('profiles') and self.local_pins_expected['exists']:
                declarations.append(FileChange(self.local_pins_path, b'', 'plugin-local-pin',
                    lambda raw: None, self.local_pins_expected, delete=True))
            else:
                declarations.append(FileChange(self.local_pins_path, yaml.safe_dump(local_pins, allow_unicode=True, sort_keys=False).encode(),
                    'plugin-local-pin', lambda raw: validate_local_pins(parse_yaml(raw)), self.local_pins_expected))
        also_updated = []
        for other_name, other_lock_path, other_locks, other_lock_expected, changed in (extra_locks or ()):
            also_updated.append(other_name)
            if changed:
                declarations.append(FileChange(other_lock_path, yaml.safe_dump(other_locks, allow_unicode=True, sort_keys=False).encode(),
                    'plugin-lock', lambda raw, a=m.agent, p=other_name: validate_locks(parse_yaml(raw), a, p), other_lock_expected))
        report = deepcopy(deployment.report)
        shown_locks = effective_locks or locks
        summary = {'resource': ref, 'action': action, 'profile': self.name,
            'before': {'version': before['version'], 'enabled': before['enabled']} if before else None,
            'after': {'version': version, 'enabled': enabled}, 'prepared_sources': self.prepared,
            'installation_scope': 'user', 'activation': 'not_verified',
            'pin_scope': pin_scope or self.lock_origins.get(ref, 'catalog'),
            'also_profiles': also_updated,
            'source': shown_locks['plugins'].get(ref, {}).get('source'),
            'resolution': shown_locks['plugins'].get(ref, {}).get('resolution')}
        tracked_targets = [change.path for change in declarations if change.owner != 'plugin-local-pin']
        if tracked_targets:
            sync_check = check_data_repo_sync_for_paths(m.root, tracked_targets, fetch=True, timeout=15)
            sync_status = sync_check.get('status')
            if sync_status == 'behind_overlap':
                overlap = sync_check['overlapping_files']
                upstream = sync_check['upstream']
                behind = sync_check['behind']
                if (sync_check.get('repo') or {}).get('dirty'):
                    msg = (
                        f"配置仓库落后 {upstream} {behind} 个提交，且远端已修改同名文件（{', '.join(overlap[:3])}）；"
                        '工作区同时有未提交改动，请先运行 `claude-config data publish` 处理改动后再重试。'
                    )
                else:
                    msg = (
                        f"配置仓库落后 {upstream} {behind} 个提交，且远端已修改同名文件（{', '.join(overlap[:3])}）；"
                        '请先运行 `claude-config data pull` 对齐远端后再重试。'
                    )
                report.setdefault('checks', []).append({
                    'name': 'data_repo_sync', 'status': 'blocked', 'code': 'data_repo_behind_overlap', 'reason': msg,
                })
                report.setdefault('blockers', []).append({
                    'code': 'data_repo_behind_overlap', 'reason': msg, 'overlapping_files': overlap,
                })
                report['ready'] = False
                summary['data_repo_sync'] = {
                    'status': 'behind_overlap', 'behind': behind, 'upstream': upstream, 'overlapping_files': overlap,
                }
            elif sync_status == 'behind_disjoint':
                upstream = sync_check['upstream']
                behind = sync_check['behind']
                report.setdefault('checks', []).append({
                    'name': 'data_repo_sync', 'status': 'warning',
                    'reason': f"配置仓库落后 {upstream} {behind} 个提交（远端改动文件不重叠，后续可运行 `claude-config data publish` 自动变基）",
                })
                summary['data_repo_sync'] = {'status': 'behind_disjoint', 'behind': behind, 'upstream': upstream}
            elif sync_status == 'fetch_failed':
                report.setdefault('checks', []).append({
                    'name': 'data_repo_sync', 'status': 'not_verified',
                    'reason': f"无法检查配置仓库远端状态（已降级继续）：{sync_check['fetch_error']}",
                })
                summary['data_repo_sync'] = {'status': 'fetch_failed', 'fetch_error': sync_check['fetch_error']}
        report['plugin_management'] = summary
        report['decisions'].append(decision(['plugins', ref], summary['before'], summary['after'],
                                           'Apply the explicitly requested plugin version and usage state'))
        report['plan_id'] = fingerprint({'deployment': report.get('plan_id'),
                                         'plugin': {k: v for k, v in summary.items() if k not in ('prepared_sources', 'data_repo_sync')}})
        # Native installation and managed-baseline steps precede declarations. All
        # are in one journal: failure unwinds them in reverse, including Profile/lock.
        return FilePlan([*deployment.changes, *declarations], sources=m.sources, scopes=deployment.scopes, report=report,
            native_operations=deployment.native_operations, steps=[*deployment.steps, *declarations],
            directories=deployment.directories, guards=[*deployment.guards, *self.resolver.guards])

    def inventory(self, ref=None):
        self.context()
        refs = self.profile.get('resources', {}).get('plugins', {})
        retained = {key for key, row in self.state.get('resources', {}).items() if row['kind'] == 'plugin'}
        names = [self.resolve_ref(ref, include_retained=True)] if ref else sorted(set(refs) | retained)
        rows = []
        for name in names:
            pin_source = self.lock_origins.get(name, 'catalog')
            row = {'resource': name, 'profile': self.name, 'selected': name in refs,
                'desired_enabled': refs.get(name, {}).get('options', {}).get('enabled'),
                'locked_version': self.effective_locks['plugins'].get(name, {}).get('version'),
                'profile_locked_version': self.locks['plugins'].get(name, {}).get('version'),
                'local_pin_version': self.local_pins.get('profiles', {}).get(self.name, {}).get('plugins', {}).get(name, {}).get('version'),
                'pin_source': pin_source,
                'session_verified': False}
            row['selected_version'] = row['locked_version'] if name in refs else None
            row['declaration_verified'] = row['selected_version'] is not None
            if name in refs and not row['selected_version']:
                try:
                    package = self.resolver.resolve(self.profile, {name}, source_only=True)[name]
                    row['selected_version'] = parse_json(package.files[package.entry]).get('version')
                    row['declaration_verified'] = True
                except (ValueError, OSError):
                    pass  # A status query never downloads missing sources.
            try:
                previous, actual = self.installed(name)
                row.update(managed=previous is not None, installed=bool(actual and actual['installed']),
                           installed_version=actual['version'] if actual else None, enabled=actual['enabled'] if actual and actual['installed'] else None)
                row['status'] = 'not_installed' if not row['installed'] else 'in_sync'
                if actual and previous and (not actual['marketplace'] or any(actual[k] != previous[k] for k in ('version', 'image'))):
                    row['status'] = 'drift'
                if row['installed'] and (row['selected_version'] and row['selected_version'] != row['installed_version'] or
                    row['desired_enabled'] is not None and row['desired_enabled'] != row['enabled']):
                    row['status'] = 'out_of_sync'
            except (SchemaError, OSError):
                row.update(status='unverified', installed=None)
            if name not in refs:
                row['status'] = 'retained_unselected' if row.get('installed') else row['status']
            rows.append(row)
        return {'ready': True, 'checks': [], 'decisions': [], 'blockers': [], 'plugins': rows}
