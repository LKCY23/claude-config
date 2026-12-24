"""CLI for inspecting and forgetting verified orphaned active=False managed records."""
from pathlib import Path
import sys

from .core.diagnostics import format_bytes
from .core.execution_context import prompt_input
from .core.manager import ProfileManager
from .core.report_viewer import show_report, terminal_color_enabled, terminal_interactive
from .core.reporting import build_report, encode_json, exit_code, render_text, save_report
from .core.residuals import STORAGE_RECLAMATION_NOTICE, forget_residual_plan, list_residuals
from .core.schema import SchemaError
from .core.terminal_ui import badge, heading, meta_line, pad_display, style
from .core.transaction import PlanStale, UnfinishedRun, plan_id_matches
from .profile import ReportParser, UsageError, report_format, report_verbose


def _render_list(report, *, color=False):
    rows = report.get('residuals', [])
    summary = report.get('residuals_summary') or {}
    if not rows:
        return style(f"当前 Agent（{report.get('agent_type')}）没有 active=False 的滞留历史记录。", 'muted', color=color)
    lines = [
        heading(f"滞留历史记录（{report.get('agent_type')}，共 {len(rows)} 项）", color=color),
        meta_line('Profile', report.get('profile') or '-', color=color),
        meta_line('汇总', (
            f"可遗忘 {summary.get('clean_to_forget', 0)} 项 · 仍有残留 {summary.get('blocked', 0)} 项 · "
            f"记录约 {format_bytes(summary.get('total_record_bytes', 0))} · "
            f"独占基线 {summary.get('total_exclusive_baseline_count', 0)} 份（{format_bytes(summary.get('total_exclusive_baseline_bytes', 0))}）"
        ), color=color),
        '',
    ]
    ref_w = max((len(str(r['ref'])) for r in rows), default=16)
    for row in rows:
        tag = badge('success', '可遗忘', color=color) if row['clean_to_forget'] else badge('warning', f"残留 {len(row['residues'])} 处", color=color)
        lines.append(
            f"  {tag}  {pad_display(row['ref'], ref_w)}  "
            f"类型={row.get('kind') or '-'}  "
            f"记录={format_bytes(row.get('record_bytes', 0))}  "
            f"独占基线={row.get('exclusive_baseline_count', 0)} 份（{format_bytes(row.get('exclusive_baseline_bytes', 0))}）"
        )
        for res in row.get('residues', [])[:3]:
            lines.append(style(f"      · [{res['code']}] {res['reason']}", 'muted', color=color))
        if len(row.get('residues', [])) > 3:
            lines.append(style(f"      · 其余 {len(row['residues']) - 3} 处残留省略（使用 --format json 查看完整明细）", 'muted', color=color))
        lines.append(style(f"      建议：{row['recommended_action']}", 'hint', color=color))
    return '\n'.join(lines)


def _render_forget_header(report, *, color=False):
    info = report.get('residual') or {}
    if not info:
        return badge('error', '孤立记录清理未完成。', color=color)
    lines = [
        heading(f"孤立记录清理：{info['ref']}", color=color),
        meta_line('类型', str(info.get('kind') or '-'), color=color),
        meta_line('记录大小', format_bytes(info.get('record_bytes', 0)), color=color),
        meta_line('独占基线', f"{info.get('exclusive_baseline_count', 0)} 份（{format_bytes(info.get('exclusive_baseline_bytes', 0))}）", color=color),
    ]
    if report.get('plan_id'):
        lines.append(f"  {style('计划 ID：', 'muted', color=color)}{style(report['plan_id'], 'cmd', color=color)}")
    if not info.get('clean_to_forget', True):
        lines.append(style(f"  ! 建议：{info.get('recommended_action')}", 'warning', color=color))
    elif not report.get('preview_only', True):
        lines.append(style('  · 延迟回收说明：' + STORAGE_RECLAMATION_NOTICE, 'muted', color=color))
    return '\n'.join(lines)


