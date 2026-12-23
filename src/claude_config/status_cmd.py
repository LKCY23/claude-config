"""Read-only global status dashboard across machine bindings, baselines, agents, and apps."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import hashlib
from pathlib import Path
import sys

from .baseline_cmd import inspect_baselines
from .core.app_manager import AppProfileManager
from .core.data_repo import inspect_repo
from .core.diagnostics import STORAGE_NOTICE_THRESHOLD_BYTES, bounded_storage_probe, format_bytes
from .core.execution_context import progress
from .core.machine_profiles import MachineProfiles
from .core.manager import ProfileManager
from .core.report_viewer import terminal_color_enabled
from .core.reporting import _logical_changes, encode_json, is_difference, path_label, public_value, value_label
from .core.schema import SchemaError, state_directory
from .core.terminal_ui import badge, heading, meta_line, next_steps, pad_display, section, style, truncate_display
from .profile import ReportParser, UsageError, report_format

AGENT_ORDER = ('claude-code', 'codex', 'antigravity')
APP_ORDER = ('codex-app', 'claude-desktop')


def _short_id(value):
    return value[:12] if isinstance(value, str) and len(value) >= 12 else value


def _ordered_keys(mapping, preferred):
    seen = []
    for key in preferred:
        if key in mapping:
            seen.append(key)
    for key in mapping:
        if key not in seen:
            seen.append(key)
    return seen


def effective_file_writes(plan):
    """Count planned file or native-operation writes that actually mutate target state."""
    writes = len(getattr(plan, 'native_operations', ()))
    paths = getattr(plan, 'paths', {})
    digests = getattr(plan, '_content_digests', None)
    changes = getattr(plan, 'changes', ())
    for idx, change in enumerate(changes):
        entry = paths.get(Path(change.path).absolute(), {})
        expected = entry.get('file') if isinstance(entry, dict) else None
        if not isinstance(expected, dict):
            expected = change.expected if isinstance(change.expected, dict) else {}
        exists = bool(expected.get('exists', False))
        if change.delete:
            if exists:
                writes += 1
            continue
        if not exists:
            writes += 1
            continue
        digest = digests[idx] if digests is not None and idx < len(digests) else hashlib.sha256(change.content).hexdigest()
        if digest != expected.get('sha256'):
            writes += 1
            continue
        if change.mode is not None and (change.mode & 0o777) != expected.get('mode'):
            writes += 1
    return writes


def _summarize_decisions(decisions, *, limit=3):
    items = []
    seen = set()
    for raw_row in decisions:
        if not is_difference(raw_row):
            continue
        row = public_value(raw_row)
        path = row.get('path') or []
        if path[:1] == ['settings']:
            key = ('setting', tuple(path))
            if key in seen:
                continue
            seen.add(key)
            label = path_label(path[1:]) if len(path) > 1 else '设置'
            before = value_label(row, 'before', compact=True)
            after = value_label(row, 'after', compact=True)
            items.append(truncate_display(f'{label}: {before} → {after}', 72))
        elif path[:1] == ['resources'] and len(path) >= 3:
            ref = path[2]
            key = ('resource', ref)
            if key in seen:
                continue
            seen.add(key)
            action = {'add': '新增', 'set': '更新', 'remove': '移除', 'set_enabled': '切换启用'}.get(row.get('action'), row.get('action') or '更新')
            items.append(truncate_display(f'资源 {ref} ({action})', 72))
        else:
            key = ('other', tuple(path))
            if key in seen:
                continue
            seen.add(key)
            label = path_label(path) if path else (row.get('reason') or '配置更新')
            items.append(truncate_display(label, 72))
        if len(items) >= limit:
            break
    return items


def _classify_target_plan(kind, name, profile_name, plan, baselines):
    raw = plan.report
    decisions = list(raw.get('decisions', []))
    seen_paths = set()
    changed_rows = []
    for row in decisions:
        if is_difference(row):
            key = tuple(row.get('path', []))
            if key not in seen_paths:
                seen_paths.add(key)
                changed_rows.append({'path': list(key)})
    logical_raw = _logical_changes(changed_rows)
    logical = {
        'settings': logical_raw['settings'],
        'resources': logical_raw['packages'],
        'other': logical_raw['other'],
        'total': logical_raw['settings'] + logical_raw['packages'] + logical_raw['other'],
    }
    pending_writes = effective_file_writes(plan)
    blockers = list(raw.get('blockers', []))
    resource_conflicts = list(raw.get('resource_conflicts', []))

    has_conflict = bool(resource_conflicts) or any(d.get('action') == 'conflict' for d in decisions)
    conflict_count = len(resource_conflicts) + sum(
        1 for d in decisions if d.get('action') == 'conflict'
    )

    if has_conflict:
        state = 'conflict'
        hint = f'claude-config resolve --agent {name}' if kind == 'agent' else f'claude-config plan --app {name}'
    elif blockers:
        state = 'blocked'
        hint = f'claude-config plan --{"agent" if kind == "agent" else "app"} {name}'
    elif logical['total'] > 0 or pending_writes > 0:
        state = 'pending'
        hint = f'claude-config sync --{kind} {name}'
    else:
        state = 'synced'
        hint = None

    reason = blockers[0].get('reason') if blockers else None

    return {
        'kind': kind,
        'name': name,
        'profile': profile_name,
        'state': state,
        'plan_id': raw.get('plan_id'),
        'logical_changes': logical,
        'change_summaries': _summarize_decisions(decisions),
        'pending_file_writes': pending_writes,
        'conflicts_count': conflict_count,
        'blockers': [
            {k: b[k] for k in ('code', 'path', 'reason') if k in b}
            for b in blockers
        ],
        'reason': reason,
        'hint': hint,
    }


def inspect_status(machine_path, *, agent_filter=None, app_filter=None, fetch=False):
    """Collect a strictly read-only global overview of machine, baselines, and bound targets."""
    machine_file = Path(machine_path).expanduser().absolute()
    profiles = MachineProfiles(machine_file, strict=False)
    machine = profiles.effective
    state_root = state_directory(machine)
    data_repo = inspect_repo(Path(machine['config_dir']), fetch=fetch)

    try:
        baselines = inspect_baselines(machine_file)
    except (SchemaError, UsageError, OSError) as exc:
        baselines = {
            'aligned': False,
            'error': str(exc),
            'groups': [],
            'catalogs': [],
        }

    bound_agents = machine.get('agents', {})
    bound_apps = machine.get('apps', {})

    if agent_filter is not None:
        for agent in agent_filter:
            if agent not in bound_agents:
                raise UsageError(f'machine.yaml 中未绑定 agent: {agent}')
    if app_filter is not None:
        for app in app_filter:
            if app not in bound_apps:
                raise UsageError(f'machine.yaml 中未绑定 app: {app}')

    if agent_filter is None and app_filter is None:
        selected_agents = _ordered_keys(bound_agents, AGENT_ORDER)
        selected_apps = _ordered_keys(bound_apps, APP_ORDER)
    else:
        selected_agents = list(agent_filter or ()) if agent_filter else []
        selected_apps = list(app_filter or ()) if app_filter else []

    empty_logical = {'settings': 0, 'resources': 0, 'other': 0, 'total': 0}

    def _error_entry(kind, name, profile_name, reason, hint, *, sync_mode=None):
        entry = {
            'kind': kind,
            'name': name,
            'profile': profile_name,
            'state': 'error',
            'plan_id': None,
            'logical_changes': dict(empty_logical),
            'pending_file_writes': 0,
            'conflicts_count': 0,
            'blockers': [],
            'reason': reason,
            'hint': hint,
        }
        if sync_mode is not None:
            entry['sync_mode'] = sync_mode
        return entry

    def _inspect_one(spec):
        kind, name, profile_name, sync_mode = spec
        if not profile_name:
            return _error_entry(
                kind, name, None,
                f'{name} 仅存在于本机 machine.yaml，缺少 machines/<id>.yaml 中的 Profile 声明',
                'claude-config doctor',
                sync_mode=sync_mode,
            )
        progress(f'检查 {name} 状态')
        try:
            if kind == 'agent':
                mgr = ProfileManager(machine_file, name, machine_strict=False)
                plan = mgr.plan(prepare=False)
                return _classify_target_plan('agent', name, profile_name, plan, baselines)
            mgr = AppProfileManager(machine_file, name, machine_strict=False)
            plan = mgr.plan(prepare=False)
            item = _classify_target_plan('app', name, profile_name, plan, baselines)
            item['sync_mode'] = sync_mode
            return item
        except Exception as exc:
            reason = str(exc) if isinstance(exc, SchemaError) else f'{name} 状态检查失败'
            if kind == 'agent':
                hint = 'claude-config baseline sync --write' if not baselines.get('aligned', True) else f'claude-config plan --agent {name}'
            else:
                hint = f'claude-config plan --app {name}'
            return _error_entry(kind, name, profile_name, reason, hint, sync_mode=sync_mode)

    specs = [
        ('agent', agent, bound_agents[agent].get('profile'), None)
        for agent in selected_agents
    ] + [
        ('app', app, bound_apps[app].get('profile'), bound_apps[app].get('sync_mode', 'auto'))
        for app in selected_apps
    ]
    plannable = sum(1 for _, _, profile_name, _ in specs if profile_name)
    if plannable > 0:
        with ThreadPoolExecutor(max_workers=min(5, len(specs) + 1)) as pool:
            storage_future = pool.submit(bounded_storage_probe, state_root)
            futures = [pool.submit(copy_context().run, _inspect_one, spec) for spec in specs]
            targets = [future.result() for future in futures]
            storage_probe = storage_future.result()
    else:
        targets = [_inspect_one(spec) for spec in specs]
        storage_probe = bounded_storage_probe(state_root)

    counts = {'synced': 0, 'pending': 0, 'conflict': 0, 'blocked': 0, 'error': 0}
    for item in targets:
        counts[item['state']] = counts.get(item['state'], 0) + 1

    return {
        'schema_version': 1,
        'operation': 'status',
        'read_only': not fetch,
        'machine_id': machine['machine_id'],
        'machine_file': str(machine_file),
        'state_root': str(state_root),
        'storage': storage_probe,
        'mismatches': list(profiles.mismatches),
        'data_repo': data_repo,
        'baselines': {
            'aligned': baselines.get('aligned', True),
            'error': baselines.get('error'),
            'groups': [
                {
                    'primary': g['primary'],
                    'aliases': g['aliases'],
                    'repo': g['repo'],
                    'catalog_commit': g['catalog_commit'],
                    'cached_commit': g['cached_commit'],
                    'status': g['status'],
                    'needs_sync': g['needs_sync'],
                }
                for g in baselines.get('groups', [])
            ],
        },
        'targets': targets,
        'summary': counts,
    }


def _describe_target(item, *, color=False):
    state = item['state']
    logical = item['logical_changes']
    if state == 'synced':
        status_badge = badge('success', '已同步', color=color)
        detail = '无待应用变更'
    elif state == 'pending':
        status_badge = badge('pending', '待同步', color=color)
        parts = []
        if logical.get('settings'):
            parts.append(f"{logical['settings']} 项设置")
        if logical.get('resources'):
            parts.append(f"{logical['resources']} 项资源")
        if not parts:
            parts.append(f"{item['pending_file_writes']} 项状态更新")
        detail = '、'.join(parts)
        if item.get('plan_id'):
            detail += f" (plan {_short_id(item['plan_id'])})"
    elif state == 'conflict':
        status_badge = badge('warning', '有冲突', color=color)
        detail = f"{item['conflicts_count']} 处冲突待解决"
    elif state == 'blocked':
        status_badge = badge('error', '被阻塞', color=color)
        detail = item.get('reason') or '存在阻塞条件'
    else:
        status_badge = badge('error', '检查失败', color=color)
        detail = item.get('reason') or '检查失败'
    return status_badge, detail


def render_status(report, *, color=False):
    lines = [
        heading(f"全局配置状态 ({report['machine_id']})", color=color),
        meta_line('Machine', report['machine_file'], color=color),
    ]

    mismatches = report.get('mismatches', [])
    if mismatches:
        lines.append(style('  ⚠ machine.yaml 与 machines/<id>.yaml 存在声明差异（已降级只读展示）：', 'warning', color=color))
        for row in mismatches[:3]:
            msg = row['message'] if isinstance(row, dict) and 'message' in row else str(row)
            lines.append(f'    - {msg}')
        if len(mismatches) > 3:
            lines.append(f'    - 其余 {len(mismatches) - 3} 项请运行 claude-config doctor 查看')

    data_repo = report.get('data_repo') or {}
    if data_repo.get('is_git'):
        from .data_cmd import render_data_repo_lines
        lines.append('')
        lines.append(section('配置仓库状态：', color=color))
        lines.extend(render_data_repo_lines(data_repo, color=color))

    lines.append('')
    lines.append(section('基线缓存：', color=color))
    baselines = report['baselines']
    if baselines.get('error'):
        lines.append(f"  {badge('error', '读取失败', color=color)}  {baselines['error']}")
    elif not baselines.get('groups'):
        lines.append('  (未声明 catalog)')
    else:
        for g in baselines['groups']:
            aliases = ', '.join(g['aliases'])
            declared = (g['catalog_commit'] or '-')[:8]
            cached = (g['cached_commit'] or '-')[:8]
            if not g['needs_sync']:
                status_badge = badge('success', '已对齐', color=color)
                lines.append(f'  {status_badge}  {aliases} @ {declared}')
            elif g['status'] == 'dirty_cache':
                status_badge = badge('warning', '缓存异常', color=color)
                lines.append(f'  {status_badge}  {aliases}: 本地缓存存在未提交改动或来源不匹配 (@ {cached})')
            elif g['status'] == 'invalid_checkout':
                status_badge = badge('warning', '缓存无效', color=color)
                lines.append(f'  {status_badge}  {aliases}: 本地缓存不是有效 Git 仓库')
            else:
                status_badge = badge('warning', '需同步', color=color)
                lines.append(f'  {status_badge}  {aliases}: 本地 {cached} -> 声明 {declared}')

    lines.append('')
    lines.append(section('配置目标：', color=color))
    if not report['targets']:
        lines.append('  (未绑定 agent 或 app)')
    target_labels = []
    for item in report['targets']:
        profile_label = item.get('profile') or '-'
        if item.get('kind') == 'app' and item.get('sync_mode') == 'manual':
            profile_label = f'{profile_label} | manual'
        target_labels.append(f"{item['name']} [{profile_label}]")
    label_w = max((len(lbl) for lbl in target_labels), default=0)
    for item, target_label in zip(report['targets'], target_labels):
        status_badge, detail = _describe_target(item, color=color)
        lines.append(f"  {status_badge}  {pad_display(target_label, label_w)} — {detail}")

    storage = report.get('storage') or {}
    if storage.get('status') == 'checked' and storage.get('exceeds_threshold'):
        top = storage.get('top_categories') or []
        breakdown = ' / '.join(f"{row['category']} {format_bytes(row['logical_bytes'])}" for row in top)
        detail = f'（{breakdown}）' if breakdown else ''
        lines.append('')
        lines.append(
            style(
                f"⚠ 本机状态目录 .state 已占用 {format_bytes(storage['total_logical_bytes'])}{detail}，可运行 claude-config gc 预览清理",
                'warning',
                color=color,
            )
        )

    hints = []
    if data_repo.get('is_git') and (data_repo.get('dirty') or data_repo.get('ahead', 0) > 0):
        hints.append('claude-config data publish')
    if data_repo.get('is_git') and data_repo.get('behind', 0) > 0 and not data_repo.get('dirty') and data_repo.get('ahead', 0) == 0:
        hints.append('claude-config sync --pull')
    if mismatches:
        hints.append('claude-config init --sync-selection')
    if not baselines.get('aligned', True):
        hints.append('claude-config baseline sync --write')
    for item in report['targets']:
        if item['state'] == 'conflict' and item.get('hint'):
            hints.append(item['hint'])
    if any(item['state'] == 'pending' for item in report['targets']):
        hints.append('claude-config sync')
    if storage.get('status') == 'checked' and storage.get('exceeds_threshold'):
        hints.append('claude-config gc')
    lines.extend(next_steps(hints, color=color))
    return '\n'.join(lines)


def _build_parser():
    parser = ReportParser(
        prog='claude-config status',
        description='只读查看基线缓存及所有已绑定 Agent/App 的同步状态',
    )
    parser.add_argument('--machine', type=Path, default=Path.home() / '.claude-config-tool/machine.yaml')
    parser.add_argument('--agent', action='append', choices=AGENT_ORDER, help='只查看指定 Agent（可重复）')
    parser.add_argument('--app', action='append', choices=APP_ORDER, help='只查看指定 App（可重复）')
    parser.add_argument('--fetch', action='store_true', help='先对配置仓库执行 git fetch，刷新远端领先/落后计数')
    parser.add_argument('--format', choices=('auto', 'text', 'json'), default='auto')
    parser.add_argument('--verbose', action='store_true')
    return parser


def main(argv):
    parser = _build_parser()
    fmt = report_format(argv)
    try:
        args = parser.parse_args(argv)
        color = terminal_color_enabled('text' if fmt == 'json' else fmt)
        report = inspect_status(args.machine, agent_filter=args.agent, app_filter=args.app, fetch=args.fetch)
        progress(None)
        print(encode_json(public_value(report)) if fmt == 'json' else render_status(report, color=color))
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        progress(None)
        reason = str(exc) if isinstance(exc, (UsageError, SchemaError, ValueError)) else '状态检查失败；请检查 machine.yaml 与绑定路径。'
        code = 'interrupted' if isinstance(exc, KeyboardInterrupt) else 'invalid_arguments' if isinstance(exc, UsageError) else 'status_failed'
        exit_status = 130 if isinstance(exc, KeyboardInterrupt) else 2
        err_report = {
            'schema_version': 1,
            'operation': 'status',
            'ready': False,
            'error': {'code': code, 'reason': reason, 'exit_code': exit_status},
        }
        if fmt == 'json':
            print(encode_json(public_value(err_report)))
        else:
            print(f'错误：{reason}', file=sys.stderr)
        return exit_status
