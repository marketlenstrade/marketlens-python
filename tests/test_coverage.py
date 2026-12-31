"""Coverage-aware answers: DataNotAvailableError, coverage fields on Market
and OrderBook, series manifest coverage, and the backtest engine's
skip-and-report behaviour for markets that hold no replayable data."""
from __future__ import annotations

import httpx
import pytest

from conftest import SAMPLE_MARKET, SAMPLE_ORDERBOOK, SAMPLE_SERIES
from marketlens import MarketLens
from marketlens.backtest import Strategy
from marketlens.backtest import _engine as engine_mod
from marketlens.backtest._engine import _coverage_gap, _stream_window
from marketlens.backtest._results import BacktestResult
from marketlens.exceptions import DataNotAvailableError, HistoryWindowError, NotFoundError
from marketlens.types.market import Market
from marketlens.types.orderbook import OrderBook

T_OPEN, T_CLOSE = 1_776_218_400_000, 1_776_218_700_000

_DNA_BODY = {
    "error": {
        "code": "DATA_NOT_AVAILABLE",
        "message": "No order book at or before 5 for this market; the earliest book is at 9.",
        "status": 404,
        "requested_at": 5,
        "coverage": {"data_start": 9, "data_end": 99, "collection_tier": "streamed"},
    }
}


# ── errors and types ─────────────────────────────────────────────


def test_data_not_available_is_typed_and_still_a_not_found(mock_api, client):
    mock_api.get("/markets/abc-123/orderbook").mock(return_value=httpx.Response(404, json=_DNA_BODY))
    with pytest.raises(NotFoundError) as exc_info:
        client.orderbook.get("abc-123", at=5, nearest="before")
    err = exc_info.value
    assert isinstance(err, DataNotAvailableError)
    assert err.code == "DATA_NOT_AVAILABLE"
    assert err.requested_at == 5
    assert (err.data_start, err.data_end) == (9, 99)
    assert err.collection_tier == "streamed"
    assert err.details["coverage"]["data_start"] == 9
    sent = mock_api.calls[0].request.url.params
    assert sent.get("nearest") == "before" and sent.get("at") == "5"


def test_data_not_available_tolerates_a_bare_body(mock_api, client):
    mock_api.get("/markets/abc-123/orderbook").mock(
        return_value=httpx.Response(404, json={"error": {"code": "DATA_NOT_AVAILABLE", "message": "none"}})
    )
    with pytest.raises(DataNotAvailableError) as exc_info:
        client.orderbook.get("abc-123", at=5)
    err = exc_info.value
    assert err.data_start is None and err.data_end is None and err.collection_tier is None
    assert err.details == {}


def test_orderbook_carries_requested_at_and_nearest(mock_api, client):
    body = {**SAMPLE_ORDERBOOK, "requested_at": 1_699_999_000_000, "nearest": "after"}
    mock_api.get("/markets/abc-123/orderbook").mock(return_value=httpx.Response(200, json=body))
    book = client.orderbook.get("abc-123", at=1_699_999_000_000)
    assert book.nearest == "after"
    assert book.requested_at == 1_699_999_000_000
    assert book.as_of > book.requested_at
    # Older servers: fields default to None, nothing breaks.
    assert OrderBook.model_validate(SAMPLE_ORDERBOOK).nearest is None


def test_market_coverage_fields_default_none():
    m = Market.model_validate(SAMPLE_MARKET)
    assert m.data_start is None and m.data_end is None
    m = Market.model_validate({**SAMPLE_MARKET, "data_start": 1, "data_end": None})
    assert (m.data_start, m.data_end) == (1, None)


# ── series manifest coverage ─────────────────────────────────────


def test_empty_series_manifest_returns_a_result_with_coverage(mock_api, client, tmp_path):
    mock_api.get("/series/quiet/export").mock(return_value=httpx.Response(200, json={
        "ready": [], "pending": [], "failed": [], "rate_limited": [],
        "events_charged": 0, "rows_charged": 0,
        "coverage": {"data_start": 41, "data_end": None, "collection_tier": "mixed"},
    }))
    mock_api.get("/series/quiet").mock(return_value=httpx.Response(404, json={
        "error": {"code": "SERIES_NOT_FOUND", "message": "nope"}}))
    result = client.exports.download_series("quiet", after=60, before=200, data_dir=str(tmp_path), progress=False)
    assert result.ready == [] and result.pending == [] and result.rate_limited == []
    assert (result.coverage.data_start, result.coverage.data_end, result.coverage.collection_tier) == (41, None, "mixed")


def test_series_manifest_without_coverage_parses(mock_api, client, tmp_path):
    mock_api.get("/series/old/export").mock(return_value=httpx.Response(200, json={
        "ready": [], "pending": [], "failed": [], "events_charged": 0,
    }))
    result = client.exports.download_series("old", data_dir=str(tmp_path), progress=False, dry_run=True)
    assert result.coverage is None


# ── coverage gap rule ────────────────────────────────────────────


def _mk(**over):
    base = {**SAMPLE_MARKET, "id": "m", "status": "resolved", "open_time": T_OPEN, "close_time": T_CLOSE}
    base.update(over)
    return Market.model_validate(base)