def _emit(report, mode, *, is_list=False, verbose=False):
    if mode == 'json':
        print(encode_json(report))
        return exit_code(report)
    if is_list:
        color = terminal_color_enabled(mode) if mode == 'auto' else False
        print(_render_list(report, color=color))
        return exit_code(report)
    viewed = False
    if mode == 'tui' and report['artifacts']['saved'] and terminal_interactive(mode):
        viewed = show_report(report)
    color = False if (mode != 'auto' or viewed) else terminal_color_enabled(mode)
    print(_render_forget_header(report, color=color) + '\n\n' + render_text(report, brief=viewed, verbose=verbose, color=color))
    return exit_code(report)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = report_format(argv)
    verbose = report_verbose(argv)
    manager = plan = None
    report, error = {}, None
    started = False
    preview = True
    operation = 'residuals'
    is_list = False
    context = {}
    try:
        parser = ReportParser(
            prog='claude-config residuals',
            description='Inspect active=False managed records and safely forget verified disk-clean orphans.',
            allow_abbrev=False,
        )
        parser.add_argument('action', choices=('list', 'forget'))
        parser.add_argument('ref', nargs='?', help='Resource reference (name@catalog), required for forget')
        parser.add_argument('--agent', required=True, choices=('claude-code', 'codex', 'antigravity'))
        parser.add_argument('--machine', type=Path, default=Path.home() / '.claude-config-tool/machine.yaml')
        execution = parser.add_mutually_exclusive_group()
        execution.add_argument('--dry-run', action='store_true')
        execution.add_argument('--write', action='store_true', help='Execute a reviewed forget plan (requires --expect-plan-id)')
        parser.add_argument('--expect-plan-id', '--plan-id', dest='expect_plan_id',
                            help='Require a reviewed plan ID (full or 8+ char prefix)')
        parser.add_argument('--format', choices=('auto', 'text', 'tui', 'json'), default='auto')
        parser.add_argument('--verbose', action='store_true')
        args = parser.parse_args(argv)
        mode = args.format
        context = {'agent_type': args.agent}
        operation = 'residuals-' + args.action
        is_list = args.action == 'list'
        if is_list and (args.ref is not None or args.write or args.dry_run or args.expect_plan_id):
            raise UsageError('residuals list takes no resource reference and is strictly read-only')
        if not is_list and not args.ref:
            raise UsageError('residuals forget requires a resource reference (name@catalog)')
        if not is_list and args.write and not args.expect_plan_id:
            raise UsageError('residuals forget --write requires --expect-plan-id <plan_id> from a preview run')
        manager = ProfileManager(args.machine, args.agent)
        if is_list:
            report = list_residuals(manager)
        else:
            plan = forget_residual_plan(manager, args.ref)
            report = plan.report
            if args.expect_plan_id and not plan_id_matches(report['plan_id'], args.expect_plan_id, strict_format=False):
                raise PlanStale('Residual forget plan changed; preview again')
            interactive = sys.stdin.isatty() and sys.stdout.isatty() and args.format != 'json'
            execute = args.write
            if not args.write and not args.dry_run and interactive and report['ready']:
                confirm_color = terminal_color_enabled(args.format)
                shown = build_report(report, operation=operation, preview_only=True, manager=manager, context=context)
                print(_render_forget_header(shown, color=confirm_color) + '\n\n' + render_text(shown, color=confirm_color))
                execute = prompt_input('确认从 managed 记录中遗忘这条已核验无残留的历史条目？[y/N] ').strip().lower() in ('y', 'yes')
            if execute and report['ready']:
                preview = False
                started = True
                report = plan.apply(manager.state_root)
        report = build_report(report, operation=operation, preview_only=preview, manager=manager, context=context, execution_started=started)
    except (Exception, KeyboardInterrupt) as exc:
        report = plan.report if plan else report
        code = (
            'invalid_arguments' if isinstance(exc, UsageError)
            else 'plan_stale' if isinstance(exc, PlanStale)
            else 'unfinished_run' if isinstance(exc, UnfinishedRun)
            else 'interrupted' if isinstance(exc, KeyboardInterrupt)
            else 'invalid_configuration' if isinstance(exc, SchemaError)
            else 'operation_failed'
        )
        message = str(exc) if isinstance(exc, (UsageError, SchemaError)) else {
            'plan_stale': '预览后受管记录或磁盘残留状态已变化；请重新预览后再执行。',
            'unfinished_run': '存在未完成执行；先用 runs 检查，再 rollback 或 reconcile-run。',
            'interrupted': '操作中断；请检查报告中的恢复状态。',
        }.get(code, '孤立记录清理失败；请检查执行与恢复记录。')
        error = {
            'code': code,
            'phase': 'execution' if started else 'planning',
            'error_type': type(exc).__name__,
            'reason': message,
            'exit_code': 130 if isinstance(exc, KeyboardInterrupt) else 2 if started else 1,
        }
        if isinstance(exc, UnfinishedRun):
            error['runs'] = exc.runs
        report.setdefault('blockers', []).append({'code': code, 'reason': message})
        report = build_report(report, operation=operation, preview_only=preview, manager=manager, context=context, error=error, execution_started=started)
    if not is_list and manager is not None:
        save_report(report, manager.state_root)
    return _emit(report, mode, is_list=is_list, verbose=verbose)
