from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from gr_data.common.paths import RawPaths
from gr_data.common.replay_evidence import replay_hash
from gr_data.common.retry import PermanentError
from gr_data.common.ricequant_specs import BudgetDeferredError
from gr_data.raw.ricequant.client import RqdatacClient
from gr_data.raw.ricequant.dividend_capture import (
    REQUIRED_FIELDS,
    capture_rq_dividends,
    read_rq_dividend_batch,
)


class DividendClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.quota = {"bytes_limit": 100, "bytes_used": 0}

    def validate_dividend_ids(self, ids: list[str]) -> None:
        pass

    def get_quota(self) -> dict[str, Any]:
        return self.quota

    def get_dividend(self, ids: list[str]) -> pd.DataFrame | None:
        self.calls.append(("dividend", ids))
        return None

    def get_split(self, ids: list[str]) -> pd.DataFrame | None:
        self.calls.append(("split", ids))
        return None

    def get_dividend_info(self, ids: list[str]) -> pd.DataFrame | None:
        self.calls.append(("dividend_info", ids))
        return None


def test_capture_slices_and_covers_empty_symbols(tmp_path: Path) -> None:
    client = DividendClient()
    ids = [f"{value:06d}.XSHE" for value in range(1, 1002)]
    path = capture_rq_dividends(client, ids, RawPaths(tmp_path))
    proof, frames, _ = read_rq_dividend_batch(path)
    assert client.calls == [
        (kind, batch) for batch in (ids[:1000], ids[1000:]) for kind in REQUIRED_FIELDS
    ]
    assert proof["universe_hash"] == replay_hash(ids)
    assert proof.pop("batch_sha256") == replay_hash(proof)
    assert [item["requested_count"] for item in proof["chunks"]] == [1000, 1]
    assert all(frame.is_empty() for frame in frames.values())


@pytest.mark.parametrize("mutation", ["missing", "repeat", "incomplete", "unaccounted"])
def test_verified_receipt_rejects_invalid_chunk_boundaries(tmp_path: Path, mutation: str) -> None:
    path = capture_rq_dividends(
        DividendClient(), ["000001.XSHE", "600000.XSHG"], RawPaths(tmp_path), batch_size=1
    )
    receipt = path / ".coverage.json"
    proof = json.loads(receipt.read_bytes())
    proof.pop("batch_sha256")
    chunks = proof["chunks"]
    if mutation == "missing":
        chunks.pop()
    elif mutation == "repeat":
        chunks[1] = chunks[0]
    else:
        chunks[0].update({"completed": False} if mutation == "incomplete" else {"div_rows": 1})
    proof["batch_sha256"] = replay_hash(proof)
    receipt.write_text(json.dumps(proof))
    with pytest.raises(ValueError):
        read_rq_dividend_batch(path)


@pytest.mark.parametrize("code", ["900901.XSHG", "200001.XSHE", "201872.XSHE", "430047.XBSE"])
def test_capture_rejects_non_a_share_universe_before_request(tmp_path, code):
    client = DividendClient()
    with pytest.raises(ValueError, match="CN-A"):
        capture_rq_dividends(client, [code], RawPaths(tmp_path))
    assert client.calls == []


def test_out_of_scope_or_invalid_frame_cannot_publish(tmp_path: Path, monkeypatch) -> None:
    client = DividendClient()
    row = dict.fromkeys(REQUIRED_FIELDS["dividend"]) | {"order_book_id": "000002.XSHE"}
    for rows, error in (([row], "Out-of-scope"), ([], "Incomplete")):
        frame = pd.DataFrame(rows)
        monkeypatch.setattr(client, "get_dividend", lambda _, frame=frame: frame)
        with pytest.raises(ValueError, match=error):
            capture_rq_dividends(client, ["000001.XSHE"], RawPaths(tmp_path))
    assert list(tmp_path.iterdir()) == []


def _sdk(monkeypatch, client, quota, dividend):
    def empty(*args, **kwargs):
        return None

    sdk = SimpleNamespace(
        user=SimpleNamespace(get_quota=quota),
        get_dividend=dividend,
        get_split=empty,
        get_dividend_info=empty,
    )
    monkeypatch.setattr(client, "_rq", sdk)


def test_quota_permission_and_network_retry(tmp_path, monkeypatch):
    class SDKError(Exception):
        def __init__(self, code: int):
            self.rqerrno = code

    client = RqdatacClient()
    paths = RawPaths(tmp_path)
    ids = ["000001.XSHE"]
    waits = []
    monkeypatch.setattr("gr_data.common.retry.sleep_s", waits.append)
    attempts = []
    errors = [SDKError(-1)]

    def dividend(ids, *, market):
        attempts.append((ids, market))
        if errors:
            raise errors.pop()

    quota = {"bytes_limit": 100, "bytes_used": 90}
    _sdk(monkeypatch, client, lambda: quota, dividend)
    monkeypatch.setattr(
        "rqdatac.services.basic._all_obid_to_type", lambda _: {"000001.XSHE": ("CS", "000001.XSHE")}
    )

    with pytest.raises(BudgetDeferredError):
        capture_rq_dividends(client, ids, paths)
    assert attempts == waits == []
    quota["bytes_used"] = 0
    capture_rq_dividends(client, ids, paths)
    assert len(attempts) == 2 and waits == [3.0]
    errors.append(SDKError(6))
    with pytest.raises(PermanentError, match="权限"):
        capture_rq_dividends(client, ids, paths)
    assert len(attempts) == 3 and waits == [3.0]


def test_parallel_capture_cannot_sign_sdk_dropped_code(tmp_path, monkeypatch):
    client = RqdatacClient()
    code = "000001.XSHE"
    barrier, passed = Barrier(2), Event()

    def registry(_market):
        if not passed.is_set():
            barrier.wait(timeout=5)
            passed.set()
        return {code: ("CS", code), "000002.XSHE": ("CS", code)}

    _sdk(monkeypatch, client, lambda: {"bytes_limit": 0, "bytes_used": 0}, lambda *a, **kw: None)
    monkeypatch.setattr("rqdatac.services.basic._all_obid_to_type", registry)
    with ThreadPoolExecutor(2) as workers:
        good = workers.submit(capture_rq_dividends, client, [code], RawPaths(tmp_path / "good"))
        bad = workers.submit(
            capture_rq_dividends, client, [code, "000002.XSHE"], RawPaths(tmp_path / "bad")
        )
        with pytest.raises(PermanentError, match="rejected"):
            bad.result()
        assert (good.result() / ".coverage.json").is_file()
    assert not (tmp_path / "bad").exists()