def test_coverage_gap_rule():
    # Older server: never skip.
    assert _coverage_gap(_mk(), T_OPEN, T_CLOSE) is None
    # A market whose life misses the window is skipped before any request,
    # coverage fields or not (streaming would otherwise send before < after).
    assert _coverage_gap(_mk(), T_CLOSE + 1_000, T_CLOSE + 2_000) == "outside window"
    assert _coverage_gap(_mk(), T_OPEN - 2_000, T_OPEN - 1_000) == "outside window"
    # A collapsed life (close_time <= open_time) says nothing: never skipped
    # up front, and the streams fall back to the user window.
    from marketlens.backtest._engine import _effective_window
    collapsed = _mk(close_time=T_OPEN)
    assert _coverage_gap(collapsed, T_OPEN + 60_000, T_OPEN + 120_000) is None
    assert _effective_window(collapsed, T_OPEN + 60_000, T_OPEN + 120_000) == (T_OPEN + 60_000, T_OPEN + 120_000)
    assert _effective_window(_mk(), T_OPEN - 5, T_CLOSE + 5) == (T_OPEN, T_CLOSE)
    # Null start: no order book once resolved, unknown while open.
    assert _coverage_gap(_mk(data_start=None), T_OPEN, T_CLOSE) == "no order book"
    assert _coverage_gap(_mk(status="active", data_start=None), T_OPEN, T_CLOSE) is None
    # Coverage entirely after the window.
    assert _coverage_gap(_mk(data_start=T_CLOSE + 1, data_end=T_CLOSE + 9), T_OPEN, T_CLOSE) == "no coverage in window"
    # Coverage entirely before the window.
    assert _coverage_gap(_mk(data_start=T_OPEN - 9, data_end=T_OPEN - 1), T_OPEN, T_CLOSE) == "no coverage in window"
    # Starts inside the window: replayed as is, not reported (a late first
    # snapshot is the norm on prod, not a data gap).
    assert _coverage_gap(_mk(data_start=T_OPEN + 60_000, data_end=T_CLOSE + 5), T_OPEN, T_CLOSE) is None
    # Full coverage.
    assert _coverage_gap(_mk(data_start=T_OPEN - 5, data_end=T_CLOSE + 5), T_OPEN, T_CLOSE) is None
    # Full coverage, still open (end None).
    assert _coverage_gap(_mk(status="active", data_start=T_OPEN - 5, data_end=None), T_OPEN, T_CLOSE) is None
    # No user window: the market's own life is the window.
    assert _coverage_gap(_mk(data_start=T_CLOSE + 1, data_end=T_CLOSE + 9), None, None) == "no coverage in window"
    assert _coverage_gap(_mk(data_start=T_OPEN + 1, data_end=T_CLOSE), None, None) is None


# ── engine: skip and report ──────────────────────────────────────


class _Noop(Strategy):
    def on_book(self, ctx, market, book):
        pass


@pytest.fixture
def status_lines(monkeypatch):
    """Status lines go to stderr only when progress is on (the suite turns it
    off), so capture them at the source."""
    lines: list[str] = []
    monkeypatch.setattr(engine_mod, "_prep_status", lines.append)
    return lines


def _series_mocks(mock_api, markets, histories):
    rolling = {**SAMPLE_SERIES, "id": "s-1", "platform_series_id": "btc-up-or-down-5m",
               "is_rolling": True, "title": "BTC Up or Down 5m"}
    mock_api.get("/markets/btc-up-or-down-5m").mock(return_value=httpx.Response(404, json={
        "error": {"code": "MARKET_NOT_FOUND", "message": "Not found"}}))
    mock_api.get("/series/btc-up-or-down-5m").mock(return_value=httpx.Response(200, json=rolling))
    mock_api.get("/markets").mock(return_value=httpx.Response(200, json={
        "data": markets, "meta": {"cursor": None, "has_more": False}}))
    routes = {}
    for mid, events in histories.items():
        routes[mid] = mock_api.get(f"/markets/{mid}/orderbook/history").mock(
            return_value=httpx.Response(200, json={"data": events, "meta": {"cursor": None, "has_more": False}}))
    return routes


_SNAP = {
    "type": "snapshot", "t": T_OPEN + 10, "is_reseed": False,
    "bids": [{"price": "0.4500", "size": "100.0000"}],
    "asks": [{"price": "0.4700", "size": "100.0000"}],
}


def _m(mid, **over):
    return {**SAMPLE_MARKET, "id": mid, "status": "resolved", "series_id": "s-1",
            "series_title": "BTC Up or Down 5m",
            "winning_outcome": "Yes", "winning_outcome_index": 0,
            "open_time": T_OPEN, "close_time": T_CLOSE, "resolved_at": T_CLOSE, **over}


