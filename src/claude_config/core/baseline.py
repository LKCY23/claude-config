"""Select a prepared released catalog without deployment or Git checkout mutation."""
from copy import deepcopy
import hashlib
from pathlib import Path

import yaml

from .catalog import CatalogResolver, git, verify_git
from .catalog_schema import validate_catalog
from .machine_profiles import MachineProfiles
from .merge import MergePlan
from .native import parse_json, parse_yaml, snapshot_read
from .schema import (COMMIT, RESOURCE_KINDS, SchemaError, closed, profile_yaml_files, require,
                     validate_catalogs, validate_machine, validate_profile, within)
from .transaction import FileChange, FilePlan


def default_agent_for_machine(machine_path, preferred=('claude-code', 'codex', 'antigravity')):
    """Return the first bound agent declared by the machine configuration."""
    profiles = MachineProfiles(Path(machine_path).expanduser().absolute(), strict=False)
    agents = profiles.effective.get('agents', {})
    for name in preferred:
        if name in agents:
            return name
    for name in agents:
        return name
    raise SchemaError('machine.yaml 未绑定任何 agent，请使用 --agent 明确指定')


def catalog_target(old, alias, commit, source_map=None):
    """Changing repository/path requires a reviewed, exact old-to-new mapping."""
    target = {**old, 'commit': commit}
    if source_map is None:
        return target
    closed(source_map, ('schema_version', 'catalogs'), ('schema_version', 'catalogs'), 'catalog source map')
    require(type(source_map['schema_version']) is int and source_map['schema_version'] == 1,
            'Unknown catalog source map version')
    require(isinstance(source_map['catalogs'], dict) and alias in source_map['catalogs'],
            'Source map must explicitly name the selected catalog')
    for name, entry in source_map['catalogs'].items():
        closed(entry, ('from', 'to'), ('from', 'to'), 'catalog source mapping')
        for side in ('from', 'to'):
            validate_catalogs({'schema_version': 1, 'catalogs': {name: entry[side]}})
    entry = source_map['catalogs'][alias]
    require(old in (entry['from'], entry['to']), 'Current catalog differs from the reviewed source map')
    require(entry['to']['commit'] == commit, 'Requested commit differs from the source map')
    return deepcopy(entry['to'])


def validate_record(record, target):
    keys = ('schema_version', 'kind', 'repo', 'commit', 'catalog_path', 'catalog_sha256', 'validation')
    closed(record, keys, keys, 'baseline release record')
    require(type(record['schema_version']) is int and record['schema_version'] == 1
            and record['kind'] == 'claudespace-baseline', 'Unknown release record format')
    require(all(isinstance(record[key], str) for key in ('repo', 'commit', 'catalog_path', 'catalog_sha256')),
            'Release identity fields must be strings')
    require(record['repo'].lower() == target['repo'].lower() and record['commit'] == target['commit']
            and record['catalog_path'] == target['path'], 'Release identity differs from the selected catalog')
    require(len(record['catalog_sha256']) == 64 and all(c in '0123456789abcdef' for c in record['catalog_sha256']),
            'Invalid release catalog fingerprint')
    require(record['validation'] == {'status': 'passed', 'level': 'structural', 'scope': 'catalog-schema'},
            'Unsupported or failed release validation record')


def baseline_group(catalogs, alias):
    entries = catalogs['catalogs']
    repo = entries[alias]['repo'].lower()
    if 'claudespace-external' in entries and entries['claudespace-external']['repo'].lower() == repo:
        return [name for name, entry in entries.items() if entry['repo'].lower() == repo]
    return [alias]


def released_catalog(manager, alias, target, root, release_record):
    record, _, _ = manager._read(Path(release_record).absolute(), parse_json)
    validate_record(record, target)
    file = within(root, target['path']) / 'catalog.json'
    value, raw, _ = manager._read(file, parse_json)
    validate_catalog(value)
    require(value['name'] == alias and raw == git(root, 'show', target['commit'] + ':' + file.relative_to(root).as_posix()), 'Candidate catalog identity or committed bytes differ')
    require(record['catalog_sha256'] == hashlib.sha256(raw).hexdigest(), 'Release catalog fingerprint differs from prepared contents')
    return value


