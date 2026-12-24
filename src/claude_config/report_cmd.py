"""Read-only viewer for saved claude-config JSON reports."""
import gzip
from pathlib import Path
import re
import sys
import yaml

from .core.native import parse_json, parse_yaml, snapshot_read
from .core.report_viewer import show_report, terminal_color_enabled, terminal_interactive
from .core.reporting import (
    build_report,
    encode_json,
    exit_code,
    fallback_state_root,
    list_report_files,
    public_report_v1,
    read_report_bytes,
    render_text,
    report_id_from_path,
    save_report,
)
from .core.schema import SchemaError, require, state_directory, validate_machine
from .profile import ReportParser, UsageError, report_format, report_verbose


def _state_root_for_report(machine_path, state_dir=None):
    if state_dir is not None:
        return Path(state_dir).expanduser().absolute()
    machine_path = Path(machine_path).expanduser().absolute()
    if machine_path.is_file():
        raw, pin = snapshot_read(machine_path)
        if pin['exists']:
            machine = validate_machine(parse_yaml(raw))
            return state_directory(machine)
    return fallback_state_root()


def _resolve_report_file(target, state_root):
    reports_dir = state_root / 'reports'
    if target == 'last':
        require(reports_dir.is_dir(), '尚未找到已保存的报告目录；请先执行一次 plan、doctor 或其他命令。')
        candidates = list_report_files(reports_dir)
        require(bool(candidates), '报告目录中暂无已保存的报告。')
        return candidates[0]
    normalized = target.lower()
    if re.fullmatch(r'[0-9a-f]{8,32}', normalized):
        require(reports_dir.is_dir(), '尚未找到已保存的报告目录。')
        matches = [
            path for path in list_report_files(reports_dir)
            if (report_id_from_path(path) or '').startswith(normalized)
        ]
        require(len(matches) > 0, f'未找到匹配报告 ID 的记录：{normalized}')
        require(len(matches) == 1, f'报告 ID 前缀不唯一：{normalized}（匹配 {len(matches)} 条，请提供更长前缀）')
        return matches[0]
    if target.endswith('.json') or target.endswith('.json.gz'):
        candidate = Path(target).expanduser().absolute()
        require(candidate.is_file() and not candidate.is_symlink(), '找不到指定的报告 JSON 文件（或目标为符号链接）。')
        return candidate
    raise UsageError('报告目标应为 last、8-32 位十六进制报告 ID，或明确存在的 .json/.json.gz 文件路径。')


_REQUIRED_REPORT_KEYS = {
    'schema_version', 'operation', 'targets', 'summary', 'execution',
    'checks', 'decisions', 'changes', 'conflicts', 'blockers',
    'scope', 'artifacts', 'recovery', 'status',
}


_SUMMARY_COUNT_KEYS = (
    'changes', 'conflicts', 'unresolved_conflicts', 'resolved_conflicts', 'blockers',
)
_CHECK_COUNT_KEYS = (
    'passed', 'blocked', 'failed', 'warning', 'not_verified', 'skipped',
)


def _validate_loaded_report(report):
    require(isinstance(report, dict) and _REQUIRED_REPORT_KEYS <= set(report),
            '指定文件不是有效的 claude-config 报告格式。')
    require(isinstance(report.get('operation'), str) and isinstance(report.get('preview_only'), bool),
            '报告缺少有效的 operation/preview_only 字段。')
    require(isinstance(report['targets'], list) and len(report['targets']) > 0 and isinstance(report['targets'][0], dict),
            '报告缺少有效的 targets 字段。')
    summary = report['summary']
    require(isinstance(summary, dict)
            and all(type(summary.get(key)) is int for key in _SUMMARY_COUNT_KEYS),
            '报告缺少有效的 summary 计数字段。')
    checks = summary.get('checks')
    require(isinstance(checks, dict)
            and all(type(checks.get(key)) is int for key in _CHECK_COUNT_KEYS),
            '报告缺少有效的 summary.checks 字段。')
    execution = report['execution']
    require(isinstance(execution, dict) and isinstance(execution.get('started'), bool),
            '报告缺少有效的 execution 字段。')
    scope = report['scope']
    require(isinstance(scope, dict) and isinstance(scope.get('selected'), list) and isinstance(scope.get('note'), str),
            '报告缺少有效的 scope 字段。')
    artifacts = report['artifacts']
    require(isinstance(artifacts, dict) and isinstance(artifacts.get('saved'), bool)
            and isinstance(artifacts.get('review_directories'), list)
            and (not artifacts['saved'] or isinstance(artifacts.get('json_path'), str)),
            '报告缺少有效的 artifacts 字段。')
    require(all(isinstance(report[key], list) for key in ('checks', 'decisions', 'changes', 'conflicts', 'blockers'))
            and isinstance(report.get('errors', []), list),
            '报告列表字段格式无效。')
    require(isinstance(report['recovery'], dict), '报告缺少有效的 recovery 字段。')


def _emit_loaded_report(report, mode, *, verbose=False, loaded_path=None):
    public = public_report_v1(report, loaded_path=loaded_path)
    if mode == 'json':
        print(encode_json(public))
        return 0
    launch_tui = mode == 'tui' or (mode == 'auto' and terminal_interactive('tui'))
    viewed = False
    if launch_tui and terminal_interactive('tui'):
        viewed = show_report(public)
    color = (mode == 'auto' and not viewed and terminal_color_enabled('auto'))
    print(render_text(public, brief=viewed, verbose=verbose, color=color))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = report_format(argv)
    verbose = report_verbose(argv)
    parser = ReportParser(description=__doc__, prog='claude-config report')
    parser.add_argument('target', nargs='?', default='last', help='last（默认）、8-32 位 report ID 或 .json/.json.gz 文件路径')
    parser.add_argument('--machine', type=Path, default=Path.home() / '.claude-config-tool/machine.yaml')
    parser.add_argument('--state-dir', type=Path)
    parser.add_argument('--format', choices=('auto', 'tui', 'text', 'json'), default='auto')
    parser.add_argument('--verbose', action='store_true', help='显示完整保留决策与细粒度输出')
    try:
        args = parser.parse_args(argv)
        state_root = _state_root_for_report(args.machine, args.state_dir)
        path = _resolve_report_file(args.target, state_root)
        raw = read_report_bytes(path)
        report = parse_json(raw)
        _validate_loaded_report(report)
        return _emit_loaded_report(report, args.format, verbose=args.verbose, loaded_path=path)
    except (UsageError, SchemaError, ValueError, OSError, yaml.YAMLError, gzip.BadGzipFile) as exc:
        code = 'invalid_arguments' if isinstance(exc, UsageError) else 'report_load_failed'
        reason = (str(exc) if isinstance(exc, (UsageError, SchemaError))
                  else '无法读取或解析报告文件；请检查文件路径、权限及 JSON 格式。')
        error = {'code': code, 'phase': 'report', 'reason': reason, 'exit_code': 2}
        err_report = build_report({}, operation='report', error=error)
        save_report(err_report, fallback_state_root())
        if mode == 'json':
            print(encode_json(err_report))
        else:
            print(render_text(err_report, verbose=verbose, color=terminal_color_enabled(mode)))
        return exit_code(err_report)
