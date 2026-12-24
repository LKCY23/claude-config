"""Hard-gated inspection and forgetting of orphaned active=False managed records."""
from copy import deepcopy
import errno
import json
import os
from pathlib import Path
import re

from .journal import unfinished
from .merge import fingerprint
from .native import parse_json, parse_json_or_empty, parse_native, snapshot_read
from .resources import END, START
from .schema import REF, SchemaError, require
from .transaction import FileChange, FilePlan, PlanStale, UnfinishedRun

_BASELINE_SHA_RE = re.compile(r'^[0-9a-f]{64}$')
_BASELINE_PATH_RE = re.compile(r'resource-baselines/([0-9a-f]{64})\.bin\Z')

STORAGE_RECLAMATION_NOTICE = (
    '本次清理生成的执行记录将作为当前 managed 状态的 Tier 0 溯源锚点保留，'
    '其 .before 备份会继续保护原 resource-baselines/*.bin 与旧源码缓存以支持 rollback；'
    '待后续有新的非空 apply 更新 managed 状态且本次运行滚出 --keep-runs 窗口后，'
    '运行 gc --only baselines 与 gc --only sources --include-unreferenced-sources 即可释放空间。'
)


def _extract_baseline_shas(obj, out):
    if isinstance(obj, str):
        if _BASELINE_SHA_RE.fullmatch(obj):
            return
        m = _BASELINE_PATH_RE.search(obj)
        if m:
            out.add(m.group(1))
    elif isinstance(obj, dict):
        for v in obj.values():
            _extract_baseline_shas(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _extract_baseline_shas(v, out)


def _record_baseline_shas(record):
    shas = set()
    review = (record.get('native') or {}).get('review')
    if isinstance(review, dict):
        for bucket in ('files', 'registration', 'instruction'):
            val = review.get(bucket)
            if isinstance(val, str) and _BASELINE_SHA_RE.fullmatch(val):
                shas.add(val)
            elif isinstance(val, dict):
                for item in val.values():
                    if isinstance(item, str) and _BASELINE_SHA_RE.fullmatch(item):
                        shas.add(item)
    _extract_baseline_shas(record, shas)
    return shas


def _check_path_absent(path_like, code, label, residues):
    path = Path(path_like)
    try:
        os.lstat(path)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return
        residues.append({
            'code': 'path_unreadable',
            'path': str(path),
            'reason': f'无法检查路径状态（{label}）：{exc.strerror or exc}',
        })
        return
    residues.append({
        'code': code,
        'path': str(path),
        'reason': f'{label}：{path}',
    })


def _read_config_checked(path, parser, residues, label):
    path = Path(path)
    try:
        os.lstat(path)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        residues.append({
            'code': 'native_config_unreadable',
            'path': str(path),
            'reason': f'无法读取{label}：{exc.strerror or exc}',
        })
        return None
    try:
        raw, _ = snapshot_read(path)
        parsed = parser(raw)
        if not isinstance(parsed, dict):
            residues.append({
                'code': 'native_config_unreadable',
                'path': str(path),
                'reason': f'{label} 根节点不是对象，已按 Fail-Closed 阻断',
            })
            return None
        return parsed
    except (OSError, ValueError, SchemaError) as exc:
        residues.append({
            'code': 'native_config_unreadable',
            'path': str(path),
            'reason': f'{label}无法解析，已按 Fail-Closed 阻断：{exc}',
        })
        return None


def _expect_mapping(parent, key, path, residues, label):
    if key not in parent or parent[key] is None:
        return {}
    val = parent[key]
    if not isinstance(val, dict):
        residues.append({
            'code': 'native_config_unreadable',
            'path': str(path),
            'reason': f'{label} 中的 {key} 不是对象，已按 Fail-Closed 阻断',
        })
        return None
    return val


def _expect_list(parent, key, path, residues, label):
    if key not in parent or parent[key] is None:
        return []
    val = parent[key]
    if not isinstance(val, list):
        residues.append({
            'code': 'native_config_unreadable',
            'path': str(path),
            'reason': f'{label} 中的 {key} 不是列表，已按 Fail-Closed 阻断',
        })
        return None
    return val


def _recommended_action(agent, ref, record, residues, selected):
    if not residues:
        return f'claude-config residuals forget {ref} --agent {agent}'
    if ref in selected:
        return '先从当前 Profile 移除该资源声明，再执行对应的卸载或退役命令'
    kind = record.get('kind')
    if kind == 'plugin' and agent in ('claude-code', 'antigravity'):
        return f'claude-config plugin remove {ref} --agent {agent}'
    if kind == 'skill':
        return f'claude-config retire-skills --agent {agent} --resource {ref}'
    return '先手动移除上述原生文件或配置残留，再重新运行 residuals forget'


def inspect_residual(manager, state, profile, ref, *, all_baseline_shas=None):
    resources = state.get('resources', {})
    require(ref in resources, 'Resource is not recorded in managed state: ' + ref)
    record = resources[ref]
    require(record.get('active') is False,
            'Only inactive (active=False) residual records can be inspected/forgotten')

    selected = {r for entries in (profile.get('resources') or {}).values() for r in entries}
    residues = []
    if ref in selected:
        residues.append({
            'code': 'resource_selected_in_profile',
            'path': ref,
            'reason': f'资源 {ref} 仍在当前 Profile 中声明，不可直接遗忘记录',
        })
    for source_label, bindings in (('Profile', profile.get('bindings') or {}), ('managed', state.get('bindings') or {})):
        for dest, decl in bindings.items():
            for arg in decl.get('args', []):
                if isinstance(arg, dict) and arg.get('resource') == ref:
                    residues.append({
                        'code': 'binding_references_resource',
                        'path': dest,
                        'reason': f'{source_label} 绑定 {dest} 仍引用了资源 {ref}',
                    })

    # 1. Recorded managed files (aggregated to keep reports compact even for 5,000+ file plugins)
    recorded_existing = []
    recorded_unreadable = []
    for loc in sorted(record.get('files') or {}):
        p = Path(loc)
        try:
            os.lstat(p)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                continue
            recorded_unreadable.append((str(p), exc.strerror or str(exc)))
        else:
            recorded_existing.append(str(p))
    if recorded_unreadable:
        sample_p, sample_err = recorded_unreadable[0]
        residues.append({
            'code': 'path_unreadable',
            'path': sample_p,
            'count': len(recorded_unreadable),
            'sample_paths': [p for p, _ in recorded_unreadable[:5]],
            'reason': f'无法检查 {len(recorded_unreadable)} 个受管资源文件状态（示例：{sample_p}: {sample_err}）',
        })
    if recorded_existing:
        sample = recorded_existing[:5]
        residues.append({
            'code': 'recorded_file_exists',
            'path': sample[0],
            'count': len(recorded_existing),
            'sample_paths': sample,
            'reason': (
                f'受管资源文件仍存在于磁盘：{sample[0]}'
                if len(recorded_existing) == 1
                else f'仍有 {len(recorded_existing)} 个受管资源文件存在于磁盘（示例：{sample[0]}）'
            ),
        })

    # 2. Recorded cache directory
    cache = record.get('cache')
    if cache:
        _check_path_absent(cache, 'cache_directory_exists', '受管资源缓存目录仍存在于磁盘', residues)

    native = record.get('native') or {}
    # 3. Native root directory (skills / antigravity plugins)
    if native.get('root'):
        _check_path_absent(native['root'], 'native_root_exists', '原生资源目录仍存在于磁盘', residues)

    # 4. Native plugin (Claude Code / Codex)
    if 'plugin' in native and isinstance(native['plugin'], dict):
        pl = native['plugin']
        selector = pl.get('selector', '')
        market = pl.get('marketplace', '')
        plugin_name = selector.split('@')[0] if '@' in selector else ''
        has_siblings = any(
            other != ref and row.get('native', {}).get('plugin', {}).get('marketplace') == market
            for other, row in resources.items()
        )
        if market and plugin_name:
            cache_dir = manager.native_path.parent / 'plugins/cache' / market / plugin_name
            _check_path_absent(cache_dir, 'native_plugin_cache_exists', '原生插件缓存目录仍存在于磁盘', residues)
            if pl.get('market_root'):
                packages_dir = Path(pl['market_root']) / 'packages' / plugin_name
                _check_path_absent(packages_dir, 'native_plugin_packages_exists', '受管插件 packages 目录仍存在于磁盘', residues)
        manifest_path = pl.get('manifest')
        if manifest_path:
            if not has_siblings:
                _check_path_absent(manifest_path, 'marketplace_manifest_exists', '独占 marketplace.json 仍存在于磁盘', residues)
            else:
                try:
                    os.lstat(Path(manifest_path))
                except OSError as exc:
                    if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                        for other, row in resources.items():
                            sib_pl = row.get('native', {}).get('plugin') if other != ref else None
                            if sib_pl and sib_pl.get('marketplace') == market and sib_pl.get('manifest_snapshot') != {'exists': False}:
                                residues.append({
                                    'code': 'sibling_manifest_snapshot_mismatch',
                                    'path': str(manifest_path),
                                    'reason': f'共享 marketplace.json 已缺失，但同 marketplace 的其他受管插件 {other} 仍依赖该清单',
                                })
                                break
                    else:
                        residues.append({
                            'code': 'marketplace_manifest_unreadable',
                            'path': str(manifest_path),
                            'reason': f'无法检查 marketplace.json：{exc.strerror or exc}',
                        })
                else:
                    manifest_doc = _read_config_checked(manifest_path, parse_json, residues, 'marketplace.json')
                    if isinstance(manifest_doc, dict):
                        plugins_list = _expect_list(manifest_doc, 'plugins', manifest_path, residues, 'marketplace.json')
                        if plugins_list is not None:
                            if any(not isinstance(e, dict) for e in plugins_list):
                                residues.append({
                                    'code': 'marketplace_manifest_unreadable',
                                    'path': str(manifest_path),
                                    'reason': 'marketplace.json plugins 包含非对象条目，已按 Fail-Closed 阻断',
                                })
                            elif any(e.get('name') == plugin_name for e in plugins_list):
                                residues.append({
                                    'code': 'marketplace_manifest_entry_exists',
                                    'path': str(manifest_path),
                                    'reason': f'marketplace.json 中仍包含插件条目 {plugin_name}',
                                })
                            else:
                                try:
                                    _, actual_manifest_fp = snapshot_read(Path(manifest_path))
                                    for other, row in resources.items():
                                        sib_pl = row.get('native', {}).get('plugin') if other != ref else None
                                        if sib_pl and sib_pl.get('marketplace') == market and sib_pl.get('manifest_snapshot') != actual_manifest_fp:
                                            residues.append({
                                                'code': 'sibling_manifest_snapshot_mismatch',
                                                'path': str(manifest_path),
                                                'reason': f'同 marketplace 的其他受管插件 {other} 的 manifest_snapshot 与当前 marketplace.json 不一致',
                                            })
                                            break
                                except OSError as exc:
                                    residues.append({
                                        'code': 'marketplace_manifest_unreadable',
                                        'path': str(manifest_path),
                                        'reason': f'无法校验 marketplace.json 指纹：{exc}',
                                    })
        if manager.agent == 'claude-code':
            inst_path = manager.native_path.parent / 'plugins/installed_plugins.json'
            inst_doc = _read_config_checked(inst_path, parse_json, residues, 'installed_plugins.json')
            if isinstance(inst_doc, dict):
                plugins_map = _expect_mapping(inst_doc, 'plugins', inst_path, residues, 'installed_plugins.json')
                if plugins_map is not None and selector in plugins_map:
                    rows = plugins_map[selector]
                    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                        residues.append({
                            'code': 'native_config_unreadable',
                            'path': str(inst_path),
                            'reason': f'installed_plugins.json 中 {selector} 结构异常，已按 Fail-Closed 阻断',
                        })
                    elif rows:
                        residues.append({
                            'code': 'native_plugin_installed',
                            'path': str(inst_path),
                            'reason': f'installed_plugins.json 中仍存在插件 {selector} 的安装记录',
                        })
            known_path = manager.native_path.parent / 'plugins/known_marketplaces.json'
            known_doc = _read_config_checked(known_path, parse_json, residues, 'known_marketplaces.json')
            if isinstance(known_doc, dict) and not has_siblings and market in known_doc:
                residues.append({
                    'code': 'native_marketplace_registered',
                    'path': str(known_path),
                    'reason': f'known_marketplaces.json 中仍注册着独占 marketplace {market}',
                })
            cfg = _read_config_checked(manager.native_path, lambda b: parse_native('claude-code', b), residues, 'settings.json')
            if isinstance(cfg, dict):
                enabled_map = _expect_mapping(cfg, 'enabledPlugins', manager.native_path, residues, 'settings.json')
                if enabled_map is not None and selector in enabled_map:
                    residues.append({
                        'code': 'native_config_entry_exists',
                        'path': str(manager.native_path),
                        'reason': f'settings.json enabledPlugins 中仍存在 {selector}',
                    })
                extra_map = _expect_mapping(cfg, 'extraKnownMarketplaces', manager.native_path, residues, 'settings.json')
                if extra_map is not None and not has_siblings and market in extra_map:
                    residues.append({
                        'code': 'native_config_entry_exists',
                        'path': str(manager.native_path),
                        'reason': f'settings.json extraKnownMarketplaces 中仍存在独占 marketplace {market}',
                    })
        elif manager.agent == 'codex':
            cfg = _read_config_checked(manager.native_path, lambda b: parse_native('codex', b), residues, 'config.toml')
            if isinstance(cfg, dict):
                plugins_map = _expect_mapping(cfg, 'plugins', manager.native_path, residues, 'config.toml')
                if plugins_map is not None and selector in plugins_map:
                    residues.append({
                        'code': 'native_config_entry_exists',
                        'path': str(manager.native_path),
                        'reason': f'config.toml plugins 中仍存在 {selector}',
                    })
                markets_map = _expect_mapping(cfg, 'marketplaces', manager.native_path, residues, 'config.toml')
                if markets_map is not None and not has_siblings and market in markets_map:
                    residues.append({
                        'code': 'native_config_entry_exists',
                        'path': str(manager.native_path),
                        'reason': f'config.toml marketplaces 中仍存在独占 marketplace {market}',
                    })

    # 5. Antigravity plugin
    if 'antigravity_plugin' in native and isinstance(native['antigravity_plugin'], dict):
        ag = native['antigravity_plugin']
        if ag.get('root'):
            _check_path_absent(ag['root'], 'native_root_exists', 'Antigravity 插件目录仍存在', residues)
        cfg = _read_config_checked(manager.native_path, lambda b: parse_native('antigravity', b), residues, 'config.json')
        if isinstance(cfg, dict):
            plugins_map = _expect_mapping(cfg, 'plugins', manager.native_path, residues, 'config.json')
            if plugins_map is not None and ag.get('dir') in plugins_map:
                residues.append({
                    'code': 'native_config_entry_exists',
                    'path': str(manager.native_path),
                    'reason': f"config.json plugins 中仍存在 {ag.get('dir')}",
                })

    # 6. Native MCP / Hook registration
    if 'registration' in native and isinstance(native['registration'], dict):
        reg = native['registration']
        reg_path = Path(reg['path'])
        if reg_path.resolve() == manager.native_path.resolve():
            parser = lambda b: parse_native(manager.agent, b)
        elif manager.agent == 'antigravity' and reg_path.name in ('mcp_config.json', 'hooks.json'):
            parser = parse_json_or_empty
        else:
            parser = parse_json
        reg_doc = _read_config_checked(reg_path, parser, residues, reg_path.name)
        if isinstance(reg_doc, dict):
            if reg.get('kind') == 'mcp':
                key = 'mcp_servers' if manager.agent == 'codex' else 'mcpServers'
                servers_map = _expect_mapping(reg_doc, key, reg_path, residues, reg_path.name)
                if servers_map is not None and reg.get('name') in servers_map:
                    residues.append({
                        'code': 'native_registration_exists',
                        'path': str(reg_path),
                        'reason': f"{reg_path.name} {key} 中仍存在 MCP 注册 {reg.get('name')}",
                    })
            elif reg.get('kind') == 'hook':
                if 'name' in reg:
                    if reg['name'] in reg_doc:
                        residues.append({
                            'code': 'native_registration_exists',
                            'path': str(reg_path),
                            'reason': f"{reg_path.name} 中仍存在 Hook 注册 {reg['name']}",
                        })
                else:
                    hooks_map = _expect_mapping(reg_doc, 'hooks', reg_path, residues, reg_path.name)
                    if hooks_map is not None:
                        for group in reg.get('groups', []):
                            ev = group.get('event')
                            if ev not in hooks_map or hooks_map[ev] is None:
                                continue
                            rows = hooks_map[ev]
                            if not isinstance(rows, list):
                                residues.append({
                                    'code': 'native_config_unreadable',
                                    'path': str(reg_path),
                                    'reason': f"{reg_path.name} hooks.{ev} 不是列表，已按 Fail-Closed 阻断",
                                })
                                continue
                            if any(fingerprint(row) == group.get('sha256') for row in rows):
                                residues.append({
                                    'code': 'native_registration_exists',
                                    'path': str(reg_path),
                                    'reason': f"{reg_path.name} hooks.{ev} 中仍存在受管 Hook 条目",
                                })

    # 7. Skill control override
    if 'skill_control' in native and isinstance(native['skill_control'], dict):
        ctrl = native['skill_control']
        cfg = _read_config_checked(manager.native_path, lambda b: parse_native(manager.agent, b), residues, manager.native_path.name)
        if isinstance(cfg, dict):
            if manager.agent == 'claude-code':
                overrides = _expect_mapping(cfg, 'skillOverrides', manager.native_path, residues, 'settings.json')
                if overrides is not None and ctrl.get('name') in overrides:
                    residues.append({
                        'code': 'native_config_entry_exists',
                        'path': str(manager.native_path),
                        'reason': f"settings.json skillOverrides 中仍存在 {ctrl.get('name')}",
                    })
                plugin_sel = ctrl.get('plugin_selector')
                if plugin_sel:
                    enabled_map = _expect_mapping(cfg, 'enabledPlugins', manager.native_path, residues, 'settings.json')
                    if enabled_map is not None and plugin_sel in enabled_map:
                        residues.append({
                            'code': 'native_config_entry_exists',
                            'path': str(manager.native_path),
                            'reason': f'settings.json enabledPlugins 中仍存在技能插件控制项 {plugin_sel}',
                        })
            elif manager.agent == 'codex':
                skills_map = _expect_mapping(cfg, 'skills', manager.native_path, residues, 'config.toml')
                if skills_map is not None:
                    rows = _expect_list(skills_map, 'config', manager.native_path, residues, 'config.toml skills')
                    entry_path = (ctrl.get('entry') or {}).get('path')
                    resolved_entry = Path(entry_path).resolve() if isinstance(entry_path, str) and entry_path else None
                    identity = native.get('identity')
                    if rows is not None:
                        for r in rows:
                            if not isinstance(r, dict):
                                residues.append({
                                    'code': 'native_config_unreadable',
                                    'path': str(manager.native_path),
                                    'reason': 'config.toml skills.config 包含非对象条目，已按 Fail-Closed 阻断',
                                })
                                break
                            r_path = r.get('path')
                            path_match = False
                            if resolved_entry is not None and isinstance(r_path, str) and r_path:
                                try:
                                    path_match = Path(r_path).resolve() == resolved_entry
                                except OSError:
                                    path_match = r_path == entry_path
                            name_match = bool(identity) and r.get('name') == identity
                            if path_match or name_match:
                                residues.append({
                                    'code': 'native_config_entry_exists',
                                    'path': str(manager.native_path),
                                    'reason': f"config.toml skills.config 中仍存在 {r_path or r.get('name')}",
                                })
                                break

    # 8. Instruction managed block
    gb = native.get('global_block')
    instruction_paths = set()
    if isinstance(gb, dict) and isinstance(gb.get('path'), str):
        instruction_paths.add(Path(gb['path']))
    if record.get('kind') == 'instruction':
        default_instr = manager.native_path.parent / ('CLAUDE.md' if manager.agent == 'claude-code' else 'AGENTS.md')
        other_owns = any(
            other != ref and isinstance((row.get('native') or {}).get('global_block'), dict)
            and Path(row['native']['global_block']['path']).resolve() == default_instr.resolve()
            for other, row in resources.items()
        )
        if not other_owns:
            instruction_paths.add(default_instr)
    for instr_path in sorted(instruction_paths):
        try:
            os.lstat(instr_path)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                continue
            residues.append({
                'code': 'instruction_file_unreadable',
                'path': str(instr_path),
                'reason': f'无法检查全局指令文件：{exc.strerror or exc}',
            })
            continue
        try:
            raw, _ = snapshot_read(instr_path)
            text = raw.decode('utf-8')
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            residues.append({
                'code': 'instruction_file_unreadable',
                'path': str(instr_path),
                'reason': f'全局指令文件无法读取，已按 Fail-Closed 阻断：{exc}',
            })
            continue
        if START in text or END in text:
            residues.append({
                'code': 'instruction_block_exists',
                'path': str(instr_path),
                'reason': f'{instr_path.name} 中仍存在受管指令块（{START}）',
            })

    # 9. Standalone agent / rule native file (if not owned by another resource)
    kind = record.get('kind')
    if kind in ('agent', 'rule') and isinstance(native.get('identity'), str):
        ext = '.md' if manager.agent in ('claude-code', 'antigravity') else ('.toml' if kind == 'agent' else '.rules')
        folder = 'agents' if kind == 'agent' else 'rules'
        target = manager.native_path.parent / folder / (native['identity'] + ext)
        other_owns = any(
            other != ref and (
                str(target) in (row.get('files') or {})
                or (row.get('kind') == kind and (row.get('native') or {}).get('identity') == native['identity'])
            )
            for other, row in resources.items()
        )
        if not other_owns:
            _check_path_absent(target, 'native_file_exists', f'原生 {kind} 文件仍存在于磁盘', residues)

    # Deduplicate residues by (code, path) and put high-signal config/native entries first
    priority = {
        'resource_selected_in_profile': 0,
        'binding_references_resource': 0,
        'native_plugin_installed': 1,
        'marketplace_manifest_exists': 2,
        'marketplace_manifest_entry_exists': 2,
        'native_marketplace_registered': 3,
        'native_registration_exists': 3,
        'instruction_block_exists': 3,
        'native_config_entry_exists': 4,
        'sibling_manifest_snapshot_mismatch': 4,
        'native_plugin_cache_exists': 5,
        'native_plugin_packages_exists': 6,
        'cache_directory_exists': 7,
        'native_root_exists': 7,
        'native_file_exists': 7,
        'recorded_file_exists': 8,
    }
    deduped = []
    seen_res = set()
    for item in sorted(residues, key=lambda r: (priority.get(r['code'], 5), r['code'], r['path'])):
        key = (item['code'], item['path'])
        if key not in seen_res:
            seen_res.add(key)
            deduped.append(item)

    # Compute exclusive baseline stats (read-only)
    my_shas = _record_baseline_shas(record)
    if all_baseline_shas is None:
        other_shas = set()
        for other_ref, other_row in resources.items():
            if other_ref != ref:
                other_shas.update(_record_baseline_shas(other_row))
    else:
        other_shas = set()
        for other_ref, shas in all_baseline_shas.items():
            if other_ref != ref:
                other_shas.update(shas)
    exclusive_shas = my_shas - other_shas
    baselines_dir = manager.state_root / 'resource-baselines'
    excl_count = 0
    excl_bytes = 0
    for sha in exclusive_shas:
        bp = baselines_dir / f'{sha}.bin'
        try:
            st = os.lstat(bp)
            excl_count += 1
            excl_bytes += st.st_size
        except OSError:
            pass

    record_bytes = len(json.dumps({ref: record}, ensure_ascii=False).encode('utf-8'))
    return {
        'ref': ref,
        'kind': kind,
        'group': record.get('group'),
        'catalog_commit': record.get('catalog_commit'),
        'active': False,
        'selected_in_profile': ref in selected,
        'record_bytes': record_bytes,
        'exclusive_baseline_count': excl_count,
        'exclusive_baseline_bytes': excl_bytes,
        'residues': deduped,
        'clean_to_forget': len(deduped) == 0,
        'recommended_action': _recommended_action(manager.agent, ref, record, deduped, selected),
    }


def list_residuals(manager):
    _, profile, _, _, name = manager._profile()
    state, _ = manager._state()
    resources = state.get('resources', {})
    all_shas = {r: _record_baseline_shas(row) for r, row in resources.items()}
    rows = []
    for ref in sorted(resources):
        if resources[ref].get('active') is False:
            rows.append(inspect_residual(manager, state, profile, ref, all_baseline_shas=all_shas))
    return {
        'operation': 'residuals-list',
        'agent_type': manager.agent,
        'profile': name,
        'ready': True,
        'checks': [],
        'decisions': [],
        'blockers': [],
        'residuals': rows,
        'residuals_summary': {
            'total': len(rows),
            'clean_to_forget': sum(1 for r in rows if r['clean_to_forget']),
            'blocked': sum(1 for r in rows if not r['clean_to_forget']),
            'total_record_bytes': sum(r['record_bytes'] for r in rows),
            'total_exclusive_baseline_count': sum(r['exclusive_baseline_count'] for r in rows),
            'total_exclusive_baseline_bytes': sum(r['exclusive_baseline_bytes'] for r in rows),
        },
    }


def forget_residual_plan(manager, ref):
    require(isinstance(ref, str) and REF.fullmatch(ref) is not None, 'Invalid resource reference: expected name@catalog')
    pending = unfinished(manager.state_root, [str(manager.native_path.resolve())])
    if pending:
        raise UnfinishedRun(pending)
    _, profile, _, _, name = manager._profile()
    state, state_expected = manager._state()
    require(not state or state.get('profile') == name, 'Complete the Profile switch before forgetting a residual record')
    resources = state.get('resources', {})
    require(ref in resources, 'Resource is not recorded in managed state: ' + ref)
    require(resources[ref].get('active') is False,
            'Only inactive (active=False) residual records can be forgotten; remove from Profile or uninstall first')

    info = inspect_residual(manager, state, profile, ref)
    if not info['clean_to_forget']:
        blockers = [
            {
                'code': item['code'],
                'path': ['residuals', ref, item['path']],
                'reason': item['reason'],
            }
            for item in info['residues']
        ]
        checks = [
            {
                'name': 'residual_disk_cleanliness',
                'status': 'blocked',
                'code': 'residual_native_artifacts_remain',
                'reason': f"检测到 {len(info['residues'])} 处原生文件或配置残留，禁止直接遗忘记录；建议：{info['recommended_action']}",
            },
        ]
        report = {
            'operation': 'residuals-forget',
            'agent_type': manager.agent,
            'ready': False,
            'checks': checks,
            'decisions': [],
            'blockers': blockers,
            'residual': info,
            'binding': {'profile': name},
            'plan_id': fingerprint({'operation': 'residuals-forget', 'agent': manager.agent, 'ref': ref, 'state': state_expected, 'blocked': blockers}),
        }
        return FilePlan([], sources=manager.sources, scopes=[str(manager.native_path.resolve())], report=report)

    new_state = deepcopy(state)
    del new_state['resources'][ref]
    state_change = FileChange(
        manager.state_path,
        (json.dumps(new_state, indent=2, ensure_ascii=False) + '\n').encode(),
        'managed-baseline',
        lambda raw: manager._validate_state(parse_json(raw)),
        state_expected,
    )

    def cleanliness_guard():
        _, cur_profile, _, _, _ = manager._profile()
        recheck = inspect_residual(manager, state, cur_profile, ref)
        if not recheck['clean_to_forget']:
            raise PlanStale('Native artifacts appeared before residual forget')

    decisions = [{
        'path': ['residuals', info['kind'] or 'resource', ref],
        'source': {'kind': 'residual-forget-intent'},
        'target': {'kind': 'managed-baseline', 'agent_type': manager.agent},
        'before_exists': True,
        'before': {'active': False, 'record_bytes': info['record_bytes']},
        'incoming_exists': False,
        'after_exists': False,
        'action': 'residual_forget',
        'category': 'policy_merge',
        'policy': 'explicit-residual-forget',
        'policy_origin': 'command',
        'reason': '磁盘文件、缓存与原生配置均已核验无残留，移除 managed/*.json 中的孤立历史记录',
        'check_status': 'passed',
    }]
    checks = [
        {'name': 'residual_disk_cleanliness', 'status': 'passed', 'reason': '已核验磁盘文件、缓存目录、插件登记与原生配置均无残留'},
        {'name': 'storage_reclamation_notice', 'status': 'passed', 'reason': STORAGE_RECLAMATION_NOTICE},
    ]
    report = {
        'operation': 'residuals-forget',
        'agent_type': manager.agent,
        'ready': True,
        'checks': checks,
        'decisions': decisions,
        'blockers': [],
        'residual': info,
        'binding': {'profile': name},
        'plan_id': fingerprint({'operation': 'residuals-forget', 'agent': manager.agent, 'ref': ref, 'state': state_expected}),
    }
    return FilePlan(
        [state_change],
        sources=manager.sources,
        scopes=[str(manager.native_path.resolve())],
        guards=[cleanliness_guard],
        report=report,
    )