def adopt_baseline(manager, alias, commit, checkout, release_record, source_map=None):
    require(isinstance(commit, str) and COMMIT.fullmatch(commit), 'Baseline adoption requires a full lowercase commit SHA')
    catalogs_path = manager.root / 'catalogs.yaml'
    catalogs, original, expected = manager._read(catalogs_path, lambda data: validate_catalogs(parse_yaml(data)))
    require(alias in catalogs['catalogs'] and alias in manager.machine['catalog_roots'], 'Catalog adoption requires an existing declared and bound alias')
    old = catalogs['catalogs'][alias]
    mapping = manager._read(Path(source_map).absolute(), parse_yaml)[0] if source_map else None
    target = catalog_target(old, alias, commit, mapping)
    aliases = baseline_group(catalogs, alias)
    require(len(aliases) == 1 or mapping is None, 'Repository adoption expects stable catalog paths')
    targets = {name: {**catalogs['catalogs'][name], 'commit': commit} for name in aliases}
    targets[alias] = target
    reference = Path(checkout).absolute()
    root = reference.resolve()
    manager.references[reference] = root
    verify_git(root, target['repo'], commit)
    values = {}
    adopted_records = []
    adopted_commits = {(target['repo'], commit)}
    for name, selected_target in targets.items():
        require(name in manager.machine['catalog_roots'], 'Catalog is not bound: ' + name)
        record_path = Path(release_record) if name == alias else Path(release_record).parent / (name + '.baseline.json')
        adopted_records.append(record_path)
        adopted_commits.add((selected_target['repo'], selected_target['commit']))
        values[name] = released_catalog(manager, name, selected_target, root, record_path)
        for item in values[name].get('resources', {}).values():
            src = item.get('source') or {}
            if src.get('kind') in ('external', 'submodule') and src.get('repo') and src.get('commit'):
                adopted_commits.add((src['repo'], src['commit']))
    checks = [{'name': 'release_record', 'status': 'passed', 'level': 'structural', 'reason': 'Prepared release identity and committed registry bytes verified; no resource business logic is executed'}]
    if mapping:
        checks.append({'name': 'catalog_source_map', 'status': 'passed',
                       'reason': 'Exact previous and selected repository, commit and catalog path match the explicit source map'})
    impacts, guards = [], []
    directories = set()
    for agent in ('claude-code', 'codex', 'antigravity'):
        directory = manager.root / 'profiles/agents' / agent
        directories.add(directory)
        for path in profile_yaml_files(directory):
            profile, _, _ = manager._read(path, parse_yaml)
            validate_profile(profile, expected=agent)
            selections = {ref for entries in profile.get('resources', {}).values() for ref in entries}
            selected = [(group, ref) for group, entries in profile.get('resources', {}).items() for ref in entries if ref.split('@')[1] in values]
            if not selected:
                continue
            affected = []
            for group, ref in selected:
                identifier, catalog_name = ref.split('@')
                item = values[catalog_name]['resources'].get(identifier)
                require(item is not None and item['kind'] == RESOURCE_KINDS[group], 'New baseline removes or reclassifies a selected resource')
                require(agent in item['compatibility'] and item['compatibility'][agent]['validation']['status'] != 'failed', 'New baseline lacks passing/unevaluated compatibility for an affected Profile')
                require(all(dep in selections for dep in item['requires'].get('resources', [])), 'New baseline adds an unselected resource dependency')
                affected.append(ref)
            impacts.append({'profile': path.relative_to(manager.root).as_posix(), 'agent_type': agent, 'resources': affected,
                            'bound': manager.machine['agents'].get(agent, {}).get('profile') == path.relative_to(manager.root).as_posix()})
    candidate = deepcopy(catalogs)
    candidate['catalogs'].update(targets)
    roots = dict.fromkeys(aliases, str(root))
    # Parse every affected prepared package, including exact external/submodule
    # sources and dependency cycles, through the existing trusted resolver.
    for impact in impacts:
        profile_path = manager.root / impact['profile']
        profile = parse_yaml(snapshot_read(profile_path)[0])
        preview = type(manager)(manager.machine_path, impact['agent_type'], probe=manager.probe) if impact['agent_type'] in manager.machine['agents'] else None
        if preview is None:
            # Unbound Profiles still use this Machine's prepared source roots;
            # no executable or deployment target is inferred for them.
            from types import SimpleNamespace
            preview = SimpleNamespace(agent=impact['agent_type'], root=manager.root, state_root=manager.state_root,
                                      machine=deepcopy(manager.machine), sources=manager.sources, references=manager.references, _read=manager._read)
        preview.machine = deepcopy(manager.machine)
        preview.machine['catalog_roots'].update(roots)
        resolver = CatalogResolver(preview)
        resolver.catalogs = candidate
        resolver.resolve(profile, selected=set(impact['resources']), source_only=True)
        guards += resolver.guards
        manager.sources.update(preview.sources)
        manager.references.update(preview.references)
        checks.append({'name': 'affected_sources', 'status': 'passed', 'profile': impact['profile'], 'reason': 'Exact selected bodies and explicit dependencies are prepared'})
    desired_roots = {}
    for name, selected_target in targets.items():
        expected_checkout = (
            manager.state_root / 'sources' / selected_target['repo'].replace('/', '--') / commit
        ).resolve()
        if manager.local_machine['catalog_roots'].get(name) == 'auto' and root == expected_checkout:
            desired_roots[name] = 'auto'
        else:
            desired_roots[name] = str(root)
    machine = deepcopy(manager.local_machine)
    machine['catalog_roots'].update(desired_roots)
    merge = MergePlan({'catalogs': targets, 'catalog_roots': desired_roots},
                      {'catalogs': catalogs['catalogs'], 'catalog_roots': manager.local_machine['catalog_roots']},
                      source={'kind': 'released-baseline', 'file': str(release_record)}, destination={'kind': 'catalog-selection'},
                      scope=[f'/catalogs/{name}/{key}' for name in aliases for key in ('repo', 'commit', 'path')]
                            + [f'/catalog_roots/{name}' for name in aliases])
    report = merge.report()
    report.update(operation='adopt-baseline', agent_type=manager.agent, ready=True, impacts=impacts)
    report['catalog_source'] = {'catalog': alias, 'previous': old, 'selected': target,
                                'source_map': str(source_map) if source_map else None}
    report['adopted_catalogs'] = aliases
    report['checks'] += checks
    def guard(data):
        verify_git(root, target['repo'], commit)
        for check in guards:
            check()
        for path, actual in manager.references.items():
            require(path.resolve() == actual, 'Prepared baseline source binding changed')
    changes = [FileChange(catalogs_path, original if catalogs == candidate else yaml.safe_dump(candidate, sort_keys=False, allow_unicode=True).encode(),
                          'catalog-baseline-selection', lambda data: (guard(data), validate_catalogs(parse_yaml(data))), expected),
               FileChange(manager.machine_path, snapshot_read(manager.machine_path)[0] if machine == manager.local_machine else yaml.safe_dump(machine, sort_keys=False, allow_unicode=True).encode(),
                          'catalog-prepared-root', lambda data: (guard(data), validate_machine(parse_yaml(data))), manager.sources[manager.machine_path])]
    plan = FilePlan(changes, sources=manager.sources, scopes=[str(manager.native_path.resolve())], report=report, directories=directories)
    plan._adopted_pins = {
        'repos_commits': sorted(adopted_commits),
        'release_records': adopted_records,
    }
    return plan