def test_uncovered_market_is_skipped_and_listed(mock_api, client, status_lines):
    covered = _m("m-ok", data_start=T_OPEN - 5, data_end=T_CLOSE + 5)
    # Coverage entirely after this market's window portion: positive evidence.
    gone = _m("m-gone", data_start=T_CLOSE + 60_000, data_end=T_CLOSE + 90_000)
    # Fields left out (older server): must NOT be skipped up front; its stream decides.
    unstamped = _m("m-unstamped")
    # Null on a resolved market: no order book. No history route either.
    bookless = _m("m-bookless", data_start=None, data_end=None)
    late = _m("m-late", open_time=T_CLOSE, close_time=T_CLOSE + 300_000, resolved_at=T_CLOSE + 300_000,
              data_start=T_CLOSE + 120_000, data_end=T_CLOSE + 300_000)
    # No history route for m-gone: fetching it would be an unmocked request,
    # which respx rejects, so the skip is proven by the run passing.
    routes = _series_mocks(mock_api, [covered, gone, unstamped, bookless, late], {
        "m-ok": [_SNAP],
        "m-unstamped": [],
        "m-late": [{**_SNAP, "t": T_CLOSE + 120_000}],
    })

    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE + 300_000,
                             initial_cash=1000, progress=False)

    reasons = {sk.market_id: sk.reason for sk in result.skipped}
    assert reasons == {"m-gone": "no coverage in window", "m-unstamped": "no events in window",
                       "m-bookless": "no order book"}
    assert result.markets_skipped == 3
    assert result.summary()["markets_skipped"] == 3
    # The unstamped market was fetched, the late-starting one replayed as is.
    assert routes["m-unstamped"].call_count == 1
    # The route's after is exclusive; an event at the market's first ms is kept, as offline.
    assert routes["m-ok"].calls[0].request.url.params["after"] == str(T_OPEN - 1)
    assert routes["m-late"].call_count == 1
    gone_row = next(sk for sk in result.skipped if sk.market_id == "m-gone")
    assert gone_row.open_time == T_OPEN and gone_row.data_start == T_CLOSE + 60_000
    assert "Skipped 3 of 5 markets for 'BTC Up or Down 5m': no coverage in window (1), no order book (1), no events in window (1)" in status_lines
    assert not any("partially" in l for l in status_lines)


def _window_403(window_start):
    return httpx.Response(403, json={"error": {
        "code": "HISTORY_WINDOW_EXCEEDED", "message": "Free accounts read the last 7 days", "status": 403,
        "window_start": window_start, "window_end": window_start + 7 * 86_400_000, "requested": window_start - 1,
        "upgrade_url": "https://up"}})


def test_series_skips_markets_before_the_free_window_without_asking_again(mock_api, client, status_lines):
    """A series run with no dates: the first old market's 403 teaches the
    window, the one already prefetched is skipped on its own 403, every later
    old market is skipped without a request, and the rest replays."""
    step = 300_000
    w = T_OPEN + 3 * step + 1  # every old market ends before the window
    olds = [_m(f"m-old{i}", open_time=T_OPEN + i * step, close_time=T_OPEN + (i + 1) * step,
               resolved_at=T_OPEN + (i + 1) * step, data_start=T_OPEN + i * step,
               data_end=T_OPEN + (i + 1) * step) for i in range(3)]
    new = _m("m-new", open_time=w, close_time=w + step, resolved_at=w + step, data_start=w, data_end=w + step)
    mock_api.get("/markets/btc-up-or-down-5m").mock(return_value=httpx.Response(404, json={
        "error": {"code": "MARKET_NOT_FOUND", "message": "Not found"}}))
    mock_api.get("/series/btc-up-or-down-5m").mock(return_value=httpx.Response(200, json={
        **SAMPLE_SERIES, "id": "s-1", "platform_series_id": "btc-up-or-down-5m",
        "is_rolling": True, "title": "BTC Up or Down 5m"}))
    mock_api.get("/series/s-1/markets").mock(return_value=httpx.Response(200, json={
        "data": [*olds, new], "meta": {"cursor": None, "has_more": False}}))
    for mid in ("m-old0", "m-old1"):
        mock_api.get(f"/markets/{mid}/orderbook/history").mock(return_value=_window_403(w))
    replayed = mock_api.get("/markets/m-new/orderbook/history").mock(return_value=httpx.Response(200, json={
        "data": [{**_SNAP, "t": w + 10}], "meta": {"cursor": None, "has_more": False}}))

    result = client.backtest(_Noop(), "btc-up-or-down-5m", initial_cash=1000, progress=False)

    assert {sk.market_id: sk.reason for sk in result.skipped} == {
        f"m-old{i}": "outside the free 7 day window" for i in range(3)}
    assert replayed.call_count == 1
    assert status_lines[-1] == (
        "Skipped 3 of 4 markets for 'BTC Up or Down 5m': outside the free 7 day window, full archive: https://up")


def test_a_named_market_before_the_free_window_raises_the_wall(mock_api, client):
    old = _m("m-old", data_start=T_OPEN, data_end=T_CLOSE)
    mock_api.get("/markets/m-old").mock(return_value=httpx.Response(200, json=old))
    mock_api.get("/markets/m-old/orderbook/history").mock(return_value=_window_403(T_CLOSE + 1))
    with pytest.raises(HistoryWindowError) as exc_info:
        client.backtest(_Noop(), "m-old", initial_cash=1000, progress=False)
    assert exc_info.value.window_start == T_CLOSE + 1


def test_pending_export_mid_series_is_skipped_not_fatal(mock_api, client):
    """Streaming used to abort the whole run on the first 409; data_dir mode
    already skipped and reported such markets. Both now agree."""
    ok = _m("m-ok", data_start=T_OPEN - 5, data_end=T_CLOSE + 5)
    building = _m("m-building", open_time=T_CLOSE, close_time=T_CLOSE + 300_000,
                  resolved_at=T_CLOSE + 300_000, data_start=T_CLOSE + 5, data_end=None)
    routes = _series_mocks(mock_api, [ok, building], {"m-ok": [_SNAP]})
    mock_api.get("/markets/m-building/orderbook/history").mock(return_value=httpx.Response(409, json={
        "error": {"code": "EXPORT_NOT_READY", "message": "Export not ready (status=pending)"}}))
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE + 300_000,
                             initial_cash=1000, progress=False)
    assert [(sk.market_id, sk.reason) for sk in result.skipped] == [("m-building", "export pending")]
    assert routes["m-ok"].call_count == 1


