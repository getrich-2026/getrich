"""DS06 发布及读取共用的规范事件指纹，含完整经济键与回放字段。"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from gr_data.common.ricequant_specs import semantic_hash


replay_hash = semantic_hash


if TYPE_CHECKING:
    import polars as pl


DIVIDEND_SIGNATURE_SQL = """
    SELECT count(*) AS row_count,
           encode(sha256(convert_to(COALESCE(jsonb_agg(jsonb_build_array(
             period_end, implementation_date, record_date, ex_date, pay_date, share_listing_date,
             cash_per_share, shares_per_share
           ) ORDER BY period_end, implementation_date), '[]'::jsonb)::text,'UTF8')),'hex') AS digest
    FROM finance.dividend WHERE instrument_id=%s AND raw_sha256=%s AND source='tushare'
"""

# 新切片显式指定来源。
DIVIDEND_SIGNATURE_BY_SOURCE_SQL = DIVIDEND_SIGNATURE_SQL.replace(
    "AND source='tushare'", "HAVING bool_and(source=%s) IS NOT FALSE"
).replace(
    "cash_per_share, shares_per_share",
    "trim_scale(cash_per_share)::text, trim_scale(shares_per_share)::text",
)

REPLAY_LOCK = 7342061105
RQ_COVERAGE_START = date(2018, 1, 1)
DividendEvent = tuple[
    date, date, date | None, date, date | None, date | None, Decimal | None, Decimal | None
]
ReplayMember = tuple[int, str, int, str, date | None]


def compute_replay_members_hash(members: Iterable[ReplayMember]) -> str:
    rows = sorted(members, key=lambda row: row[0])
    if len(rows) != len({row[0] for row in rows}):
        raise ValueError("Duplicate replay member")
    return replay_hash([[*row[:4], row[4].isoformat() if row[4] else None] for row in rows])


def compute_stock_slice_sha256(instrument_id: int, events: Iterable[DividendEvent]) -> str:
    return replay_hash(
        {
            "version": "rq-div-slice-v1",
            "source": "ricequant",
            "coverage_start": RQ_COVERAGE_START.isoformat(),
            "instrument_id": instrument_id,
            "events": _encode_events(events),
        }
    )


def compute_dividend_event_digest(events: Iterable[DividendEvent]) -> str:
    """匹配 PostgreSQL jsonb 数组的文本表示，供首次写入和重放回读核验。"""
    return sha256(json.dumps(_encode_events(events)).encode("utf-8")).hexdigest()


def _encode_events(events: Iterable[DividendEvent]) -> list[list[str | None]]:
    def encode(value: date | Decimal | None) -> str | None:
        if isinstance(value, date):
            return value.isoformat()
        if value is None:
            return None
        if not value.is_finite():
            raise ValueError("Non-finite dividend amount")
        if value == 0:
            return "0"
        fixed = format(value, "f")
        return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed

    rows = sorted(events, key=lambda row: row[:2])
    if len(rows) != len({row[:2] for row in rows}):
        raise ValueError("Duplicate dividend event key")
    return [[encode(value) for value in row] for row in rows]


def write_replay_snapshot(
    target: Path,
    files: Mapping[str, pl.DataFrame],
    receipt: dict[str, Any],
    validate: Callable[[Path], object],
    *,
    batch_sha: bool = False,
) -> Path:
    """验证同目录原件及凭据后原子发布整份观察。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".capture-") as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir()
        hashes = {}
        for name, frame in files.items():
            path = stage / name
            frame.write_parquet(path, compression="zstd")
            hashes[name] = sha256(path.read_bytes()).hexdigest()
        proof = {**receipt, "files": hashes}
        if batch_sha:
            proof["batch_sha256"] = replay_hash(proof)
        (stage / ".coverage.json").write_text(json.dumps(proof, sort_keys=True), encoding="utf-8")
        validate(stage)
        stage.rename(target)
    return target


def read_replay_frames(directory: Path, hashes: Mapping[str, str]) -> dict[str, pl.DataFrame]:
    import polars as pl

    frames = {}
    for name, expected in hashes.items():
        content = (directory / name).read_bytes()
        if sha256(content).hexdigest() != expected:
            raise ValueError(f"Replay Parquet SHA-256 mismatch: {name}")
        frames[name] = pl.read_parquet(BytesIO(content))
    return frames
