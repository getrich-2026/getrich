"""``gr-telemetry`` 命令行入口：外测观测报告与团队/测试账号隔离管理。

常用示例::

    uv run gr-telemetry report --days 30
    uv run gr-telemetry report --days 30 --include-guests
    uv run gr-telemetry report --start-date 2026-12-01 --end-date 2026-12-15 --cohort-by week
    uv run gr-telemetry report --days 30 --format json
    uv run gr-telemetry mark-internal --email qa@getrich.io
    uv run gr-telemetry mark-internal --email qa@getrich.io --unset
    uv run gr-telemetry list-internal

退出码：0 成功，1 参数非法或查询/写库失败。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from datetime import date, datetime, timedelta

import psycopg
from gr_api.errors import ApiError
from gr_api.services.telemetry import (
    SHANGHAI_TZ,
    CohortGranularity,
    InternalUserRecord,
    RetentionMetric,
    TelemetryReport,
    build_telemetry_report,
    list_internal_users,
    open_cli_connection,
    set_user_internal,
)
from gr_data.config import PostgresConfig, load_postgres
from gr_tools.config import LoggingConfig, load_environment, setup_logging


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid ISO date (expected YYYY-MM-DD): {raw}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gr-telemetry", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true", help="打印 DEBUG 日志")
    sub = parser.add_subparsers(dest="command", required=True)

    rep = sub.add_parser("report", help="输出注册漏斗、动作频次与 14/28 日留存队列报告")
    rep.add_argument(
        "--days",
        type=int,
        default=None,
        help="近 N 天窗口（默认 30，与 --start-date 互斥）",
    )
    rep.add_argument("--start-date", type=_parse_date, default=None, help="起始自然日 YYYY-MM-DD")
    rep.add_argument("--end-date", type=_parse_date, default=None, help="结束自然日 YYYY-MM-DD")
    rep.add_argument(
        "--as-of",
        type=_parse_date,
        default=None,
        help="观察截止自然日 YYYY-MM-DD（默认 Asia/Shanghai 昨日，即最新已完结自然日）",
    )
    rep.add_argument(
        "--cohort-by",
        choices=("day", "week"),
        default="day",
        help="队列分组粒度：day（按日）或 week（按周）",
    )
    rep.add_argument(
        "--include-internal",
        action="store_true",
        help="包含团队/开发/测试账号（默认排除 is_internal=TRUE）",
    )
    rep.add_argument(
        "--include-guests",
        action="store_true",
        help="包含游客账号（默认在内部账号过滤后排除 is_guest=TRUE）",
    )
    rep.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="输出格式：text（终端可读）或 json",
    )

    mark = sub.add_parser("mark-internal", help="设置或取消用户的团队/测试账号隔离标记")
    target = mark.add_mutually_exclusive_group(required=True)
    target.add_argument("--email", default=None, help="用户邮箱")
    target.add_argument("--user-id", default=None, help="用户 UUID")
    mark.add_argument("--unset", action="store_true", help="取消内部账号标记（置为 FALSE）")
    mark.add_argument("--format", choices=("text", "json"), default="text")

    ls_cmd = sub.add_parser("list-internal", help="列出当前全部被隔离的团队/测试账号")
    ls_cmd.add_argument("--format", choices=("text", "json"), default="text")

    return parser


def _fmt_pct(rate: float | None) -> str:
    return f"{rate * 100:.1f}%" if rate is not None else "N/A"


def _fmt_metric(metric: RetentionMetric) -> str:
    return (
        f"{metric.retained_users}/{metric.denominator} ({_fmt_pct(metric.rate)}) "
        f"[未满窗 {metric.immature_users}]"
    )


def format_report_text(report: TelemetryReport) -> str:
    """将 ``TelemetryReport`` 渲染为简洁易读的终端中文报表。"""
    scope_desc = (
        "含内部账号"
        if report.include_internal
        else f"已排除内部账号（当前库内标记 {report.excluded_internal_users} 个）"
    )
    guest_desc = (
        "含游客账号"
        if report.include_guests
        else f"已排除游客账号（按内部账号口径筛选后额外排除 {report.excluded_guest_users} 个）"
    )
    lines: list[str] = [
        f"=== GetRich 外测观测报告 ({report.start_date} ~ {report.end_date}) ===",
        f"观察截止日: {report.as_of_date} ({report.timezone}) | "
        f"队列粒度: {report.cohort_by} | 口径: {scope_desc}，{guest_desc}",
        "",
        "[1] 注册至首次诊断成功转化漏斗（独立统计）",
        f"  注册用户数:         {report.registration_funnel.registered_users}",
        f"  浏览录入页人数:     {report.registration_funnel.entry_viewed_users}",
        f"  开始录入人数:       {report.registration_funnel.input_started_users}",
        f"  首次诊断成功人数:   {report.registration_funnel.first_diagnosis_succeeded_users}"
        f"  (转化率 {_fmt_pct(report.registration_funnel.conversion_rate)})",
    ]

    if report.registration_funnel.snapshot_failed_reasons:
        lines.append("  漏斗同期提交失败原因分布（服务端）:")
        for item in report.registration_funnel.snapshot_failed_reasons:
            lines.append(f"    - {item.reason}: {item.event_count} 次 / {item.user_count} 人")
    else:
        lines.append("  漏斗同期提交失败原因分布（服务端）: 无")

    if report.registration_funnel.submit_abandoned_reasons:
        lines.append("  漏斗同期提交前放弃原因分布（前端上报）:")
        for item in report.registration_funnel.submit_abandoned_reasons:
            step_tag = f" [step={item.step}]" if item.step else ""
            lines.append(
                f"    - {item.reason}{step_tag}: {item.event_count} 次 / {item.user_count} 人"
            )
    else:
        lines.append("  漏斗同期提交前放弃原因分布（前端上报）: 无")

    lines.extend(["", "[2] 核心动作频次"])
    for act in report.action_counts:
        user_part = (
            "（匿名访问，不归因用户）"
            if act.event_name == "diagnosis.share_viewed"
            else f"/ {act.user_count} 人"
        )
        lines.append(f"  - {act.event_name:<30} {act.event_count:>6} 次 {user_part}")

    overall = report.retention_overall
    lines.extend(
        [
            "",
            "[3] 14 / 28 日累计窗口留存队列（D0 = 首次成功诊断日，仅满窗用户计入分母）",
            f"  总体入组人数: {overall.cohort_users}",
            "  14 日窗口:",
            f"    广义复访率: {_fmt_metric(overall.d14.broad_revisit)}",
            f"    深度复用率: {_fmt_metric(overall.d14.deep_reuse)}",
            f"    再次提交率: {_fmt_metric(overall.d14.resubmit)}",
            "  28 日窗口:",
            f"    广义复访率: {_fmt_metric(overall.d28.broad_revisit)}",
            f"    深度复用率: {_fmt_metric(overall.d28.deep_reuse)}",
            f"    再次提交率: {_fmt_metric(overall.d28.resubmit)}",
        ]
    )

    if report.retention_cohorts:
        lines.append("")
        lines.append(f"  按 {report.cohort_by} 分组明细:")
        for row in report.retention_cohorts:
            lines.append(
                f"    {row.cohort_label} (入组 {row.cohort_users}) | "
                f"D14 广义={_fmt_metric(row.d14.broad_revisit)} "
                f"深度={_fmt_metric(row.d14.deep_reuse)} "
                f"再提={_fmt_metric(row.d14.resubmit)}"
            )
            lines.append(
                f"    {' ' * len(row.cohort_label)}            | "
                f"D28 广义={_fmt_metric(row.d28.broad_revisit)} "
                f"深度={_fmt_metric(row.d28.deep_reuse)} "
                f"再提={_fmt_metric(row.d28.resubmit)}"
            )

    return "\n".join(lines)


def _format_internal_users_text(users: list[InternalUserRecord]) -> str:
    if not users:
        return "当前无已标记的内部/测试账号。"
    lines = [f"已标记的内部/测试账号（共 {len(users)} 个）："]
    for u in users:
        active_flag = "active" if u.is_active else "inactive"
        lines.append(f"  - {u.email} ({u.id}) name={u.name!r} [{active_flag}]")
    return "\n".join(lines)


async def _run_report(
    postgres: PostgresConfig,
    *,
    start_date: date,
    end_date: date,
    as_of_date: date,
    cohort_by: CohortGranularity,
    include_internal: bool,
    include_guests: bool,
) -> TelemetryReport:
    conn = await open_cli_connection(postgres)
    try:
        return await build_telemetry_report(
            conn,
            start_date=start_date,
            end_date=end_date,
            as_of_date=as_of_date,
            cohort_by=cohort_by,
            include_internal=include_internal,
            include_guests=include_guests,
        )
    finally:
        await conn.close()


async def _run_mark_internal(
    postgres: PostgresConfig,
    *,
    email: str | None,
    user_id: str | None,
    is_internal: bool,
) -> InternalUserRecord:
    conn = await open_cli_connection(postgres)
    try:
        return await set_user_internal(conn, email=email, user_id=user_id, is_internal=is_internal)
    finally:
        await conn.close()


async def _run_list_internal(postgres: PostgresConfig) -> list[InternalUserRecord]:
    conn = await open_cli_connection(postgres)
    try:
        return await list_internal_users(conn)
    finally:
        await conn.close()


def _resolve_date_window(args: argparse.Namespace) -> tuple[date, date, date]:
    # 默认截止昨日（最新已完结自然日），避免盘中未完结自然日被判满窗导致留存偏低。
    as_of: date = args.as_of or (datetime.now(SHANGHAI_TZ).date() - timedelta(days=1))
    end_date: date = args.end_date or as_of
    if args.start_date is not None and args.days is not None:
        raise ValueError("cannot specify both --start-date and --days")
    if args.start_date is not None:
        start_date: date = args.start_date
    else:
        days = 30 if args.days is None else args.days
        if days < 1:
            raise ValueError("--days must be >= 1")
        start_date = end_date - timedelta(days=days - 1)
    return start_date, end_date, as_of


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    environment = load_environment(install=True)
    setup_logging(
        LoggingConfig.from_env(environment.root, environment.values),
        level="DEBUG" if args.verbose else None,
    )
    postgres = load_postgres(environment)

    try:
        if args.command == "report":
            start_date, end_date, as_of = _resolve_date_window(args)
            report = asyncio.run(
                _run_report(
                    postgres,
                    start_date=start_date,
                    end_date=end_date,
                    as_of_date=as_of,
                    cohort_by=args.cohort_by,
                    include_internal=args.include_internal,
                    include_guests=args.include_guests,
                )
            )
            if args.format == "json":
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_report_text(report))
            return 0

        if args.command == "mark-internal":
            record = asyncio.run(
                _run_mark_internal(
                    postgres,
                    email=args.email,
                    user_id=args.user_id,
                    is_internal=not args.unset,
                )
            )
            if args.format == "json":
                print(json.dumps(asdict(record), ensure_ascii=False, indent=2))
            else:
                state = (
                    "内部/测试账号 (is_internal=TRUE)"
                    if record.is_internal
                    else "外部账号 (is_internal=FALSE)"
                )
                print(f"[ok] {record.email} ({record.id}) -> {state}")
            return 0

        if args.command == "list-internal":
            users = asyncio.run(_run_list_internal(postgres))
            if args.format == "json":
                print(json.dumps([asdict(u) for u in users], ensure_ascii=False, indent=2))
            else:
                print(_format_internal_users_text(users))
            return 0
    except ApiError as exc:
        print(f"[failed] {exc.message}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"[failed] database error ({type(exc).__name__})", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[failed] {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