def test_event_walk_skips_a_strike_whose_history_is_not_built(mock_api, client):
    _event_series_mocks(mock_api, {"e-1": [_m("m-ok"), _m("m-open", status="active")]})
    mock_api.get("/markets/m-ok/orderbook/history").mock(return_value=httpx.Response(200, json={
        "data": [_SNAP], "meta": {"cursor": None, "has_more": False}}))
    mock_api.get("/markets/m-open/orderbook/history").mock(return_value=httpx.Response(409, json={
        "error": {"code": "EXPORT_NOT_READY", "message": "Export not ready (status=pending)"}}))
    walk = client.orderbook.walk("btc-multi-strikes-weekly", after=T_OPEN, before=T_CLOSE)
    assert [m.id for m, _ in walk] == ["m-ok"]


def test_store_stall_mid_series_is_skipped_not_fatal(mock_api, client, monkeypatch):
    """A 503 from the history store on one market (after the transport's own
    retries) skips that market like a pending export, instead of aborting a
    run that may be many markets deep."""
    import marketlens._base as base
    monkeypatch.setattr(base.time, "sleep", lambda _s: None)
    ok = _m("m-ok", data_start=T_OPEN - 5, data_end=T_CLOSE + 5)
    stalled = _m("m-stalled", open_time=T_CLOSE, close_time=T_CLOSE + 300_000,
                 resolved_at=T_CLOSE + 300_000, data_start=T_CLOSE + 5, data_end=T_CLOSE + 300_000)
    routes = _series_mocks(mock_api, [ok, stalled], {"m-ok": [_SNAP]})
    stalled_route = mock_api.get("/markets/m-stalled/orderbook/history").mock(return_value=httpx.Response(
        503, json={"error": {"code": "STORE_UNAVAILABLE", "message": "The history store did not respond in time."}},
        headers={"Retry-After": "5"}))
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE + 300_000,
                             initial_cash=1000, progress=False)
    assert [(sk.market_id, sk.reason) for sk in result.skipped] == [("m-stalled", "history store unavailable")]
    assert routes["m-ok"].call_count == 1
    assert stalled_route.call_count == 1 + client._http.max_retries


def test_old_server_payload_skips_nothing(mock_api, client):
    m1 = _m("m-1")  # no coverage fields at all
    routes = _series_mocks(mock_api, [m1], {"m-1": [_SNAP]})
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE,
                             initial_cash=1000, progress=False)
    assert result.skipped == [] and result.markets_skipped == 0
    assert "markets_skipped" not in result.summary()
    assert routes["m-1"].call_count == 1


def test_stream_with_no_events_is_reported(mock_api, client):
    m1 = _m("m-1", data_start=T_OPEN - 5, data_end=T_CLOSE + 5)
    _series_mocks(mock_api, [m1], {"m-1": []})
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE,
                             initial_cash=1000, progress=False)
    assert [(sk.market_id, sk.reason) for sk in result.skipped] == [("m-1", "no events in window")]
    assert result.markets_skipped == 1


def test_empty_manifest_finishes_with_zero_markets_and_a_hint(mock_api, client, tmp_path, status_lines):
    _series_mocks(mock_api, [], {})
    mock_api.get("/series/btc-up-or-down-5m/export").mock(return_value=httpx.Response(200, json={
        "ready": [], "pending": [], "failed": [], "rate_limited": [],
        "events_charged": 0, "rows_charged": 0,
        "coverage": {"data_start": T_OPEN - 7_200_000, "data_end": None, "collection_tier": "streamed"},
    }))
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE,
                             initial_cash=1000, data_dir=str(tmp_path / "d"), progress=False)
    assert result.total_trades == 0 and result.skipped == []
    hint = next(l for l in status_lines if l.startswith("No markets for 'btc-up-or-down-5m'"))
    assert "its data runs" in hint and "still open" in hint
    # The result carries the span too, so a caller can tell an empty window apart.
    assert result.coverage == {"btc-up-or-down-5m": {"kind": "series", "data_start": T_OPEN - 7_200_000, "data_end": None, "collection_tier": "streamed"}}
    assert "coverage" in result.summary()


def test_reused_data_dir_empty_window_carries_coverage(mock_api, client, tmp_path, status_lines):
    """A data_dir that already holds files skips the download, so the span
    comes from a dry-run manifest, as in streaming mode; one line, once."""
    _series_mocks(mock_api, [], {})
    manifest = mock_api.get("/series/btc-up-or-down-5m/export").mock(return_value=httpx.Response(200, json={
        "ready": [], "pending": [], "failed": [], "rate_limited": [], "events_charged": 0, "rows_charged": 0,
        "coverage": {"data_start": T_OPEN - 7_200_000, "data_end": None, "collection_tier": "streamed"},
    }))
    d = tmp_path / "d"
    d.mkdir()
    (d / "history-m-0.parquet").write_bytes(b"")
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE,
                             initial_cash=1000, data_dir=str(d), progress=False)
    assert manifest.call_count == 1
    assert manifest.calls[0].request.url.params.get("dry_run") == "true"
    assert result.coverage == {"btc-up-or-down-5m": {"kind": "series", "data_start": T_OPEN - 7_200_000, "data_end": None, "collection_tier": "streamed"}}
    assert sum(1 for l in status_lines if l.startswith("No markets for 'btc-up-or-down-5m'")) == 1


