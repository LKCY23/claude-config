"""Controlled garbage collection for private claude-config .state storage."""
from pathlib import Path
import sys
import yaml

from .core.gc_plan import (
    DEFAULT_KEEP_RELEASES,
    DEFAULT_KEEP_REPORTS,
    DEFAULT_KEEP_RUNS,
    DEFAULT_MAX_REPORT_AGE_DAYS,
    VALID_ONLY_CATEGORIES,
    build_gc_plan,
    execute_gc_plan,
)
from .core.native import parse_yaml, snapshot_read
from .core.reporting import (
    build_report,
    encode_json,
    exit_code,
    fallback_state_root,
    public_report_v1,
    save_report,
)
from .core.schema import SchemaError, state_directory, validate_machine
from .core.transaction import PlanStale
from .profile import ReportParser, UsageError, output_report, report_format, report_verbose


def _resolve_state_and_machine(machine_path, state_dir=None):
    if state_dir is not None:
        return Path(state_dir).expanduser().absolute(), None
    machine_path = Path(machine_path).expanduser().absolute()
    if machine_path.is_file():
        raw, pin = snapshot_read(machine_path)
        if pin['exists']:
            machine = validate_machine(parse_yaml(raw))
            return state_directory(machine), machine
    return fallback_state_root(), None


