"""gr-data 统一命令行入口。

用法::

    gr-data raw <provider> [--mode init|update] [--only a,b]
    gr-data ingest <provider> [--only a,b] [--force-ownership] [--months 2021-11..2026-08]
    gr-data stream <provider> [--symbols ...]          # 长驻，需真实 SDK
    gr-data own list | set <target> <provider> <channel> | release <target>

provider ∈ {yinhe, ricequant, insight, tushare}（stream 仅 yinhe/insight）。
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from gr_tools.config import LoggingConfig, load_environment, setup_logging

from gr_data.config import load_postgres
from gr_data.config.pipeline import Config, load_config
from gr_data.db.postgres.sync import PgConfig, connect


log = logging.getLogger(__name__)


def _configure_logging_from(cfg: Config) -> None:
    """日志选项来自入口的环境快照，不从 config.yaml 读。"""
    env = cfg.environment if cfg.environment is not None else load_environment()
    setup_logging(LoggingConfig.from_env(env.root, env.values))


#: 批量入库的 statement_timeout（毫秒）。``PgConfig`` 的默认值 60s 是给交互式短
#: 查询的，而一次 ingest 是「一个事务里 COPY 上百万行再 UPSERT」——实测
#: daily_basic 单次 143 万行就会在 60s 处被 ``QueryCanceled`` 打断，且已写入的
#: 部分整批回滚，重跑还是同样的结果。这里放宽到 30 分钟，只影响 gr-data CLI 这
#: 条批处理通路，服务侧的连接池不受影响。可用 ``GR_DATA_STATEMENT_TIMEOUT_MS``
#: 覆盖（跑全量历史回补时可能还要更大）。
_INGEST_STATEMENT_TIMEOUT_MS = 1800000


def _pg(cfg: Config) -> PgConfig:
    """PostgreSQL 连接来自入口快照中的 PG_*。

    以前这里读 config.yaml 的 postgres 段，而那份配置用的是 PGHOST/PGPASSWORD，
    与应用侧的 PG_HOST/PG_PASSWORD 是两套变量名 —— 同一个仓库里 CLI 和服务
    可能连到不同的库上。现在共用环境快照，config.yaml 只管采集参数。
    """
    env = cfg.environment if cfg.environment is not None else load_environment()
    pg = load_postgres(env)
    return PgConfig(
        host=pg.host,
        port=pg.port,
        dbname=pg.database,
        user=pg.user,
        password=pg.password,
        statement_timeout_ms=int(
            env.values.get("GR_DATA_STATEMENT_TIMEOUT_MS", str(_INGEST_STATEMENT_TIMEOUT_MS))
        ),
    )


def _split(val: str | None) -> list[str] | None:
    return [x.strip() for x in val.split(",") if x.strip()] if val is not None else None


def _parse_months(val: str | None) -> tuple[str, ...] | None:
    """``2021-11,2022-01..2022-03`` → ``("2021-11", "2022-01", "2022-02", "2022-03")``。

    支持 ``A..B`` 闭区间，因为按月分批入库时一次要写几十个月，逐个列出来
    既啰嗦又容易漏。
    """
    if not val:
        return None
    out: list[str] = []
    for item in (x.strip() for x in val.split(",")):
        if not item:
            continue
        if ".." not in item:
            out.append(item)
            continue
        lo, _, hi = item.partition("..")
        y, m = (int(x) for x in lo.split("-"))
        y2, m2 = (int(x) for x in hi.split("-"))
        while (y, m) <= (y2, m2):
            out.append(f"{y:04d}-{m:02d}")
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    # 保序去重
    seen: set[str] = set()
    return tuple(x for x in out if not (x in seen or seen.add(x)))


def cmd_raw(args: argparse.Namespace, cfg: Config) -> int:
    from gr_data.raw import run_provider

    results = run_provider(args.provider, cfg, mode=args.mode, only=_split(args.only))
    for ds, n in results.items():
        log.info("raw %s/%s -> %d", args.provider, ds, n)
    print(f"raw {args.provider} 完成: {results}")
    return 0


#: ingest 退出码：0 全部成功；1 有 importer 硬失败；2 配置问题（见 main）；
#: 3 完成但有软告警；4 已提交但发布资格不满足；5 提交响应异常，需核对收据。
EXIT_INGEST_FAILED = 1
EXIT_INGEST_WARNINGS = 3
EXIT_INGEST_PUBLICATION_STOPPED = 4
EXIT_INGEST_TRANSACTION_STOPPED = 5


def cmd_ingest(args: argparse.Namespace, cfg: Config) -> int:
    from gr_data import ingest

    observation_id = getattr(args, "observation_id", None)
    ingest.validate_observation_selection(args.provider, _split(args.only), observation_id)
    # 先解析 importer 名单：配置写错在连库之前就报错。
    if not ingest.plan_importers(args.provider, cfg, only=_split(args.only)):
        print(f"ingest {args.provider} 完成: 未选择任务")
        return 0
    try:
        with connect(_pg(cfg)) as conn:
            results = ingest.run_provider(
                args.provider,
                conn,
                cfg,
                only=_split(args.only),
                force_ownership=args.force_ownership,
                months=_parse_months(args.months),
                observation_id=observation_id,
            )
    except ingest.IngestRunStoppedError as exc:
        done = ", ".join(f"{r.target}={r.rows_written}" for r in exc.completed)
        stop = exc.stop
        labels = {
            "publication_ineligible": "数据已提交，发布资格不满足",
            "commit_confirmed": "提交响应异常，收据已确认数据提交，暂停供检查",
            "commit_outcome_unknown": "提交结果未知，请按收据核对后续跑",
        }
        print(f"ingest {args.provider} 已停止：{labels[stop.outcome]}", file=sys.stderr)
        print(f"  已提交: {done}", file=sys.stderr)
        print(
            f"  已处理交易日: {', '.join(map(str, stop.committed_days)) or '无'}", file=sys.stderr
        )
        print(f"  停止日: {stop.stopped_day}；收据: {stop.receipt_id}", file=sys.stderr)
        print(f"  停止原因: {', '.join(stop.reasons)}", file=sys.stderr)
        print(
            f"  后续所选日期未继续：停止日之后至 {stop.requested_end}；"
            f"月份筛选={','.join(stop.selected_months) if stop.selected_months else '全部'}",
            file=sys.stderr,
        )
        print(f"  未执行 importer: {', '.join(exc.skipped) or '无'}", file=sys.stderr)
        return (
            EXIT_INGEST_PUBLICATION_STOPPED
            if stop.outcome == "publication_ineligible"
            else EXIT_INGEST_TRANSACTION_STOPPED
        )
    except ingest.IngestRunError as exc:
        done = ", ".join(f"{r.target}={r.rows_written}" for r in exc.completed) or "无"
        print(f"ingest {args.provider} 失败: {exc.importer}: {exc.error}", file=sys.stderr)
        print(f"  已提交: {done}", file=sys.stderr)
        print(f"  未执行: {', '.join(exc.skipped) or '无'}", file=sys.stderr)
        return EXIT_INGEST_FAILED
    for r in results:
        log.info("ingest %s -> rows=%d warnings=%d", r.target, r.rows_written, len(r.warnings))
    print(
        f"ingest {args.provider} 完成: "
        + ", ".join(f"{r.target}={r.rows_written}" for r in results)
    )
    warned = [r for r in results if r.warnings]
    if warned:
        for r in warned:
            print(f"  需复核 {r.target}: {'; '.join(r.warnings)}", file=sys.stderr)
        return EXIT_INGEST_WARNINGS
    return 0


def cmd_total_return(args: argparse.Namespace, cfg: Config) -> int:
    """将已下载的 DS08 全收益基准快照按来源和版本入库。"""
    from gr_data.ingest.tushare.total_return import import_total_return

    with connect(_pg(cfg)) as conn, conn.transaction():
        symbol, version, rows = import_total_return(conn, args.prices, args.calendar)
    print(f"{symbol} {version} {rows}")
    return 0


def cmd_own(args: argparse.Namespace, cfg: Config) -> int:
    from gr_data.common.ownership import OwnershipManager

    with connect(_pg(cfg)) as conn:
        mgr = OwnershipManager(conn)
        if args.action == "list":
            for o in mgr.list_all():
                print(f"  {o.target} <- {o.provider} ({o.channel})")
        elif args.action == "set":
            mgr.claim(args.target, args.provider, channel=args.channel, force=True)
            conn.commit()
            print(f"已登记 {args.target} -> {args.provider} ({args.channel})")
        elif args.action == "release":
            mgr.release(args.target)
            conn.commit()
            print(f"已解除 {args.target} 归属")
    return 0


def cmd_stream(args: argparse.Namespace, cfg: Config) -> int:
    print(
        "stream 为长驻实时进程，需注入已登录的供应商 SDK。"
        "请在部署脚本中构造 handler、claim_ownership 后驱动 bridge/PgTickWriter。"
        "详见 getrich-design 仓的 data-platform/architecture.md（stream 层）。"
    )
    return 0


def cmd_capture_rq_dividends(args: argparse.Namespace, cfg: Config) -> int:
    """采集指定代码清单的分红。"""
    from gr_data.common.paths import RawPaths
    from gr_data.raw import _build_client
    from gr_data.raw.ricequant.dividend_capture import capture_rq_dividends

    ids = args.order_book_ids.read_text(encoding="utf-8").splitlines()
    path = capture_rq_dividends(
        _build_client("ricequant", cfg), ids, RawPaths(cfg.raw_root), batch_size=args.batch_size
    )
    print(path)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gr-data", description="GetRich 数据接入层 CLI")
    p.add_argument("--config", help="配置文件路径", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)

    from gr_data.diagnosis_daily.cli import register

    register(sub)
    raw = sub.add_parser("raw", help="抓取 raw 数据落 parquet")
    raw.add_argument("provider", choices=["yinhe", "ricequant", "insight", "tushare", "datayes"])
    raw.add_argument("--mode", choices=["init", "update"], default="update")
    raw.add_argument("--only", help="逗号分隔的 fetcher 子集")
    raw.set_defaults(func=cmd_raw)

    ing = sub.add_parser("ingest", help="入库到 PostgreSQL")
    ing.add_argument("provider", choices=["yinhe", "ricequant", "insight", "tushare", "datayes"])
    ing.add_argument("--only", help="逗号分隔的 importer 子集")
    ing.add_argument("--force-ownership", action="store_true", help="允许转移目标表归属")
    ing.add_argument(
        "--months",
        help="只入库这些自然月，逗号分隔，支持 A..B 闭区间（如 2021-11..2026-08）。"
        "用于把大数据集分批入库，避免一次读全历史撑爆内存。",
    )
    ing.add_argument(
        "--observation-id",
        help="精确选择米筐风险观察（32 位小写十六进制）；须 --only rq_risk_model",
    )
    ing.set_defaults(func=cmd_ingest)

    st = sub.add_parser("stream", help="实时行情入库（长驻）")
    st.add_argument("provider", choices=["yinhe", "insight"])
    st.add_argument("--symbols", help="逗号分隔的订阅标的")
    st.set_defaults(func=cmd_stream)

    # 建库与迁移不在这里 —— DDL 的唯一真源是 gr-db，用 `gr-db migrate`。

    rq_div = sub.add_parser("replay-capture-rq-dividends", help="冻结米筐分红与送转全历史")
    rq_div.add_argument(
        "--order-book-ids", required=True, type=Path, help="升序去重的在市沪深 A 股代码文件"
    )
    rq_div.add_argument("--batch-size", type=int, default=1000)
    rq_div.set_defaults(func=cmd_capture_rq_dividends)

    benchmark = sub.add_parser("benchmark-import", help="导入 Tushare DS08 全收益指数日收益")
    benchmark.add_argument("--prices", required=True, type=Path)
    benchmark.add_argument("--calendar", required=True, type=Path)
    benchmark.set_defaults(func=cmd_total_return)

    own = sub.add_parser("own", help="表归属管理")
    own.add_argument("action", choices=["list", "set", "release"])
    own.add_argument("target", nargs="?", help="如 market.stock_bar_1d")
    own.add_argument("provider", nargs="?")
    own.add_argument("channel", nargs="?", default="ingest", choices=["ingest", "stream"])
    own.set_defaults(func=cmd_own)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    environment = load_environment(install=True)
    cfg = load_config(args.config, environment=environment)
    _configure_logging_from(cfg)
    try:
        return args.func(args, cfg)
    except RuntimeError as exc:
        # 缺凭证／缺供应商 SDK 是**预期内**的配置问题，不是程序缺陷：
        # 打一行可执行的提示就够了，甩一整页 traceback 只会淹没真正的原因。
        # 其他异常照常抛出，保留完整栈便于排查。
        log.error("%s", exc)
        print(f"错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