def test_streaming_empty_window_carries_coverage_from_a_dry_run_manifest(mock_api, client, status_lines):
    """Streaming has no download, so an empty series.walk asks the manifest
    (dry run, nothing billed) for the series' data span."""
    _series_mocks(mock_api, [], {})
    manifest = mock_api.get("/series/btc-up-or-down-5m/export").mock(return_value=httpx.Response(200, json={
        "ready": [], "pending": [], "failed": [], "rate_limited": [], "events_charged": 0, "rows_charged": 0,
        "coverage": {"data_start": T_OPEN - 86_400_000, "data_end": None, "collection_tier": "mixed"},
    }))
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE, initial_cash=1000, progress=False)
    assert manifest.call_count == 1
    assert manifest.calls[0].request.url.params.get("dry_run") == "true"
    assert result.coverage == {"btc-up-or-down-5m": {"kind": "series", "data_start": T_OPEN - 86_400_000, "data_end": None, "collection_tier": "mixed"}}
    assert any(l.startswith("No markets for 'btc-up-or-down-5m'") for l in status_lines)


def test_pending_export_lands_in_skipped(mock_api, client, tmp_path):
    m1 = _m("m-1", data_start=T_OPEN - 5, data_end=T_CLOSE + 5)
    _series_mocks(mock_api, [m1], {})
    mock_api.get("/markets/btc-up-or-down-5m/export").mock(return_value=httpx.Response(404, json={
        "error": {"code": "MARKET_NOT_FOUND", "message": "Not found"}}))
    mock_api.get("/series/btc-up-or-down-5m/export").mock(return_value=httpx.Response(200, json={
        "ready": [], "pending": [{"market_id": "m-1", "status": "pending"}], "failed": [],
        "rate_limited": [], "events_charged": 0, "rows_charged": 0,
    }))
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE,
                             initial_cash=1000, data_dir=str(tmp_path / "d"), progress=False)
    assert [(sk.market_id, sk.reason) for sk in result.skipped] == [("m-1", "export pending")]


def test_markets_outside_the_free_window_are_skipped_with_that_reason(mock_api, client, tmp_path, status_lines):
    m1 = _m("m-1", data_start=T_OPEN - 5, data_end=T_CLOSE + 5)
    _series_mocks(mock_api, [m1], {})
    mock_api.get("/markets/btc-up-or-down-5m/export").mock(return_value=httpx.Response(404, json={
        "error": {"code": "MARKET_NOT_FOUND", "message": "Not found"}}))
    mock_api.get("/series/btc-up-or-down-5m/export").mock(return_value=httpx.Response(200, json={
        "ready": [], "pending": [], "failed": [], "rate_limited": [], "outside_window": ["m-1"],
        "upgrade_url": "https://up", "events_charged": 0, "rows_charged": 0,
    }))
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE,
                             initial_cash=1000, data_dir=str(tmp_path / "d"), progress=False)
    assert [(sk.market_id, sk.reason) for sk in result.skipped] == [("m-1", "outside the free 7 day window")]
    assert ("Skipped 1 of 1 markets for 'BTC Up or Down 5m': outside the free 7 day window, full archive: https://up"
            in status_lines)
    assert not any(l.startswith("No markets for") for l in status_lines)


def test_skipped_survives_save_and_load(mock_api, client, tmp_path):
    gone = _m("m-gone", data_start=T_CLOSE + 60_000, data_end=T_CLOSE + 90_000)
    _series_mocks(mock_api, [gone], {})
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE,
                             initial_cash=1000, progress=False)
    path = result.save(tmp_path / "run")
    loaded = BacktestResult.load(path)
    assert [(sk.market_id, sk.reason) for sk in loaded.skipped] == [("m-gone", "no coverage in window")]
    assert loaded.markets_skipped == 1


# ── MCP ──────────────────────────────────────────────────────────


def test_mcp_error_dict_carries_coverage_and_hint(mock_api, client):
    pytest.importorskip("mcp")
    import marketlens.mcp.server as srvmod

    mock_api.get("/markets/abc-123/orderbook").mock(return_value=httpx.Response(404, json=_DNA_BODY))
    srvmod._client = client
    try:
        srv = srvmod.build_server()
        out = srv._tool_manager.get_tool("get_orderbook").fn(market_id="abc-123", at=5)
    finally:
        srvmod._client = None
    assert out["error"] == "DataNotAvailableError"
    assert out["coverage"]["data_start"] == 9
    assert "9" in out["hint"]


def test_mcp_hint_for_a_market_with_no_book():
    pytest.importorskip("mcp")
    from marketlens.exceptions import HistoryWindowError
    from marketlens.mcp import _runner

    none = DataNotAvailableError(404, "DATA_NOT_AVAILABLE", "x", {"requested_at": 5, "coverage": {"data_start": None}})
    assert "get_trades" in _runner._error_payload(none)["hint"]
    wall = HistoryWindowError(403, "HISTORY_WINDOW_EXCEEDED", "x", {"window_start": 5})
    assert "hint" not in _runner._error_payload(wall)