def _build_parser():
    parser = ReportParser(
        prog='claude-config gc',
        description='受控清理本机私有状态目录 .state（默认只读预览，不自动删除）',
        allow_abbrev=False,
    )
    parser.add_argument('--machine', type=Path, default=Path.home() / '.claude-config-tool/machine.yaml')
    parser.add_argument('--state-dir', type=Path, help='显式指定状态目录（优先于 machine.yaml）')
    parser.add_argument('--config-dir', type=Path, help='显式指定配置仓库目录（配合 --state-dir 用于 sources 可达性检查）')
    parser.add_argument('--keep-reports', type=int, default=DEFAULT_KEEP_REPORTS,
                        help=f'保留窗口：至少保留最近 N 份报告（默认 {DEFAULT_KEEP_REPORTS}）')
    parser.add_argument('--max-report-age-days', type=int, default=DEFAULT_MAX_REPORT_AGE_DAYS,
                        help=f'保留窗口：至少保留最近 D 天内的报告（默认 {DEFAULT_MAX_REPORT_AGE_DAYS}）')
    parser.add_argument('--compress-reports', action='store_true',
                        help='将保留窗口内第 6 份之后的未压缩报告无损转为 .json.gz（保留原修改时间）')
    parser.add_argument('--keep-runs', type=int, default=DEFAULT_KEEP_RUNS,
                        help=f'每个 (target, scope) 保留最近 K 次终态 run（默认 {DEFAULT_KEEP_RUNS}）')
    parser.add_argument('--only', action='append', choices=VALID_ONLY_CATEGORIES,
                        help='仅预览/清理指定类别（可重复：reports、runs、sources、baselines、trash）')
    parser.add_argument('--include-unreferenced-sources', action='store_true',
                        help='启用完整可达性图分析，纳入不可达的 sources 与超窗 releases')
    parser.add_argument('--keep-releases', type=int, default=DEFAULT_KEEP_RELEASES,
                        help=f'清理 sources 时每个 repo 额外保留最近 R 个发布记录（默认 {DEFAULT_KEEP_RELEASES}）')
    parser.add_argument('--write', action='store_true',
                        help='执行清理/压缩（必须同时提供 --expect-plan-id）')
    parser.add_argument('--expect-plan-id', '--plan-id', dest='expect_plan_id',
                        help='预览阶段生成的精确 plan_id')
    parser.add_argument('--format', choices=('auto', 'text', 'tui', 'json'), default='auto')
    parser.add_argument('--verbose', action='store_true', help='显示完整候选明细与诊断信息')
    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = report_format(argv)
    verbose = report_verbose(argv)
    parser = _build_parser()
    requested_write = False
    raw, error, started = {}, None, False
    state_root = fallback_state_root()
    machine = None
    machine_file = None
    cli_target = {}

    try:
        args = parser.parse_args(argv)
        requested_write = bool(args.write)
        if args.keep_reports < 0 or args.max_report_age_days < 0 or args.keep_runs < 0 or args.keep_releases < 0:
            raise UsageError('保留数量和天数参数不能为负数。')
        if args.write and not args.expect_plan_id:
            raise UsageError('执行 --write 必须同时提供预览生成的 --expect-plan-id。')
        if args.expect_plan_id and not args.write:
            raise UsageError('--expect-plan-id 需与 --write 一起使用。')

        default_machine = Path.home() / '.claude-config-tool/machine.yaml'
        explicit_machine = args.machine.expanduser().absolute() != default_machine.expanduser().absolute()
        if args.state_dir is not None:
            cli_target = {'state_dir': str(args.state_dir.expanduser().absolute())}
            if explicit_machine:
                cli_target['machine'] = str(args.machine.expanduser().absolute())
        elif explicit_machine:
            cli_target = {'machine': str(args.machine.expanduser().absolute())}
        if args.config_dir is not None:
            cli_target['config_dir'] = str(args.config_dir.expanduser().absolute())

        machine_file = str(args.machine.expanduser().absolute()) if (args.state_dir is None or explicit_machine) else None
        state_root, machine = _resolve_state_and_machine(args.machine, args.state_dir)
        config_dir = (
            args.config_dir.expanduser().absolute()
            if args.config_dir is not None
            else (Path(machine['config_dir']).expanduser().absolute() if machine and machine.get('config_dir') else None)
        )

        if args.write:
            raw = execute_gc_plan(
                state_root,
                expect_plan_id=args.expect_plan_id,
                keep_reports=args.keep_reports,
                max_report_age_days=args.max_report_age_days,
                compress_reports=args.compress_reports,
                keep_runs=args.keep_runs,
                include_unreferenced_sources=args.include_unreferenced_sources,
                keep_releases=args.keep_releases,
                only=args.only,
                out=raw,
                config_dir=config_dir,
                machine_path=machine_file,
            )
            started = True
        else:
            raw = build_gc_plan(
                state_root,
                keep_reports=args.keep_reports,
                max_report_age_days=args.max_report_age_days,
                compress_reports=args.compress_reports,
                keep_runs=args.keep_runs,
                include_unreferenced_sources=args.include_unreferenced_sources,
                keep_releases=args.keep_releases,
                only=args.only,
                config_dir=config_dir,
                machine_path=machine_file,
            )
    except PlanStale as exc:
        mutated = any(row.get('status') in ('applied', 'started') for row in raw.get('results', []))
        phase = exc.detail.get('phase', 'expect_plan_id')
        detail = dict(exc.detail)
        pending_manifests = [
            tx['manifest_path']
            for tx in (raw.get('gc') or {}).get('trash_transactions', [])
            if tx.get('status') != 'completed' and tx.get('manifest_path')
        ]
        if pending_manifests:
            detail['trash_manifests'] = pending_manifests
        if mutated or phase == 'execution':
            started = True
            error = {
                'code': 'plan_stale',
                'phase': 'execution',
                'reason': 'GC 执行中途检测到候选文件已变化；已停止后续操作并保留已完成记录。',
                'detail': detail,
                'exit_code': 2,
            }
        else:
            started = False
            error = {
                'code': 'plan_stale',
                'phase': phase,
                'reason': str(exc),
                'detail': detail,
                'exit_code': 1,
            }
    except (UsageError, SchemaError, ValueError, OSError, yaml.YAMLError, KeyboardInterrupt) as exc:
        mutated = any(row.get('status') in ('applied', 'started') for row in raw.get('results', []))
        pending_manifests = [
            tx['manifest_path']
            for tx in (raw.get('gc') or {}).get('trash_transactions', [])
            if tx.get('status') != 'completed' and tx.get('manifest_path')
        ]
        execution_entered = bool(mutated or pending_manifests or (raw.get('gc') or {}).get('executed'))
        started = execution_entered
        blocked_preflight = (
            isinstance(exc, ValueError)
            and not execution_entered
            and bool(raw.get('blockers'))
        )
        if blocked_preflight:
            started = False
            error = None
        else:
            code = (
                'interrupted' if isinstance(exc, KeyboardInterrupt)
                else 'invalid_arguments' if isinstance(exc, UsageError)
                else 'gc_failed'
            )
            reason = (
                str(exc) if isinstance(exc, (UsageError, SchemaError, ValueError))
                else 'GC 执行被中断；已停止后续操作并保留已完成记录。' if isinstance(exc, KeyboardInterrupt)
                else 'GC 操作失败；请检查状态目录权限、锁或磁盘空间。'
            )
            error = {
                'code': code,
                'phase': 'execution' if execution_entered else 'gc',
                'reason': reason,
                'exit_code': 130 if isinstance(exc, KeyboardInterrupt) else 2,
            }
            if pending_manifests:
                error['detail'] = {'trash_manifests': pending_manifests}
            if any(row.get('durability') in ('unconfirmed', 'sync_failed') for row in raw.get('results', [])):
                error.setdefault('detail', {})['durability'] = 'unconfirmed'
                if error['code'] == 'gc_failed':
                    error['reason'] = '部分文件已修改，但目录持久化同步（fsync）失败；请核对实际目录状态。'

    if isinstance(raw.get('gc'), dict) and cli_target:
        raw['gc']['cli_target'] = cli_target

    context = {
        'target_label': '本机状态存储清理',
        'machine_id': machine['machine_id'] if machine else None,
        'machine_file': machine_file,
    }
    report = build_report(
        raw,
        operation='gc',
        preview_only=not requested_write,
        context=context,
        error=error,
        execution_started=started,
    )
    # Preview never writes a report into .state/reports/ so it cannot invalidate its own plan_id.
    if requested_write and started:
        save_report(report, state_root)

    if mode == 'json':
        print(encode_json(public_report_v1(report)))
        return exit_code(report)
    return output_report(report, mode, verbose=verbose)
