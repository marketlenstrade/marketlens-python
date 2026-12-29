"""Tests for the 1.2.0 exports flow.

Per-market: 302 redirect from the API → presigned bucket URL we fetch
unauthenticated. Per-series: JSON manifest with ready/pending/failed
buckets and one presigned URL per ready market.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx
import pytest
import respx

from conftest import BASE_URL
from marketlens import (
    AsyncMarketLens,
    ExportNotReadyError,
    IncompleteExportError,
    MarketLens,
    NotFoundError,
    RateLimitError,
    SeriesDownloadResult,
    SeriesRateLimited,
)


BUCKET_BASE = "https://bucket.example.com/marketlens"


def _market_404(mock_api, market_id: str = "m1") -> None:
    """Short-circuit the optional ``self._markets.get(...)`` lookup so the
    underlying-reference download is skipped."""
    mock_api.get(f"/markets/{market_id}").mock(
        return_value=httpx.Response(
            404, json={"error": {"code": "MARKET_NOT_FOUND", "message": "x"}},
        )
    )


def _series_404(mock_api, series_id: str) -> None:
    """Short-circuit the optional underlying walk in ``download_series``.

    ``self._series.walk(...)`` hits ``/series/{id}`` first; a 404 there raises
    NotFoundError which is swallowed by ``download_series``'s ``except`` clause.
    """
    mock_api.get(f"/series/{series_id}").mock(
        return_value=httpx.Response(
            404, json={"error": {"code": "SERIES_NOT_FOUND", "message": "x"}},
        )
    )


# ── Bar batch download (download_market_bars_batch) ──────────────────


class TestBarsBatchDownload:
    def test_categorizes_ready_pending_not_found(self, mock_api, client, tmp_path):
        body = b"PAR1" + b"x" * 64
        url = f"{BUCKET_BASE}/metrics/r1-1m.parquet"
        mock_api.get("/markets/r1/orderbook/metrics/export").mock(
            return_value=httpx.Response(302, headers={"Location": url}))
        mock_api.get(url).mock(return_value=httpx.Response(200, content=body))
        mock_api.get("/markets/p1/orderbook/metrics/export").mock(
            return_value=httpx.Response(
                409, json={"error": {"code": "EXPORT_NOT_READY", "message": "pending"}}))
        mock_api.get("/markets/n1/orderbook/metrics/export").mock(
            return_value=httpx.Response(
                404, json={"error": {"code": "NOT_FOUND", "message": "x"}}))

        res = client.exports.download_market_bars_batch(
            ["r1", "p1", "n1"], resolution="1m", price="mid",
            data_dir=str(tmp_path), concurrency=1, progress=False,
        )

        assert res.ready == ["r1"]
        assert res.pending == ["p1"]
        assert res.not_found == ["n1"]
        assert (tmp_path / "metrics-r1-1m.parquet").read_bytes() == body
        assert os.fspath(res) == str(tmp_path)   # PathLike → usable as data_dir

    def test_allowance_wall_raises_and_window_wall_lands_in_outside(self, mock_api, client, tmp_path):
        from marketlens import FreeAllowanceExhaustedError, HistoryWindowError
        route = mock_api.get("/markets/w1/orderbook/metrics/export")
        route.mock(return_value=httpx.Response(403, json={"error": {"code": "HISTORY_WINDOW_EXCEEDED", "message": "free plan"}}))
        res = client.exports.download_market_bars_batch(
            ["w1"], resolution="1m", price="mid", data_dir=str(tmp_path), concurrency=2, progress=False,
        )
        assert isinstance(res.outside["w1"], HistoryWindowError) and res.ready == []
        route.mock(return_value=httpx.Response(402, json={"error": {"code": "FREE_ALLOWANCE_EXHAUSTED", "message": "free plan"}}))
        with pytest.raises(FreeAllowanceExhaustedError):
            client.exports.download_market_bars_batch(
                ["w1"], resolution="1m", price="mid", data_dir=str(tmp_path), concurrency=2, progress=False,
            )


def test_downloading_bar_counts_only_files_it_fetches(mock_api, client, tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    import marketlens.resources.exports as exports_mod

    bar = MagicMock()
    bar.__enter__.return_value = bar
    monkeypatch.setattr(exports_mod, "make_reporter", lambda **k: bar)
    ids = ["m1", "m2", "m3"]
    mock_api.get("/series/s1/export").mock(return_value=httpx.Response(200, json={
        "ready": [{"market_id": m, "url": f"{BUCKET_BASE}/history/{m}-compact.parquet"} for m in ids],
        "pending": [], "failed": [], "events_charged": 0,
    }))
    for m in ids[1:]:
        mock_api.get(f"{BUCKET_BASE}/history/{m}-compact.parquet").mock(
            return_value=httpx.Response(200, content=b"PAR1"))
    _series_404(mock_api, "s1")
    (tmp_path / "history-m1-compact.parquet").write_bytes(b"x")

    result = client.exports.download_series("s1", data_dir=str(tmp_path), progress=False)
    assert sorted(result.ready) == ids
    assert bar.batch_download_started.call_args.args[1] == 2
    assert bar.batch_download_advance.call_count == 2

    # Bars: a cached market neither counts nor advances; a missing one does,
    # whatever the attempt finds.
    bar.reset_mock()
    (tmp_path / "metrics-r1-1m.parquet").write_bytes(b"x")
    mock_api.get("/markets/n1/orderbook/metrics/export").mock(return_value=httpx.Response(
        404, json={"error": {"code": "NOT_FOUND", "message": "x"}}))
    client.exports.download_market_bars_batch(
        ["r1", "n1"], resolution="1m", price="mid", data_dir=str(tmp_path), progress=False,
    )
    assert bar.batch_download_started.call_args.args[1] == 1
    assert bar.batch_download_advance.call_count == 1


# ── Per-market download ────────────────────────────────────────────


class TestMarketDownload:
    def test_follows_302_to_presigned_url(self, mock_api, client, tmp_path):
        body = b"PAR1" + b"x" * 1024
        bucket_url = f"{BUCKET_BASE}/history/m1.parquet"
        mock_api.get("/markets/m1/export").mock(
            return_value=httpx.Response(
                302,
                headers={"Location": bucket_url, "X-Export-Events": "100"},
            )
        )
        mock_api.get(bucket_url).mock(return_value=httpx.Response(200, content=body))
        _market_404(mock_api)

        out = client.exports.download(
            "m1", data_dir=str(tmp_path), progress=False, coalesce=False,
        )

        assert (out / "history-m1.parquet").read_bytes() == body
        assert not list(tmp_path.glob("*.part"))

    def test_coalesce_default_compact(self, mock_api, client, tmp_path):
        bucket_url = f"{BUCKET_BASE}/history/m1-compact.parquet"
        mock_api.get("/markets/m1/export").mock(
            return_value=httpx.Response(302, headers={"Location": bucket_url})
        )
        mock_api.get(bucket_url).mock(return_value=httpx.Response(200, content=b"OK"))
        _market_404(mock_api)

        out = client.exports.download("m1", data_dir=str(tmp_path), progress=False)
        assert (out / "history-m1-compact.parquet").exists()

        export_calls = [
            c for c in mock_api.calls
            if c.request.url.path == "/v1/markets/m1/export"
        ]
        assert export_calls and "coalesce=true" in str(export_calls[0].request.url)

    def test_coalesce_false_writes_full(self, mock_api, client, tmp_path):
        bucket_url = f"{BUCKET_BASE}/history/m1.parquet"
        mock_api.get("/markets/m1/export").mock(
            return_value=httpx.Response(302, headers={"Location": bucket_url})
        )
        mock_api.get(bucket_url).mock(return_value=httpx.Response(200, content=b"OK"))
        _market_404(mock_api)

        out = client.exports.download(
            "m1", data_dir=str(tmp_path), progress=False, coalesce=False,
        )
        assert (out / "history-m1.parquet").exists()

        export_calls = [
            c for c in mock_api.calls
            if c.request.url.path == "/v1/markets/m1/export"
        ]
        assert export_calls and "coalesce" not in str(export_calls[0].request.url)

    def test_404_raises_not_found(self, mock_api, client, tmp_path):
        mock_api.get("/markets/missing/export").mock(
            return_value=httpx.Response(
                404, json={"error": {"code": "MARKET_NOT_FOUND", "message": "Market missing not found"}},
            )
        )
        with pytest.raises(NotFoundError):
            client.exports.download("missing", data_dir=str(tmp_path), progress=False)

    def test_409_raises_export_not_ready_with_fields(self, mock_api, client, tmp_path):
        mock_api.get("/markets/m1/export").mock(
            return_value=httpx.Response(
                409,
                json={"error": {
                    "code": "EXPORT_NOT_READY",
                    "message": "Export not ready (status=failed): worker crashed at step 3",
                }},
            )
        )
        with pytest.raises(ExportNotReadyError) as ei:
            client.exports.download("m1", data_dir=str(tmp_path), progress=False)
        assert ei.value.code == "EXPORT_NOT_READY"
        assert ei.value.export_status == "failed"
        assert ei.value.last_error == "worker crashed at step 3"

    def test_409_without_last_error(self, mock_api, client, tmp_path):
        mock_api.get("/markets/m1/export").mock(
            return_value=httpx.Response(
                409,
                json={"error": {
                    "code": "EXPORT_NOT_READY",
                    "message": "Export not ready (status=in_progress)",
                }},
            )
        )
        with pytest.raises(ExportNotReadyError) as ei:
            client.exports.download("m1", data_dir=str(tmp_path), progress=False)
        assert ei.value.export_status == "in_progress"
        assert ei.value.last_error is None

    def test_429_raises_rate_limit_with_retry_after(self, mock_api, tmp_path):
        # Use a no-retry client so the test doesn't sleep through 1+2 retries.
        client = MarketLens(api_key="mk_test_key", base_url=BASE_URL, max_retries=0)
        try:
            mock_api.get("/markets/m1/export").mock(
                return_value=httpx.Response(
                    429,
                    headers={"Retry-After": "60"},
                    json={"error": {"code": "RATE_LIMITED", "message": "Slow down"}},
                )
            )
            with pytest.raises(RateLimitError) as ei:
                client.exports.download("m1", data_dir=str(tmp_path), progress=False)
            assert ei.value.retry_after == 60
        finally:
            client.close()

    def test_skips_when_file_exists(self, mock_api, client, tmp_path):
        (tmp_path / "history-m1-compact.parquet").write_bytes(b"PRE-EXISTING")
        _market_404(mock_api)

        out = client.exports.download("m1", data_dir=str(tmp_path), progress=False)

        # Bytes untouched and no /export call was made.
        assert (out / "history-m1-compact.parquet").read_bytes() == b"PRE-EXISTING"
        export_calls = [
            c for c in mock_api.calls
            if c.request.url.path.endswith("/export")
        ]
        assert export_calls == []

    def test_presigned_fetch_does_not_send_authorization(self, mock_api, client, tmp_path):
        bucket_url = f"{BUCKET_BASE}/history/m1-compact.parquet"
        mock_api.get("/markets/m1/export").mock(
            return_value=httpx.Response(302, headers={"Location": bucket_url})
        )
        bucket_route = mock_api.get(bucket_url).mock(
            return_value=httpx.Response(200, content=b"OK")
        )
        _market_404(mock_api)

        client.exports.download("m1", data_dir=str(tmp_path), progress=False)

        bucket_calls = bucket_route.calls
        assert len(bucket_calls) == 1
        assert "authorization" not in {h.lower() for h in bucket_calls[0].request.headers.keys()}


class TestReferenceDownload:
    def test_applies_open_lookback(self, mock_api, client, tmp_path):
        captured = {}

        def _capture(request):
            captured["after"] = int(request.url.params["after"])
            captured["before"] = int(request.url.params["before"])
            captured["symbol"] = request.url.params["symbol"]
            return httpx.Response(200, content=b"PAR1" + b"x" * 64)

        mock_api.get("/reference/trades/export").mock(side_effect=_capture)
        open_time, close_time = 1779148800000, 1779148800000 + 300_000

        client.exports._ensure_reference(tmp_path, "BTC", open_time, close_time)

        # The window starts 60s before the first open so a price at/before the
        # opening edge is always present; the close edge is unchanged.
        assert captured["after"] == open_time - 60_000
        assert captured["before"] == close_time
        assert captured["symbol"] == "BTC"


# ── Per-series download ────────────────────────────────────────────


class TestSeriesDownload:
    def _manifest(self, ready_ids: list[str], pending: list[dict] = None,
                  failed: list[dict] = None, events: int = 0,
                  with_url: bool = True) -> dict:
        return {
            "ready": [
                {"market_id": mid,
                 "url": f"{BUCKET_BASE}/history/{mid}-compact.parquet" if with_url else "",
                 "events": 100}
                for mid in ready_ids
            ],
            "pending": pending or [],
            "failed": failed or [],
            "events_charged": events or 100 * len(ready_ids),
        }

    def test_subtype_is_sent_only_when_given(self, mock_api, client, tmp_path):
        route = mock_api.get("/series/nba-2026/export").mock(
            return_value=httpx.Response(200, json=self._manifest([])))
        for subtype in (None, "moneyline"):
            client.exports.download_series(
                "nba-2026", data_dir=str(tmp_path), dry_run=True, subtype=subtype,
            )
        first, second = (c.request.url.params for c in route.calls)
        assert "subtype" not in first and second.get("subtype") == "moneyline"

    def test_parses_json_and_downloads_ready(self, mock_api, client, tmp_path):
        manifest = self._manifest(
            ready_ids=["m1", "m2"],
            pending=[{"market_id": "m3", "status": "pending"}],
            failed=[{"market_id": "m4", "error": "boom"}],
            events=12345,
        )
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        mock_api.get(f"{BUCKET_BASE}/history/m1-compact.parquet").mock(
            return_value=httpx.Response(200, content=b"PAR1-m1")
        )
        mock_api.get(f"{BUCKET_BASE}/history/m2-compact.parquet").mock(
            return_value=httpx.Response(200, content=b"PAR1-m2")
        )
        _series_404(mock_api, "btc-daily")

        result = client.exports.download_series(
            "btc-daily", data_dir=str(tmp_path), progress=False,
        )

        assert isinstance(result, SeriesDownloadResult)
        assert sorted(result.ready) == ["m1", "m2"]
        assert len(result.pending) == 1 and result.pending[0].market_id == "m3"
        assert len(result.failed) == 1 and result.failed[0].market_id == "m4"
        assert result.events_charged == 12345
        # Old server payload with no rows_charged: falls back to the alias.
        assert result.rows_charged == 12345
        assert (tmp_path / "history-m1-compact.parquet").read_bytes() == b"PAR1-m1"
        assert (tmp_path / "history-m2-compact.parquet").read_bytes() == b"PAR1-m2"
        assert not list(tmp_path.glob("*.part"))

    def test_parses_rows_charged_and_rate_limited_rows(self, mock_api, client, tmp_path):
        manifest = self._manifest(ready_ids=["m1"], events=100)
        manifest["rows_charged"] = 40
        manifest["rate_limited"] = [{"market_id": "m9", "events": 70, "rows": 60}]
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        mock_api.get(f"{BUCKET_BASE}/history/m1-compact.parquet").mock(
            return_value=httpx.Response(200, content=b"PAR1-m1")
        )
        _series_404(mock_api, "btc-daily")

        with pytest.raises(IncompleteExportError) as exc:
            client.exports.download_series(
                "btc-daily", data_dir=str(tmp_path), progress=False,
            )
        result = exc.value.result
        assert result.rows_charged == 40
        assert result.events_charged == 100
        rl = result.rate_limited[0]
        assert (rl.market_id, rl.events, rl.rows) == ("m9", 70, 60)
        assert (exc.value.missing, exc.value.rows_needed) == (["m9"], 60)
        assert (tmp_path / "history-m1-compact.parquet").read_bytes() == b"PAR1-m1"
        assert (tmp_path / ".incomplete").read_text() == "m9\n"

    def test_wall_block_is_parsed_and_raised(self, mock_api, client, tmp_path):
        manifest = self._manifest(ready_ids=["m1"], events=100)
        manifest["rate_limited"] = [{"market_id": "m9", "events": 70, "rows": 60}]
        manifest["wall"] = {
            "reason": "daily_rows", "markets_withheld": 1, "rows_needed": 60,
            "resets_at": 1783728000000,
            "upgrade_url": "https://marketlens.trade/console/billing?checkout=pro",
        }
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        mock_api.get(f"{BUCKET_BASE}/history/m1-compact.parquet").mock(
            return_value=httpx.Response(200, content=b"PAR1-m1")
        )
        _series_404(mock_api, "btc-daily")

        with pytest.raises(IncompleteExportError) as exc:
            client.exports.download_series(
                "btc-daily", data_dir=str(tmp_path), progress=False,
            )
        assert exc.value.upgrade_url == "https://marketlens.trade/console/billing?checkout=pro"
        assert exc.value.resets_at == 1783728000000
        assert exc.value.result.wall.markets_withheld == 1
        assert "checkout=pro" in str(exc.value)

        quote = client.exports.download_series(
            "btc-daily", data_dir=str(tmp_path), progress=False, dry_run=True,
        )
        assert quote.wall.rows_needed == 60

    def test_wall_without_a_reset_does_not_mention_one(self, mock_api, client, tmp_path):
        url = "https://marketlens.trade/console/billing?checkout=archive"
        manifest = self._manifest(ready_ids=[], events=0)
        manifest["rate_limited"] = [{"market_id": "m9", "events": 70, "rows": 60}]
        manifest["wall"] = {
            "reason": "archive_rows", "markets_withheld": 1, "rows_needed": 60,
            "resets_at": None, "upgrade_url": url,
        }
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        _series_404(mock_api, "btc-daily")

        with pytest.raises(IncompleteExportError) as exc:
            client.exports.download_series(
                "btc-daily", data_dir=str(tmp_path), progress=False,
            )
        assert exc.value.resets_at is None
        assert str(exc.value).endswith(f"needs 60 data rows. Narrow the window or add rows at {url}.")

    def test_free_wall_carries_the_server_allowance_text(self, mock_api, client, tmp_path):
        text = (
            "This export needs 60 data rows; 10 of your 2,000,000 free rows are left."
            " Free rows do not reset.\nUpgrade to Pro for the full archive and"
            " 5,000,000,000 rows a month ($39/mo): https://marketlens.trade/console/billing?checkout=pro"
        )
        manifest = self._manifest(ready_ids=["m1"], events=100)
        manifest["rate_limited"] = [{"market_id": "m9", "events": 70, "rows": 60}]
        manifest["wall"] = {
            "reason": "free_rows", "markets_withheld": 1, "rows_needed": 60,
            "resets_at": None,
            "upgrade_url": "https://marketlens.trade/console/billing?checkout=pro",
            "message": text,
        }
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        mock_api.get(f"{BUCKET_BASE}/history/m1-compact.parquet").mock(
            return_value=httpx.Response(200, content=b"PAR1-m1")
        )
        _series_404(mock_api, "btc-daily")

        with pytest.raises(IncompleteExportError) as exc:
            client.exports.download_series(
                "btc-daily", data_dir=str(tmp_path), progress=False,
            )
        assert str(exc.value) == f"Series 'btc-daily': 1 markets not delivered (1 saved in {tmp_path}). {text}"
        assert "allowance reset" not in str(exc.value)
        assert exc.value.result.wall.message == text

    def test_result_is_pathlike(self, mock_api, client, tmp_path):
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=self._manifest([]))
        )
        _series_404(mock_api, "btc-daily")

        result = client.exports.download_series(
            "btc-daily", data_dir=str(tmp_path), progress=False,
        )
        assert os.fspath(result) == str(tmp_path)
        assert Path(result) == tmp_path

    def test_concurrency_downloads_all_ready(self, mock_api, client, tmp_path):
        ready = [f"m{i}" for i in range(4)]
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=self._manifest(ready))
        )
        for mid in ready:
            mock_api.get(f"{BUCKET_BASE}/history/{mid}-compact.parquet").mock(
                return_value=httpx.Response(200, content=f"PAR1-{mid}".encode())
            )
        _series_404(mock_api, "btc-daily")

        result = client.exports.download_series(
            "btc-daily", data_dir=str(tmp_path), progress=False, concurrency=4,
        )
        assert sorted(result.ready) == sorted(ready)
        for mid in ready:
            assert (tmp_path / f"history-{mid}-compact.parquet").exists()

    def test_skips_existing_files(self, mock_api, client, tmp_path):
        ready = ["m1", "m2"]
        (tmp_path / "history-m1-compact.parquet").write_bytes(b"OLD")
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=self._manifest(ready))
        )
        # Only m2 should be fetched. m1's bucket URL is deliberately NOT
        # registered — if the SDK tried to fetch it, respx would raise.
        m2_route = mock_api.get(f"{BUCKET_BASE}/history/m2-compact.parquet").mock(
            return_value=httpx.Response(200, content=b"PAR1-m2")
        )
        _series_404(mock_api, "btc-daily")

        result = client.exports.download_series(
            "btc-daily", data_dir=str(tmp_path), progress=False,
        )

        assert (tmp_path / "history-m1-compact.parquet").read_bytes() == b"OLD"
        assert (tmp_path / "history-m2-compact.parquet").read_bytes() == b"PAR1-m2"
        assert sorted(result.ready) == ["m1", "m2"]
        assert m2_route.call_count == 1

    def test_all_pending(self, mock_api, client, tmp_path):
        manifest = {
            "ready": [],
            "pending": [
                {"market_id": "m1", "status": "pending"},
                {"market_id": "m2", "status": "in_progress"},
            ],
            "failed": [],
            "events_charged": 0,
        }
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        _series_404(mock_api, "btc-daily")

        result = client.exports.download_series(
            "btc-daily", data_dir=str(tmp_path), progress=False,
        )
        assert result.ready == []
        assert len(result.pending) == 2
        assert result.events_charged == 0
        assert not list(tmp_path.glob("*.parquet"))

    def test_parses_rate_limited_bucket(self, mock_api, client, tmp_path):
        manifest = {
            "ready": [
                {"market_id": "m1",
                 "url": f"{BUCKET_BASE}/history/m1-compact.parquet",
                 "events": 100},
            ],
            "pending": [],
            "failed": [],
            "rate_limited": [
                {"market_id": "m9", "events": 500},
                {"market_id": "m10", "events": 250},
            ],
            "events_charged": 100,
        }
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        mock_api.get(f"{BUCKET_BASE}/history/m1-compact.parquet").mock(
            return_value=httpx.Response(200, content=b"PAR1-m1")
        )
        _series_404(mock_api, "btc-daily")

        with pytest.raises(IncompleteExportError) as exc:
            client.exports.download_series(
                "btc-daily", data_dir=str(tmp_path), progress=False,
            )
        result = exc.value.result

        assert result.ready == ["m1"]
        assert result.events_charged == 100
        assert [r.market_id for r in result.rate_limited] == ["m9", "m10"]
        assert isinstance(result.rate_limited[0], SeriesRateLimited)
        assert result.rate_limited[0].events == 500

    def test_missing_rate_limited_key_defaults_empty(self, mock_api, client, tmp_path):
        # Older API servers may not emit the ``rate_limited`` field at all;
        # the SDK should default it to an empty list.
        manifest = {
            "ready": [],
            "pending": [],
            "failed": [],
            "events_charged": 0,
        }
        mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        _series_404(mock_api, "btc-daily")

        result = client.exports.download_series(
            "btc-daily", data_dir=str(tmp_path), progress=False,
        )

        assert result.rate_limited == []

    def test_dry_run_downloads_nothing_and_creates_nothing(self, mock_api, client, tmp_path):
        # Dry-run manifests carry no URLs. No bucket route and no series-walk
        # route are registered, so any fetch or reference walk would make
        # respx raise; the data_dir must not be created either.
        manifest = {
            "ready": [
                {"market_id": "m1", "events": 100},
                {"market_id": "m2", "events": 250},
            ],
            "pending": [{"market_id": "m3", "status": "pending"}],
            "failed": [],
            "rate_limited": [{"market_id": "m9", "events": 500}],
            "events_charged": 350,
        }
        route = mock_api.get("/series/btc-daily/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )

        target = tmp_path / "quote-only"
        result = client.exports.download_series(
            "btc-daily", data_dir=str(target), progress=False, dry_run=True,
        )

        assert route.calls.last.request.url.params["dry_run"] == "true"
        assert result.ready == ["m1", "m2"]
        assert result.events_charged == 350
        assert [r.market_id for r in result.rate_limited] == ["m9"]
        assert not target.exists()

    def test_404_unknown_series(self, mock_api, client, tmp_path):
        mock_api.get("/series/unknown/export").mock(
            return_value=httpx.Response(
                404, json={"error": {"code": "SERIES_NOT_FOUND", "message": "x"}},
            )
        )
        with pytest.raises(NotFoundError):
            client.exports.download_series("unknown", data_dir=str(tmp_path), progress=False)

    def test_404_data_not_available(self, mock_api, client, tmp_path):
        mock_api.get("/series/empty-window/export").mock(
            return_value=httpx.Response(
                404, json={"error": {"code": "DATA_NOT_AVAILABLE", "message": "no markets"}},
            )
        )
        with pytest.raises(NotFoundError):
            client.exports.download_series(
                "empty-window",
                after="2026-04-12T00:00:00Z", before="2026-04-11T00:00:00Z",
                data_dir=str(tmp_path), progress=False,
            )


# ── Async mirrors ──────────────────────────────────────────────────


class TestAsyncExports:
    @pytest.fixture
    async def aclient(self):
        c = AsyncMarketLens(api_key="mk_test_key", base_url=BASE_URL)
        yield c
        await c.close()

    async def test_market_download_follows_302(self, mock_api, aclient, tmp_path):
        bucket_url = f"{BUCKET_BASE}/history/m1-compact.parquet"
        mock_api.get("/markets/m1/export").mock(
            return_value=httpx.Response(302, headers={"Location": bucket_url})
        )
        mock_api.get(bucket_url).mock(return_value=httpx.Response(200, content=b"PAR1"))
        _market_404(mock_api)

        out = await aclient.exports.download("m1", data_dir=str(tmp_path), progress=False)
        assert (out / "history-m1-compact.parquet").read_bytes() == b"PAR1"

    async def test_series_download_sends_subtype(self, mock_api, aclient, tmp_path):
        route = mock_api.get("/series/nba-2026/export").mock(return_value=httpx.Response(200, json={
            "ready": [], "pending": [], "failed": [], "events_charged": 0,
        }))
        await aclient.exports.download_series(
            "nba-2026", data_dir=str(tmp_path), dry_run=True, subtype="moneyline",
        )
        assert route.calls[0].request.url.params.get("subtype") == "moneyline"

    async def test_reference_download_applies_open_lookback(self, mock_api, aclient, tmp_path):
        captured = {}

        def _capture(request):
            captured["after"] = int(request.url.params["after"])
            captured["before"] = int(request.url.params["before"])
            return httpx.Response(200, content=b"PAR1" + b"x" * 64)

        mock_api.get("/reference/trades/export").mock(side_effect=_capture)
        open_time, close_time = 1779148800000, 1779148800000 + 300_000

        await aclient.exports._ensure_reference(tmp_path, "BTC", open_time, close_time)

        assert captured["after"] == open_time - 60_000
        assert captured["before"] == close_time

    async def test_market_download_409_raises_export_not_ready(self, mock_api, aclient, tmp_path):
        mock_api.get("/markets/m1/export").mock(
            return_value=httpx.Response(
                409,
                json={"error": {
                    "code": "EXPORT_NOT_READY",
                    "message": "Export not ready (status=failed): too many retries",
                }},
            )
        )
        with pytest.raises(ExportNotReadyError) as ei:
            await aclient.exports.download("m1", data_dir=str(tmp_path), progress=False)
        assert ei.value.export_status == "failed"
        assert ei.value.last_error == "too many retries"

    async def test_series_download_parses_json(self, mock_api, aclient, tmp_path):
        manifest = {
            "ready": [
                {"market_id": "m1",
                 "url": f"{BUCKET_BASE}/history/m1-compact.parquet",
                 "events": 100},
            ],
            "pending": [{"market_id": "m2", "status": "pending"}],
            "failed": [],
            "events_charged": 100,
        }
        mock_api.get("/series/s1/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        mock_api.get(f"{BUCKET_BASE}/history/m1-compact.parquet").mock(
            return_value=httpx.Response(200, content=b"PAR1-m1")
        )
        _series_404(mock_api, "s1")

        result = await aclient.exports.download_series(
            "s1", data_dir=str(tmp_path), progress=False,
        )
        assert result.ready == ["m1"]
        assert len(result.pending) == 1
        assert (tmp_path / "history-m1-compact.parquet").read_bytes() == b"PAR1-m1"

    async def test_series_download_dry_run(self, mock_api, aclient, tmp_path):
        manifest = {
            "ready": [{"market_id": "m1", "events": 100}],
            "pending": [],
            "failed": [],
            "events_charged": 100,
        }
        route = mock_api.get("/series/s1/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )

        target = tmp_path / "quote-only"
        result = await aclient.exports.download_series(
            "s1", data_dir=str(target), progress=False, dry_run=True,
        )

        assert route.calls.last.request.url.params["dry_run"] == "true"
        assert result.ready == ["m1"]
        assert result.events_charged == 100
        assert not target.exists()

    async def test_series_download_concurrency(self, mock_api, aclient, tmp_path):
        ready = [f"m{i}" for i in range(4)]
        manifest = {
            "ready": [
                {"market_id": mid,
                 "url": f"{BUCKET_BASE}/history/{mid}-compact.parquet",
                 "events": 100}
                for mid in ready
            ],
            "pending": [], "failed": [], "events_charged": 400,
        }
        mock_api.get("/series/s1/export").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        for mid in ready:
            mock_api.get(f"{BUCKET_BASE}/history/{mid}-compact.parquet").mock(
                return_value=httpx.Response(200, content=f"P-{mid}".encode())
            )
        _series_404(mock_api, "s1")

        result = await aclient.exports.download_series(
            "s1", data_dir=str(tmp_path), progress=False, concurrency=4,
        )
        assert sorted(result.ready) == sorted(ready)
        for mid in ready:
            assert (tmp_path / f"history-{mid}-compact.parquet").exists()


class TestIncompleteBacktestDownload:
    """The backtest autodownload must refuse a partial market set instead of
    silently backtesting whatever the row allowance let through."""

    def _result(self, limited, data_dir):
        return SeriesDownloadResult(data_dir=Path(data_dir), rate_limited=limited)

    def test_rate_limited_series_raises_and_marks_dir(self, tmp_path):
        from marketlens.resources.exports import _finish_series

        limited = [
            SeriesRateLimited(market_id="m-1", events=500, rows=400),
            SeriesRateLimited(market_id="m-2", events=300, rows=300),
        ]
        with pytest.raises(IncompleteExportError) as exc_info:
            _finish_series("btc-5m", tmp_path, self._result(limited, tmp_path))
        assert exc_info.value.missing == ["m-1", "m-2"]
        assert exc_info.value.rows_needed == 700
        assert exc_info.value.result.rate_limited == limited
        marker = tmp_path / ".incomplete"
        assert marker.read_text().splitlines() == ["m-1", "m-2"]

    def test_complete_series_clears_the_marker(self, tmp_path):
        from marketlens.resources.exports import _finish_series

        (tmp_path / ".incomplete").write_text("m-1\n")
        result = _finish_series("btc-5m", tmp_path, self._result([], tmp_path))
        assert result.rate_limited == [] and not (tmp_path / ".incomplete").exists()

    def test_engine_retries_download_for_marked_dir(self, tmp_path):
        from types import SimpleNamespace
        from marketlens.backtest import BacktestConfig, BacktestEngine, Strategy

        class _S(Strategy):
            pass

        calls: list = []
        client = SimpleNamespace(
            _ensure_exports_downloaded=lambda *a, **k: calls.append((a, k)),
        )
        engine = BacktestEngine(_S(), BacktestConfig(progress=False))
        (tmp_path / "history-m1.parquet").write_bytes(b"x")
        (tmp_path / "history-m2-compact.parquet").write_bytes(b"x")
        (tmp_path / ".outside-window").write_text('{"markets": ["m3"]}')
        m1, m2, m3, m4 = (SimpleNamespace(id=f"m{i}") for i in range(1, 5))

        def run(markets):
            engine._maybe_autodownload(
                client, "btc-5m", markets=markets, after=0, before=1, data_dir=str(tmp_path),
            )

        # Every market has a file (either variant) or is outside the window:
        # short-circuit, no download.
        run([m1, m2, m3])
        assert calls == []

        # A market with no file (a widened window): the download runs.
        run([m1, m2, m4])
        assert len(calls) == 1

        # Same dir marked incomplete: the download is retried.
        (tmp_path / ".incomplete").write_text("m-2\n")
        run([m1, m2, m3])
        assert len(calls) == 2