def test_mcp_book_view_notes_a_forward_book():
    from marketlens.mcp import _format as fmt

    book = OrderBook.model_validate({**SAMPLE_ORDERBOOK, "requested_at": 1, "nearest": "after"})
    view = fmt.book_view(book, depth=2)
    assert view["nearest"] == "after" and view["requested_at"] == 1
    assert "book at data_start" in view["note"]
    plain = fmt.book_view(OrderBook.model_validate(SAMPLE_ORDERBOOK), depth=2)
    assert "note" not in plain and plain["nearest"] is None


# ── empty-data reporting: once per series target, once per direct market ──


def _event_series_mocks(mock_api, markets_by_event: dict, end_date: int = T_CLOSE):
    """A structured series whose events resolve to the given markets.
    Returns the /markets list route."""
    structured = {**SAMPLE_SERIES, "id": "s-strk", "platform_series_id": "btc-multi-strikes-weekly",
                  "is_rolling": False, "title": "BTC Strikes", "structured_type": "survival"}
    mock_api.get("/markets/btc-multi-strikes-weekly").mock(return_value=httpx.Response(404, json={
        "error": {"code": "MARKET_NOT_FOUND", "message": "Not found"}}))
    mock_api.get("/series/btc-multi-strikes-weekly").mock(return_value=httpx.Response(200, json=structured))
    events = [{"id": eid, "platform": "polymarket", "platform_event_id": eid, "title": eid, "category": "Crypto",
               "series_id": "s-strk", "series_title": "BTC Strikes", "series_recurrence": "weekly",
               "market_count": len(ms), "start_date": T_OPEN, "end_date": end_date,
               "created_at": T_OPEN, "updated_at": T_OPEN} for eid, ms in markets_by_event.items()]
    markets_route = mock_api.get("/markets").mock(return_value=httpx.Response(200, json={
        "data": [{**m, "event_id": eid} for eid, ms in markets_by_event.items() for m in ms],
        "meta": {"cursor": None, "has_more": False}}))
    for evt, ms in zip(events, markets_by_event.values()):
        mock_api.get(f"/events/{evt['id']}").mock(return_value=httpx.Response(200, json=evt))
        mock_api.get(f"/events/{evt['id']}/markets").mock(return_value=httpx.Response(200, json={
            "data": ms, "meta": {"cursor": None, "has_more": False}}))
    return markets_route


def test_single_market_outside_window_reports_once_by_name(mock_api, client, status_lines):
    m = _m("m-1", data_start=T_OPEN - 5, data_end=T_CLOSE + 5, collection_tier="streamed")
    mock_api.get("/markets/m-1").mock(return_value=httpx.Response(200, json=m))
    result = client.backtest(_Noop(), "m-1", after=T_CLOSE + 1_000, before=T_CLOSE + 2_000, initial_cash=1000, progress=False)
    lines = [l for l in status_lines if l.startswith("Market '")]
    # data runs past the window's start, but the market closed before it: the line names the close
    assert len(lines) == 1 and "(m-1)" in lines[0] and "closed " in lines[0] and "before the window" in lines[0]
    assert "its data runs" not in lines[0]
    assert not any(l.startswith("Skipping") for l in status_lines)
    assert result.coverage == {"m-1": {"kind": "market", "data_start": T_OPEN - 5, "data_end": T_CLOSE + 5, "collection_tier": "streamed"}}


def test_list_of_markets_reports_once_per_market_even_in_one_series(mock_api, client, status_lines):
    ids = ["m-a", "m-b", "m-c"]
    for mid in ids:
        mock_api.get(f"/markets/{mid}").mock(return_value=httpx.Response(200, json=_m(mid, data_start=T_OPEN - 5, data_end=T_CLOSE + 5)))
        mock_api.get(f"/markets/{mid}/orderbook/history").mock(return_value=httpx.Response(200, json={
            "data": [], "meta": {"cursor": None, "has_more": False}}))
    result = client.backtest(_Noop(), ids, after=T_OPEN, before=T_CLOSE, initial_cash=1000, progress=False)
    lines = [l for l in status_lines if l.startswith("Market '")]
    assert len(lines) == 3 and all("no events in window" in l for l in lines)
    assert sorted(sk.market_id for sk in result.skipped) == ids
    assert not any(l.startswith("'BTC Up or Down 5m'") for l in status_lines)


def test_series_run_groups_stream_time_skips_into_one_line(mock_api, client, status_lines):
    ok = _m("m-ok", data_start=T_OPEN - 5, data_end=T_CLOSE + 5)
    quiet = [_m(f"m-q{i}", data_start=T_OPEN - 5, data_end=T_CLOSE + 5) for i in range(3)]
    _series_mocks(mock_api, [ok, *quiet], {"m-ok": [_SNAP], **{q["id"]: [] for q in quiet}})
    result = client.backtest(_Noop(), "btc-up-or-down-5m", after=T_OPEN, before=T_CLOSE, initial_cash=1000, progress=False)
    grouped = [l for l in status_lines if l.startswith("Skipped ")]
    assert grouped == ["Skipped 3 of 4 markets for 'BTC Up or Down 5m': no events in window"]
    assert not any(l.startswith("Market '") for l in status_lines)
    assert result.markets_skipped == 3


