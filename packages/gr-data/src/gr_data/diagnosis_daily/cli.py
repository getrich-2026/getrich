"""有界、前台执行的诊断日更命令；调度由仓外运维负责。"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from gr_data.common.paths import RawPaths
from gr_data.config.pipeline import Config
from gr_data.db.postgres.sync import connect

from . import apply, latest_publication, preflight_auto_replay, prepare, probe_upstream
from .evidence import write_json


log = logging.getLogger(__name__)


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("diagnosis-daily", help="两阶段诊断日更（前台、有界）")
    parser.add_argument("action", choices=("prepare", "apply", "run", "status", "probe"))
    parser.add_argument("--day", type=date.fromisoformat)
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--artifact", type=Path, help="单日阶段A产物目录；apply时必填")
    parser.add_argument("--reuse-raw", type=Path, help="复用完整原件，仍重新执行只读预检")
    replay = parser.add_mutually_exclusive_group()
    replay.add_argument("--no-auto-replay", action="store_true", help="关闭自动全市场回放")
    replay.add_argument(
        "--replay-bundle",
        type=Path,
        help="可选回放证据包目录（含分红、退市全集及可选全收益基准原件）",
    )
    parser.add_argument(
        "--probe-upstream",
        action="store_true",
        help="采集前轻量探测米筐同日 v2 暴露是否就绪；未就绪时零写退出 0",
    )
    parser.add_argument(
        "--refresh-empty-roe",
        action="store_true",
        help="忽略空观察冷却记录，强制重查缺年报标的的 Tushare 年报 ROE",
    )
    parser.set_defaults(func=run)


def _frozen(data: dict, day: date, auto: bool, manual: bool) -> None:
    if (data["day"], bool(data.get("replay_universe")), bool(data.get("replay_bundle"))) != (
        str(day),
        auto,
        manual,
    ):
        raise ValueError("Frozen day or replay mode differs")


def run(args: argparse.Namespace, cfg: Config) -> int:
    from gr_data.cli import _pg
    from gr_data.raw.ricequant.client import RqdatacClient
    from gr_data.raw.tushare.client import TushareProClient

    pg = _pg(cfg)
    root = RawPaths(cfg.raw_root).dataset_dir("diagnosis", "daily")
    state = root / "last-run.json"
    requested_artifact: Path | None = args.artifact
    artifact = requested_artifact
    current_day: date | None = getattr(args, "day", None)
    probe_enabled = bool(getattr(args, "probe_upstream", False))
    refresh_empty_roe = bool(getattr(args, "refresh_empty_roe", False))
    bundle = getattr(args, "replay_bundle", None)
    auto = bundle is None and not getattr(args, "no_auto_replay", False)
    try:
        target = current_day if args.action == "run" else None
        if target and (args.start or args.end):
            raise ValueError("--day is mutually exclusive with --start/--end")
        if args.action == "apply":
            if args.artifact is None:
                raise ValueError("apply requires --artifact")
            result = apply(pg, args.artifact)
        elif args.action == "status":
            with connect(pg) as conn, conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                p = latest_publication(conn)
                result = {
                    "latest_publication": p["data_version_id"],
                    "as_of_date": str(p["as_of_date"]),
                    "valid": p["valid"],
                    "last_run": json.loads(state.read_text()) if state.exists() else None,
                }
        else:
            now = datetime.now(ZoneInfo("Asia/Shanghai"))
            last_closed = now.date() if now.time() >= time(15) else now.date() - timedelta(days=1)
            if auto and args.action in ("prepare", "run"):
                today = now.date()
                last_closed = today - timedelta(days=1)
                explicit_range = args.action == "run" and (
                    args.start == today
                    or (args.end is not None and (args.start or date.min) <= today <= args.end)
                )
                if current_day == today or explicit_range:
                    pending = {
                        "status": "pending_upstream",
                        "day": str(today),
                        "reason": "Shanghai observation date has not closed",
                    }
                    write_json(state, pending)
                    print(json.dumps(pending))
                    return 0
            if target is not None and target > last_closed:
                raise ValueError("Invalid completed trading-day range")
            environment = cfg.environment
            if environment is None:
                raise ValueError("Daily CLI requires an explicit environment snapshot")
            token = environment.values.get("TUSHARE_TOKEN", "")
            ts = TushareProClient(token)
            rq = RqdatacClient(
                license_key=environment.values.get("RICEQUANT_API_KEY", ""),
                connect_timeout=5,
                timeout=60,
            )

            def prepare_day(path: Path, day: date) -> dict:
                return prepare(
                    pg,
                    path,
                    day,
                    tushare=ts,
                    ricequant=rq,
                    auto_replay=auto,
                    tushare_token=token,
                    replay_bundle=bundle,
                    reuse_raw=args.reuse_raw,
                    refresh_empty_roe=refresh_empty_roe,
                )

            if args.action == "probe":
                target_day = args.day
                if target_day is None:
                    with connect(pg) as conn, conn.transaction():
                        conn.execute("SET TRANSACTION READ ONLY")
                        row = conn.execute(
                            "SELECT max(trading_day) FROM meta.trading_calendar "
                            "WHERE exchange='XSHG' AND is_open AND trading_day <= %s",
                            (last_closed,),
                        ).fetchone()
                        target_day = row[0] if row else None
                if target_day is None or target_day > last_closed:
                    raise ValueError("probe requires a completed target trading day")
                current_day = target_day
                probe_check = probe_upstream(pg, target_day, ricequant=rq)
                result = {k: v for k, v in probe_check.items() if k != "ready"}
            elif args.action == "prepare":
                if args.day is None or args.day > last_closed:
                    raise ValueError("prepare requires a completed target trading day")
                current_day = args.day
                artifact = (
                    Path(args.artifact) if args.artifact is not None else root / str(args.day)
                )
                if probe_enabled and not (artifact / "prepared.json").exists():
                    if auto:
                        preflight_auto_replay(pg, args.day)
                    probe_check = probe_upstream(
                        pg, args.day, ricequant=rq, require_after_latest=True
                    )
                    if not probe_check["ready"]:
                        pending_result = {
                            "status": "pending_upstream",
                            "day": str(args.day),
                            "reason": probe_check["reason"],
                        }
                        write_json(state, pending_result)
                        print(json.dumps(pending_result, ensure_ascii=False))
                        return 0
                prepared = prepare_day(artifact, args.day)
                if prepared.get("status") == "pending_upstream":
                    write_json(state, prepared)
                    print(json.dumps(prepared))
                    return 0
                result = {
                    "status": "ready",
                    "day": str(args.day),
                    "artifact": str(artifact),
                    "version_id": prepared["version_id"],
                }
                if prepared.get("archived_attempt"):
                    result["archived_attempt"] = prepared["archived_attempt"]
            else:
                with connect(pg) as conn, conn.transaction():
                    conn.execute("SET TRANSACTION READ ONLY")
                    previous = latest_publication(conn)
                    saved = json.loads(state.read_text()) if state.exists() else {}
                    candidate = Path(saved.get("artifact") or root / str(previous["as_of_date"]))
                    prepared_file = candidate / "prepared.json"
                    committed = None
                    if (
                        prepared_file.exists()
                        and not (candidate / "replay/delisting_audit.json").exists()
                    ):
                        frozen = json.loads(prepared_file.read_text())
                        if frozen.get("replay_universe") or frozen.get("replay_bundle"):
                            committed = conn.execute(
                                "SELECT as_of_date FROM diag.data_publication "
                                "WHERE data_version_id=%s",
                                (frozen["version_id"],),
                            ).fetchone()
                            if committed:
                                _frozen(frozen, committed[0], auto, bundle is not None)
                if committed:
                    artifact = candidate
                    result = apply(pg, candidate)
                    write_json(
                        state, {**result, "day": str(committed[0]), "artifact": str(candidate)}
                    )
                    print(json.dumps(result, ensure_ascii=False, default=str))
                    return 0
                with connect(pg) as conn, conn.transaction():
                    conn.execute("SET TRANSACTION READ ONLY")
                    first = target or args.start or previous["as_of_date"] + timedelta(days=1)
                    last = target or args.end or last_closed
                    recovery = (
                        target is not None
                        and ((requested_artifact or root / str(target)) / "prepared.json").exists()
                    )
                    if not previous["valid"] and not recovery:
                        if auto:
                            preflight_auto_replay(pg, first)
                        raise ValueError("Latest publication is invalid")
                    if not (target or args.start) and last < first and last <= last_closed:
                        result = {"status": "up_to_date", "as_of_date": str(previous["as_of_date"])}
                        write_json(state, result)
                        print(json.dumps(result))
                        return 0
                    if first > last or last > last_closed:
                        raise ValueError("Invalid completed trading-day range")
                    dates = conn.execute(
                        (
                            "SELECT trading_day FROM meta.trading_calendar WHERE exchange='XSHG' "
                            "AND is_open AND trading_day BETWEEN %s AND %s ORDER BY trading_day"
                        ),
                        (first, last),
                    ).fetchall()
                    count = conn.execute(
                        (
                            "SELECT count(*) FROM meta.trading_calendar WHERE exchange='XSHG' AND"
                            " trading_day BETWEEN %s AND %s"
                        ),
                        (first, last),
                    ).fetchone()
                    if count is None or count[0] != (last - first).days + 1:
                        raise ValueError("Trading calendar does not cover the requested range")
                results = []
                skipped_dates = []
                for (day,) in dates:
                    if day <= previous["as_of_date"] and not recovery:
                        skipped_dates.append(str(day))
                        continue
                    current_day = day
                    artifact = (requested_artifact if target else None) or root / str(day)
                    prepared_path = artifact / "prepared.json"
                    if prepared_path.exists():
                        _frozen(
                            json.loads(prepared_path.read_text()), day, auto, bundle is not None
                        )
                    elif probe_enabled:
                        if auto:
                            preflight_auto_replay(pg, day)
                        probe_check = probe_upstream(
                            pg, day, ricequant=rq, require_after_latest=True
                        )
                        if not probe_check["ready"]:
                            pending_state: dict[str, object] = {
                                "status": "pending_upstream",
                                "day": str(day),
                                "reason": probe_check["reason"],
                            }
                            if results:
                                pending_state["publications"] = results
                            if skipped_dates:
                                pending_state["skipped_dates"] = skipped_dates
                            write_json(state, pending_state)
                            print(json.dumps(pending_state, ensure_ascii=False, default=str))
                            return 0
                    write_json(
                        state,
                        {"status": "running", "day": day, "phase": "A", "artifact": str(artifact)},
                    )
                    # 已准备批次按固定观察恢复；不在失败后换原件冒充同一批次。
                    if not prepared_path.exists():
                        prepared = prepare_day(artifact, day)
                        if prepared.get("status") == "pending_upstream":
                            write_json(state, prepared)
                            print(json.dumps(prepared))
                            return 0
                    write_json(
                        state,
                        {"status": "running", "day": day, "phase": "B", "artifact": str(artifact)},
                    )
                    results.append(apply(pg, artifact))
                    write_json(
                        state,
                        {
                            "status": results[-1].get("status", "published"),
                            "day": day,
                            "artifact": str(artifact),
                            "version_id": results[-1]["version_id"],
                        },
                    )
                result = {
                    "status": "complete",
                    "publications": results,
                    "skipped_dates": skipped_dates,
                }
        if args.action not in ("status", "probe"):
            write_json(
                state,
                {
                    "status": "audit_recovered"
                    if result.get("status") == "audit_recovered"
                    else "success",
                    "action": args.action,
                    "result": result,
                    "artifact": str(artifact) if artifact else None,
                },
            )
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0
    except Exception as exc:
        # 不输出供应商异常原文或连接参数；详细阶段诊断见对应产物status。
        previous_state = json.loads(state.read_text()) if state.exists() else {}
        if artifact is None and previous_state.get("artifact"):
            artifact = Path(previous_state["artifact"])
        detail = {}
        if artifact is not None and (artifact / "status.json").exists():
            detail = json.loads((artifact / "status.json").read_text())
        reason = (
            str(exc)
            if isinstance(exc, ValueError) or type(exc).__module__.startswith("gr_data.")
            else "Inspect private artifact status for upstream failure"
        )
        write_json(
            state,
            {
                **previous_state,
                "status": "failed",
                "action": args.action,
                "day": str(current_day) if current_day else previous_state.get("day"),
                "error_type": type(exc).__name__,
                "reason": reason,
                "failed_stage": detail.get("stage") or detail.get("phase"),
                "artifact": str(artifact) if artifact else None,
                **(
                    {"archived_attempt": detail["archived_attempt"]}
                    if detail.get("archived_attempt")
                    else {}
                ),
            },
        )
        log.error(
            "Diagnostic daily update failed action=%s type=%s", args.action, type(exc).__name__
        )
        return 1
