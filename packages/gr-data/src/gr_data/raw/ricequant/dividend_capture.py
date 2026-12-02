"""冻结米筐 DS06 原件与分片凭据。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pandas as pd
import polars as pl

from gr_data.common.paths import RawPaths
from gr_data.common.replay_evidence import read_replay_frames, replay_hash, write_replay_snapshot
from gr_data.common.retry import PermanentError, retry_call
from gr_data.common.ricequant_specs import BudgetDeferredError
from gr_data.raw.ricequant.client import RicequantClient, RicequantDividendClient
from gr_data.raw.ricequant.fetchers.supplements import _check_quota


REQUIRED_FIELDS = {
    "dividend": (
        "order_book_id",
        "declaration_announcement_date",
        "ex_dividend_date",
        "book_closure_date",
        "payable_date",
        "quarter",
        "dividend_cash_before_tax",
        "round_lot",
    ),
    "split": (
        "order_book_id",
        "ex_dividend_date",
        "book_closure_date",
        "payable_date",
        "split_coefficient_from",
        "split_coefficient_to",
    ),
    "dividend_info": (
        "order_book_id",
        "ex_dividend_date",
        "event_procedure",
        "info_date",
        "effective_date",
        "special_dividend",
        "dividend_type",
        "dividend_bonus_share",
        "dividend_transferred_share",
    ),
}
ROW_KEYS = {"dividend": "div_rows", "split": "split_rows", "dividend_info": "info_rows"}
RECEIPT = ".coverage.json"


def _validate_ids(ids: Sequence[str]) -> None:
    if (
        not ids
        or list(ids) != sorted(set(ids))
        or any(
            not re.fullmatch(
                r"(?!900\d{3}\.XSHG|(?:200\d{3}|201872)\.XSHE)\d{6}\.(XSHG|XSHE)", code
            )
            for code in ids
        )
    ):
        raise ValueError("Expected a sorted, unique CN-A RiceQuant request universe")


def _frame(raw: pd.DataFrame | None, kind: str) -> pl.DataFrame:
    if raw is None:
        # SDK 以 None 表示无事件。
        return pl.DataFrame(schema={key: pl.Null for key in REQUIRED_FIELDS[kind]})
    if not isinstance(raw, pd.DataFrame):
        raise ValueError(f"Invalid RiceQuant response: {kind}")
    frame = raw.reset_index() if any(raw.index.names) else raw
    if not set(REQUIRED_FIELDS[kind]) <= set(frame.columns):
        raise ValueError(f"Incomplete RiceQuant response schema: {kind}")
    return pl.from_pandas(frame)


class _QuotaDeferredError(BudgetDeferredError, PermanentError):
    """额度不足时停止重试。"""


def _fetch(
    client: RicequantDividendClient,
    fetch: Callable[[list[str]], pd.DataFrame | None],
    ids: list[str],
) -> pd.DataFrame | None:
    def attempt() -> pd.DataFrame | None:
        try:
            _check_quota(cast(RicequantClient, client), 0.10)
            client.validate_dividend_ids(ids)
            return fetch(ids)
        except BudgetDeferredError as exc:
            raise _QuotaDeferredError(str(exc)) from exc

    return retry_call(attempt)


def capture_rq_dividends(
    client: RicequantDividendClient,
    order_book_ids: Sequence[str],
    paths: RawPaths,
    *,
    batch_size: int = 1000,
) -> Path:
    """按在市沪深 A 股清单冻结分红历史。"""
    _validate_ids(order_book_ids)
    if type(batch_size) is not int or batch_size <= 0:
        raise ValueError("Expected a positive RiceQuant batch size")
    ids = list(order_book_ids)
    fetchers = {
        "dividend": client.get_dividend,
        "split": client.get_split,
        "dividend_info": client.get_dividend_info,
    }
    frames: dict[str, list[pl.DataFrame]] = {key: [] for key in fetchers}
    receipts = []
    for index, offset in enumerate(range(0, len(ids), batch_size)):
        chunk = ids[offset : offset + batch_size]
        counts = {}
        for kind, fetch in fetchers.items():
            frame = _frame(_fetch(client, fetch, chunk), kind)
            if not set(frame["order_book_id"]) <= set(chunk):
                raise ValueError(f"Out-of-scope response: {kind}")
            frames[kind].append(frame)
            counts[ROW_KEYS[kind]] = frame.height
        receipts.append(
            {
                "chunk_index": index,
                "requested_ids_hash": replay_hash(chunk),
                "requested_count": len(chunk),
                **counts,
                "completed": True,
            }
        )

    observed = datetime.now(timezone.utc)
    parent = paths.dataset_dir("ricequant", "rq_dividend")
    target = parent / f"{observed:%Y%m%dT%H%M%S%fZ}-{uuid4().hex}"
    return write_replay_snapshot(
        target,
        {
            f"rq_{kind}.parquet": pl.concat(pieces, how="diagonal_relaxed")
            for kind, pieces in frames.items()
        },
        {
            "version": "rq-div-batch-v1",
            "source": "ricequant",
            "observed_at": observed.isoformat(),
            "order_book_ids": ids,
            "universe_hash": replay_hash(ids),
            "batch_size": batch_size,
            "chunks": receipts,
        },
        read_rq_dividend_batch,
        batch_sha=True,
    )


def read_rq_dividend_batch(
    directory: Path,
) -> tuple[dict[str, Any], dict[str, pl.DataFrame], datetime]:
    """核对文件哈希与分片行边界。"""
    proof = json.loads((directory / RECEIPT).read_bytes())
    digest = proof.pop("batch_sha256")
    if replay_hash(proof) != digest:
        raise ValueError("RiceQuant batch SHA-256 mismatch")
    proof["batch_sha256"] = digest
    ids = proof["order_book_ids"]
    _validate_ids(ids)
    size = proof["batch_size"]
    observed = datetime.fromisoformat(proof["observed_at"])
    if (
        proof["version"] != "rq-div-batch-v1"
        or proof["source"] != "ricequant"
        or observed.utcoffset() != timezone.utc.utcoffset(None)
        or observed > datetime.now(timezone.utc)
        or replay_hash(ids) != proof["universe_hash"]
        or type(size) is not int
        or size <= 0
        or set(proof["files"]) != {f"rq_{key}.parquet" for key in REQUIRED_FIELDS}
    ):
        raise ValueError("Invalid RiceQuant dividend receipt")
    files = read_replay_frames(directory, proof["files"])
    frames = {name: files[f"rq_{name}.parquet"] for name in REQUIRED_FIELDS}
    for name, frame in frames.items():
        if not set(REQUIRED_FIELDS[name]) <= set(frame.columns):
            raise ValueError(f"Incomplete RiceQuant dividend columns: {name}")
    offsets = dict.fromkeys(frames, 0)
    for index, (offset, chunk) in enumerate(
        zip(range(0, len(ids), size), proof["chunks"], strict=True)
    ):
        requested = ids[offset : offset + size]
        if (
            chunk["chunk_index"] != index
            or chunk["requested_count"] != len(requested)
            or chunk["completed"] is not True
            or chunk["requested_ids_hash"] != replay_hash(requested)
        ):
            raise ValueError("Missing, duplicated or incomplete RiceQuant request chunk")
        requested_set = set(requested)
        for kind, frame in frames.items():
            count = chunk[ROW_KEYS[kind]]
            if type(count) is not int or count < 0 or offsets[kind] + count > frame.height:
                raise ValueError(f"Invalid RiceQuant chunk row count: {kind}")
            if not set(frame.slice(offsets[kind], count)["order_book_id"]) <= requested_set:
                raise ValueError(f"Out-of-scope RiceQuant chunk rows: {kind}")
            offsets[kind] += count
    if any(offsets[kind] != frame.height for kind, frame in frames.items()):
        raise ValueError("Unaccounted RiceQuant dividend rows")
    return proof, frames, observed