def test_structured_series_with_no_markets_reports_once_with_its_span(mock_api, client, status_lines):
    _event_series_mocks(mock_api, {})
    mock_api.get("/series/btc-multi-strikes-weekly/export").mock(return_value=httpx.Response(200, json={
        "ready": [], "pending": [], "failed": [], "rate_limited": [], "events_charged": 0, "rows_charged": 0,
        "coverage": {"data_start": T_OPEN - 86_400_000, "data_end": T_CLOSE, "collection_tier": "streamed"},
    }))
    result = client.backtest(_Noop(), "btc-multi-strikes-weekly", after=T_OPEN, before=T_CLOSE, initial_cash=1000, progress=False)
    lines = [l for l in status_lines if l.startswith("No markets for 'btc-multi-strikes-weekly'")]
    assert len(lines) == 1 and "its data runs" in lines[0]
    assert result.coverage["btc-multi-strikes-weekly"]["data_start"] == T_OPEN - 86_400_000


def _event_ended_before_window(mock_api):
    """One event whose listed end is before the window while its market
    closes inside it (weather trades past the event's listed end)."""
    markets_route = _event_series_mocks(
        mock_api, {"e-1": [_m("m-1", data_start=T_OPEN - 5, data_end=T_CLOSE + 5)]}, end_date=T_OPEN - 1)
    history = mock_api.get("/markets/m-1/orderbook/history").mock(return_value=httpx.Response(200, json={
        "data": [_SNAP], "meta": {"cursor": None, "has_more": False}}))
    return markets_route, history


def test_structured_selects_markets_by_their_own_life(mock_api, client):
    markets_route, history = _event_ended_before_window(mock_api)
    walk = client.orderbook.walk("btc-multi-strikes-weekly", after=T_OPEN, before=T_CLOSE)
    assert [m.id for m, _ in walk] == ["m-1"]
    result = client.backtest(_Noop(), "btc-multi-strikes-weekly", after=T_OPEN, before=T_CLOSE, initial_cash=1000, progress=False)
    assert history.call_count == 2 and result.skipped == []
    params = markets_route.calls.last.request.url.params
    assert params["series_id"] == "s-strk"
    # bounds included, unlike the rolling walk: books can sit at the listed close
    assert params["close_after"] == str(T_OPEN) and params["open_before"] == str(T_CLOSE)
    # events are never enumerated by date
    assert not [c for c in mock_api.calls if c.request.url.path.endswith("/events")]


def test_structured_walk_keeps_a_market_closing_at_the_window_start(mock_api, client):
    markets_route = _event_series_mocks(mock_api, {"e-1": [_m("m-1")]})
    mock_api.get("/markets/m-1/orderbook/history").mock(return_value=httpx.Response(200, json={
        "data": [{**_SNAP, "t": T_CLOSE + 10}], "meta": {"cursor": None, "has_more": False}}))
    walk = client.orderbook.walk("btc-multi-strikes-weekly", after=T_CLOSE, before=T_CLOSE + 60_000)
    assert [m.id for m, _ in walk] == ["m-1"]
    assert markets_route.calls.last.request.url.params["close_after"] == str(T_CLOSE)


async def test_async_structured_selects_markets_by_their_own_life(mock_api):
    from marketlens import AsyncMarketLens
    from conftest import BASE_URL
    _, history = _event_ended_before_window(mock_api)
    c = AsyncMarketLens(api_key="mk_test_key", base_url=BASE_URL)
    try:
        walk = await c.orderbook.walk("btc-multi-strikes-weekly", after=T_OPEN, before=T_CLOSE)
        assert [m.id async for m, _ in walk] == ["m-1"]
        result = await c.backtest(_Noop(), "btc-multi-strikes-weekly", after=T_OPEN, before=T_CLOSE, initial_cash=1000, progress=False)
    finally:
        await c.close()
    assert history.call_count == 2 and result.skipped == []


def test_multi_strategy_run_announces_once(mock_api, client, status_lines):
    _series_mocks(mock_api, [], {})
    mock_api.get("/series/btc-up-or-down-5m/export").mock(return_value=httpx.Response(200, json={
        "ready": [], "pending": [], "failed": [], "rate_limited": [], "events_charged": 0, "rows_charged": 0,
        "coverage": {"data_start": T_OPEN - 86_400_000, "data_end": None, "collection_tier": "streamed"},
    }))
    client.backtest([_Noop(), _Noop()], "btc-up-or-down-5m", labels=["a", "b"], after=T_OPEN, before=T_CLOSE, initial_cash=1000, progress=False)
    assert sum(1 for l in status_lines if l.startswith("No markets for 'btc-up-or-down-5m'")) == 1


async def test_async_engine_reports_the_same_way(mock_api, status_lines):
    from marketlens import AsyncMarketLens
    from conftest import BASE_URL
    ok = _m("m-ok", data_start=T_OPEN - 5, data_end=T_CLOSE + 5)
    quiet = [_m(f"m-q{i}", data_start=T_OPEN - 5, data_end=T_CLOSE + 5) for i in range(2)]
    _series_mocks(mock_api, [ok, *quiet], {"m-ok": [_SNAP], **{q["id"]: [] for q in quiet}})
    mock_api.get("/markets/m-solo").mock(return_value=httpx.Response(200, json=_m("m-solo", series_id="s-9", series_title="Other", data_start=T_OPEN - 5, data_end=T_CLOSE + 5)))
    mock_api.get("/markets/m-solo/orderbook/history").mock(return_value=httpx.Response(200, json={
        "data": [], "meta": {"cursor": None, "has_more": False}}))
    c = AsyncMarketLens(api_key="mk_test_key", base_url=BASE_URL)
    try:
        result = await c.backtest(_Noop(), ["btc-up-or-down-5m", "m-solo"], after=T_OPEN, before=T_CLOSE, initial_cash=1000, progress=False)
    finally:
        await c.close()
    assert [l for l in status_lines if l.startswith("Skipped ")] == [
        "Skipped 2 of 3 markets for 'BTC Up or Down 5m': no events in window"]
    assert len([l for l in status_lines if l.startswith("Market '") and "(m-solo)" in l]) == 1
    assert result.markets_skipped == 3


def test_streams_stop_at_data_end_in_both_modes(mock_api, client, tmp_path):
    """A padded close_time no longer feeds the settled tail: the streaming
    request and the offline replay both end at data_end."""
    early_end = T_OPEN + 120_000
    m = _m("m-1", data_start=T_OPEN, data_end=early_end, close_time=T_CLOSE + 8 * 3_600_000)
    mock_api.get("/markets/m-1").mock(return_value=httpx.Response(200, json=m))
    route = mock_api.get("/markets/m-1/orderbook/history").mock(return_value=httpx.Response(200, json={
        "data": [_SNAP, {**_SNAP, "t": early_end + 5_000}], "meta": {"cursor": None, "has_more": False}}))
    seen: list[int] = []

    class Rec(Strategy):
        def on_book(self, ctx, market, book):
            seen.append(book.as_of)

    client.backtest(Rec(), "m-1", after=T_OPEN, before=T_CLOSE + 8 * 3_600_000, initial_cash=1000, progress=False)
    assert int(route.calls[0].request.url.params["before"]) == early_end
    assert seen and max(seen) < early_end


def test_every_target_carries_its_span(mock_api, client, status_lines):
    """A series that replayed carries the span of its markets; a direct
    market target carries its own; the empty-window entry is unchanged."""
    ms = [_m("m-a", data_start=T_OPEN, data_end=T_CLOSE + 5, collection_tier="streamed"),
          _m("m-b", data_start=T_OPEN + 60_000, data_end=T_CLOSE + 9, collection_tier="polled")]
    _series_mocks(mock_api, ms, {"m-a": [_SNAP], "m-b": [{**_SNAP, "t": T_OPEN + 70_000}]})
    mock_api.get("/markets/m-solo").mock(return_value=httpx.Response(200, json=_m(
        "m-solo", series_id="s-9", series_title="Other", data_start=T_OPEN - 5, data_end=None, collection_tier="streamed")))
    mock_api.get("/markets/m-solo/orderbook/history").mock(return_value=httpx.Response(200, json={
        "data": [_SNAP], "meta": {"cursor": None, "has_more": False}}))
    result = client.backtest(_Noop(), ["btc-up-or-down-5m", "m-solo"], after=T_OPEN, before=T_CLOSE, initial_cash=1000, progress=False)
    assert result.coverage == {
        "btc-up-or-down-5m": {"kind": "series", "data_start": T_OPEN, "data_end": T_CLOSE + 9, "collection_tier": "mixed"},
        "m-solo": {"kind": "market", "data_start": T_OPEN - 5, "data_end": None, "collection_tier": "streamed"},
    }
    assert "coverage" in result.summary()


def test_replay_ends_at_the_platform_resolution():
    """data_end is the last non-empty snapshot: trades between it and the close
    replay, and rows after an early resolution do not."""
    late = _mk(data_start=T_OPEN, data_end=T_CLOSE - 30_000, platform_resolved_at=T_CLOSE + 20_000)
    assert _stream_window(late, None, None) == (T_OPEN, T_CLOSE)
    early = _mk(data_start=T_OPEN, data_end=T_CLOSE - 90_000, platform_resolved_at=T_CLOSE - 60_000)
    assert _stream_window(early, None, None) == (T_OPEN, T_CLOSE - 60_000)
    # A window that starts after data_end but before the resolution has trades.
    assert _coverage_gap(late, T_CLOSE - 20_000, None) is None
    assert _coverage_gap(early, T_CLOSE - 50_000, None) == "no coverage in window"
    unknown = _mk(data_start=T_OPEN, data_end=T_CLOSE - 30_000, platform_resolved_at=None)
    assert _stream_window(unknown, None, None) == (T_OPEN, T_CLOSE - 30_000)


def test_older_markets_take_one_line_however_many_series(mock_api, client, status_lines):
    page = lambda rows: httpx.Response(200, json={"data": rows, "meta": {"cursor": None, "has_more": False}})
    slugs = [f"coin-{i}" for i in range(3)]
    for i, slug in enumerate(slugs):
        mock_api.get(f"/markets/{slug}").mock(return_value=httpx.Response(404, json={"error": {"code": "MARKET_NOT_FOUND", "message": ""}}))
        mock_api.get(f"/series/{slug}").mock(return_value=httpx.Response(200, json={
            **SAMPLE_SERIES, "id": f"s-{i}", "platform_series_id": slug, "title": f"S{i}", "is_rolling": True}))
        mock_api.get("/markets", params={"series_id": f"s-{i}"}).mock(return_value=page([
            _m(f"m-{i}-{j}", series_id=f"s-{i}", series_title=f"S{i}", data_start=None, data_end=None) for j in range(4)]))
    result = client.backtest(_Noop(), slugs, after=T_OPEN, before=T_CLOSE, initial_cash=1000, progress=False)
    assert result.markets_skipped == 12
    assert [l for l in status_lines if not l.startswith("Resolving")] == ["Skipped 12 markets in 3 series: no order book"]
