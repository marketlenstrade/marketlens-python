from __future__ import annotations

import bisect
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

import pyarrow.parquet as pq

from marketlens._base import _coerce_timestamp
from marketlens.resources.exports import (
    _REFERENCE_LOOKBACK_MS, OUTSIDE_MARKER, reference_files, reference_gaps,
)
from marketlens._progress import _ProgressReporter, make_reporter
from marketlens.exceptions import HistoryWindowError, NotFoundError, ExportNotReadyError, StoreUnavailableError
from marketlens.backtest._bar import (
    _RESOLUTION_MS,
    AlphaConfig,
    Bar,
    BarFillModel,
    bar_file,
    iter_bars,
    iter_bars_parquet,
)
from marketlens.backtest._fees import FeeModel, PolymarketFeeModel, ZeroFeeModel
from marketlens.backtest._fills import FillSimulator
from marketlens.backtest._portfolio import Portfolio
from marketlens.backtest._prefetch import AsyncPrefetchedIterator, PrefetchedIterator
from marketlens.backtest._results import BacktestResult, MultiBacktestResult
from marketlens.backtest._strategy import AlphaContext, Strategy, StrategyContext, _is_trade_only
from marketlens.backtest._types import (
    SkippedMarket,
    Fill,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    SettlementRecord,
)
from marketlens.helpers.merge import (
    async_merge_streams,
    merge_streams,
)
from marketlens.helpers.replay import AsyncOrderBookReplay, OrderBookReplay
from marketlens.types.history import DeltaEvent, HistoryEvent, SnapshotEvent, TradeEvent


def _prep_status(message: str) -> None:
    """One-line status to stderr before the reporter context is active.
    Suppressed when progress is disabled via env var."""
    if os.environ.get("MARKETLENS_PROGRESS", "").strip().lower() in {"0", "false", "no", "off"}:
        return
    try:
        sys.stderr.write(f"· {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _fmt_ts(value: Any) -> str:
    """ISO 8601 for a ms epoch (or the raw value when it is not one)."""
    ms = _coerce_timestamp(value)
    if not isinstance(ms, int):
        return "?" if ms is None else str(ms)
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _market_life(market: Market) -> tuple[int | None, int | None]:
    """The market's declared life, or ``(None, None)`` when ``close_time``
    is at or before ``open_time`` (Polymarket collapses endDate to game
    start on some sports markets), in which case callers fall back to the
    user window."""
    o, c = market.open_time, market.close_time
    if o is not None and c is not None and c <= o:
        return (None, None)
    return (o, c)


def _effective_window(market: Market, after_ms: int | None, before_ms: int | None) -> tuple[int | None, int | None]:
    """``[after, before)`` clamped to the market's declared life when that
    life is well formed: the same clamp in streaming, offline, and the
    coverage skip, so the three agree on which events a market contributes."""
    life_open, life_close = _market_life(market)
    lo = life_open if after_ms is None else max(after_ms, life_open or after_ms)
    hi = life_close if before_ms is None else min(before_ms, life_close or before_ms)
    return (lo, hi)


def _data_end(market: Market) -> int | None:
    """When a market's rows stop being tradeable: the platform's resolution,
    else ``data_end``, the last non-empty snapshot, which can miss the last
    minute of trading. None while the market is open."""
    return market.platform_resolved_at or market.data_end


def _stream_window(market: Market, after_ms: int | None, before_ms: int | None) -> tuple[int | None, int | None]:
    """The window a market's events are replayed in: :func:`_effective_window`
    ending no later than :func:`_data_end`; rows after it are settled books
    nothing trades against."""
    lo, hi = _effective_window(market, after_ms, before_ms)
    end = _data_end(market)
    if end is not None and (hi is None or end < hi):
        hi = end
    return (lo, hi)


def _span(markets: list[Market], kind: str) -> dict:
    """The coverage block for a set of markets: earliest data_start, latest
    data_end (None while any is still open), tier ``mixed`` when they differ."""
    live = [m for m in markets if m.data_start is not None]
    if not live:
        return {"kind": kind, "data_start": None, "data_end": None, "collection_tier": None}
    tiers = {m.collection_tier for m in live}
    open_end = any(m.data_end is None for m in live)
    return {
        "kind": kind,
        "data_start": min(m.data_start for m in live),
        "data_end": None if open_end else max(m.data_end for m in live),
        "collection_tier": "mixed" if len(tiers) > 1 else next(iter(tiers)),
    }


def _has_history_file(dir_path: Path, market_id: str) -> bool:
    """Either history variant (full or compact) is on disk."""
    return (
        (dir_path / f"history-{market_id}.parquet").exists()
        or (dir_path / f"history-{market_id}-compact.parquet").exists()
    )


def _export_skip_reason(export_status: str | None, market: Market) -> str:
    if export_status == "failed":
        return "export failed"
    # History files are built only after a market resolves.
    return "export pending" if market.status == "resolved" else "market not resolved yet"


def _coverage_gap(market: Market, after_ms: int | None, before_ms: int | None) -> str | None:
    """Why a market cannot contribute to the window, or None when it can.

    Decided from metadata only: the market's life intersected with the user
    window (the clamp the streams apply) and the data span the server
    reports. A null ``data_start`` on a resolved market means no order book.
    On an open market, or left out by an older server, it is unknown and the
    stream decides. A market whose data starts inside the window is replayed
    as is.
    """
    lo, hi = _effective_window(market, after_ms, before_ms)
    if lo is not None and hi is not None and hi <= lo:
        return "outside window"
    start, end = market.data_start, _data_end(market)
    if start is None:
        known = market.status == "resolved" and "data_start" in market.model_fields_set
        return _NO_BOOK if known else None
    if hi is not None and start >= hi:
        return "no coverage in window"
    if end is not None and lo is not None and end <= lo:
        return "no coverage in window"
    return None
from marketlens.types.market import Market
from marketlens.types.orderbook import OrderBook, PriceLevel

_EPS_SHARE = 1e-4  # half a tick on shares (4 d.p.)

# Sized so the structured-product fan-out doesn't burst past what the API
# can absorb without serving 5xx. Larger values stop helping latency anyway
# once the server's own concurrency is saturated.
_PREWARM_MAX_WORKERS = 4
_STOP = object()
_WINDOW_SKIP = "outside the free 7 day window"
_NO_BOOK = "no order book"


def _prewarm_streams(
    streams: list[Iterator[tuple[Market, HistoryEvent, OrderBook]]],
) -> list[Iterator[tuple[Market, HistoryEvent, OrderBook]]]:
    """Drive the first ``next()`` on each stream concurrently.

    ``_make_market_stream`` starts its prefetcher only on the first
    ``next()``, and ``merge_streams`` calls ``next()`` on streams one at a
    time, so without this the per-lane fan-out is sequential. Empty streams
    are dropped so they don't sit dead in the merge heap.
    """
    if len(streams) <= 1:
        return streams

    from concurrent.futures import ThreadPoolExecutor

    def _warm(stream: Iterator) -> tuple[Iterator, Any]:
        it = iter(stream)
        try:
            return it, next(it)
        except StopIteration:
            return it, _STOP

    with ThreadPoolExecutor(
        max_workers=min(_PREWARM_MAX_WORKERS, len(streams)),
        thread_name_prefix="marketlens-prewarm",
    ) as ex:
        warmed = list(ex.map(_warm, streams))

    out: list[Iterator] = []
    for it, first in warmed:
        if first is _STOP:
            continue

        def _chain(it=it, first=first):
            yield first
            yield from it

        out.append(_chain())
    return out


def _pack_into_lanes(markets: list[Market]) -> list[list[Market]]:
    """Pack markets into time-disjoint lanes via greedy interval coloring.

    Each lane becomes one ``_make_market_stream`` chain. Overlapping
    markets go into separate lanes, so the lane count equals the peak
    concurrent market count — bounding the prefetcher count regardless
    of total market count. Markets without ``open_time``/``close_time``
    are isolated (no overlap info to reason about).
    """
    timed = [m for m in markets if m.open_time is not None and m.close_time is not None]
    untimed = [m for m in markets if m.open_time is None or m.close_time is None]

    timed.sort(key=lambda m: m.open_time)  # type: ignore[arg-type]
    lanes: list[list[Market]] = []
    lanes_last_close: list[int] = []

    for m in timed:
        placed = False
        for i, last_close in enumerate(lanes_last_close):
            if last_close <= m.open_time:  # type: ignore[operator]
                lanes[i].append(m)
                lanes_last_close[i] = m.close_time  # type: ignore[assignment]
                placed = True
                break
        if not placed:
            lanes.append([m])
            lanes_last_close.append(m.close_time)  # type: ignore[arg-type]

    for m in untimed:
        lanes.append([m])
    return lanes


def _iter_history_parquet(
    path: Path,
    *,
    after_ms: int | None = None,
    before_ms: int | None = None,
) -> Iterator[HistoryEvent]:
    """Read a history Parquet file and yield HistoryEvent objects.

    When ``after_ms`` is set, emit rows from the latest snapshot with
    ``t <= after_ms`` (the anchor) onward so OrderBookReplay seeds without
    iterating the full market lifetime. When ``before_ms`` is set, stop at
    the first row with ``t >= before_ms``.
    """
    pf = pq.ParquetFile(path)

    if after_ms is None and before_ms is None:
        slice_start = 0
        slice_len: int | None = None
    else:
        # Two-pass: locate [anchor, end) from t + event_type, then read the
        # remaining columns only for that slice.
        keys = pf.read(columns=["t", "event_type"])
        ts = keys.column("t").to_pylist()
        ets = keys.column("event_type").to_pylist()
        n = len(ts)
        if n == 0:
            return

        anchor_idx = -1
        if after_ms is not None:
            for i in range(n - 1, -1, -1):
                if ts[i] > after_ms:
                    continue
                if ets[i] == "snapshot":
                    anchor_idx = i
                    break
            if anchor_idx == -1:
                # No prior snapshot: fall back to the first snapshot inside
                # the window so the book can still seed.
                upper = before_ms if before_ms is not None else ts[-1] + 1
                for i in range(n):
                    if ts[i] > after_ms and ts[i] < upper and ets[i] == "snapshot":
                        anchor_idx = i
                        break
                if anchor_idx == -1:
                    return
        else:
            anchor_idx = 0

        end_idx = n
        if before_ms is not None:
            for i in range(anchor_idx, n):
                if ts[i] >= before_ms:
                    end_idx = i
                    break
        if end_idx <= anchor_idx:
            return
        slice_start = anchor_idx
        slice_len = end_idx - anchor_idx

    cols = ["event_type", "t", "price", "size", "side", "trade_id", "is_reseed", "bids", "asks"]
    tbl = pf.read(columns=cols)
    if slice_len is not None:
        tbl = tbl.slice(slice_start, slice_len)

    event_types = tbl.column("event_type").to_pylist()
    ts_col = tbl.column("t").to_pylist()
    prices = tbl.column("price").to_pylist()
    sizes = tbl.column("size").to_pylist()
    sides = tbl.column("side").to_pylist()
    trade_ids = tbl.column("trade_id").to_pylist()
    is_reseeds = tbl.column("is_reseed").to_pylist()
    bids_col = tbl.column("bids").to_pylist()
    asks_col = tbl.column("asks").to_pylist()

    # Reorder dispatch: deltas + trades dominate; snapshot is rare (~16/market).
    for i in range(len(event_types)):
        et = event_types[i]
        t = int(ts_col[i])
        if et == "delta":
            yield DeltaEvent(
                t=t, price=float(prices[i]), size=float(sizes[i]), side=sides[i],
            )
        elif et == "trade":
            yield TradeEvent(
                t=t, id=trade_ids[i], price=float(prices[i]), size=float(sizes[i]), side=sides[i],
            )
        elif et == "snapshot":
            raw_bids = bids_col[i]
            raw_asks = asks_col[i]
            bids_raw = json.loads(raw_bids) if isinstance(raw_bids, str) else raw_bids
            asks_raw = json.loads(raw_asks) if isinstance(raw_asks, str) else raw_asks
            bids = [PriceLevel(price=float(b["price"]), size=float(b["size"])) for b in bids_raw]
            asks = [PriceLevel(price=float(a["price"]), size=float(a["size"])) for a in asks_raw]
            yield SnapshotEvent(t=t, is_reseed=bool(is_reseeds[i]), bids=bids, asks=asks)


@dataclass
class BacktestConfig:
    initial_cash: float = 10_000.0
    fee_model: FeeModel | None = None
    fees: str | None = "polymarket"
    taker_only: bool = True
    max_fill_fraction: float = 1.0
    include_trades: bool = True
    latency_ms: int = 50
    slippage_bps: int = 0
    limit_fill_rate: float = 0.1
    queue_position: bool = False
    settlement_delay_ms: int = 5000  # on-chain balance availability (~5s after MATCHED)
    progress: bool = True  # show rich progress bars for fetch/backtest
    # Concurrent per-market downloads for the auto-download path (markets with
    # no file in data_dir). Capped to the CPU count at download time.
    download_concurrency: int = 8
    # None=auto, True=force compact, False=force full. Auto picks compact
    # when on_book isn't overridden and queue_position/include_trades allow it.
    coalesce: bool | None = None
    # Auto-merge matched YES+NO pairs back to cash after each fill (CTF merge).
    # Disable to track YES/NO legs independently.
    auto_merge: bool = True


class _EngineCore:
    """Shared logic for sync and async engines."""

    # Why a market with no order book is skipped; None replays it.
    _no_book_reason: str | None = _NO_BOOK

    def __init__(self, strategy: Strategy, config: BacktestConfig | None = None) -> None:
        self._strategy = strategy
        self._config = config or BacktestConfig()

        self._auto_fees = self._config.fees == "polymarket" and self._config.fee_model is None
        self._fee_models: dict[str, FeeModel] = {}  # market_id → its Polymarket fees
        self._auto_merge = self._config.auto_merge
        fee_model = self._config.fee_model or ZeroFeeModel()
        self._fill_sim = FillSimulator(
            fee_model,
            taker_only=self._config.taker_only,
            max_fill_fraction=self._config.max_fill_fraction,
            slippage_bps=self._config.slippage_bps,
            limit_fill_rate=self._config.limit_fill_rate,
            queue_position=self._config.queue_position,
        )
        self._latency_ms = self._config.latency_ms
        self._settlement_delay_ms = self._config.settlement_delay_ms
        self._portfolio = Portfolio(self._config.initial_cash)
        self._order_counter = 0
        self._orders: list[Order] = []
        self._open_orders: list[Order] = []
        self._pending_orders: list[tuple[int, Order]] = []  # (activate_at, order)
        # Per-market settlement: earliest time a SELL can activate after a BUY fill
        self._settled_at: dict[str, int] = {}  # market_id → timestamp_ms
        self._settlements: list[SettlementRecord] = []
        self._equity_curve: list[dict] = []
        self._cash_rejected = 0
        # Running tallies for the live progress stats (finished markets that traded).
        self._n_traded = 0
        self._n_wins = 0

        self._targets: dict[str, Any] = {}

        self._current_market: Market | None = None
        self._current_book: OrderBook | None = None
        self._current_time: int = 0
        self._books: dict[str, OrderBook] = {}
        # Latest Market object per id — needed when pending orders activate
        # between events (their fill is stamped against their own market, not
        # the market whose event triggered the drain).
        self._market_objs: dict[str, Market] = {}
        self._market_series: dict[str, str] = {}  # market_id → series_id (for settlement attribution)
        # Empty-data reporting (result.skipped / result.coverage, one status
        # line per series target or directly targeted market): ids the caller
        # named themselves, every resolved market, ids already announced,
        # series targets already reported, and the announce gate a
        # multi-strategy run turns off after its first strategy.
        self._skipped: dict[str, SkippedMarket] = {}
        self._coverage: dict[str, dict] = {}
        self._direct_targets: set[str] = set()
        # The account's history window and where to lift it, from the first
        # market a series run could not read (Free reads markets open in the last 7 days).
        self._window_start: int | None = None
        self._upgrade_url: str | None = None
        self._target_series: dict[str, str] = {}  # series target as passed -> series id
        self._resolved_markets: dict[str, Market] = {}
        self._announced: set[str] = set()
        self._reported_targets: set[str] = set()
        self._announce: bool = True
        self._window: tuple[Any, Any] = (None, None)
        self._download_results: list = []  # (target, SeriesDownloadResult) from autodownload
        self._market_group: dict[str, str] = {}    # market_id → group key (for sequential slot tracking)
        self._ref_prices: dict[str, list[tuple[int, float]]] = {}  # symbol → sorted (timestamp, price)
        self._ref_spans: dict[str, list[tuple[int, int]]] = {}  # symbol → spans the data_dir files cover
        self._ref_warned = False  # candle fallback announced once per run
        self._market_underlying: dict[str, str | None] = {}  # market_id → underlying symbol
        self._underlying_bounds: dict[str, tuple[int, int]] = {}  # symbol → (earliest_open, latest_close)
        # Set in run() so get_reference_price() can lazily load on first use.
        # Strategies that never call ctx.reference_price() pay zero load cost.
        self._ref_load_ctx: dict[str, Any] = {}

        # Set by run() inside a `with reporter:` block. No-op outside.
        self._reporter: _ProgressReporter = make_reporter(enabled=False)

        self._compact_mode = self._resolve_compact_mode()
        # Trade-only strategies never read delta books beyond scalar fields, so
        # the replay can skip building a full OrderBook on every delta.
        self._lazy_book = _is_trade_only(self._strategy)
        # Data-path fallback notes are emitted once per run (see _resolve_history_file).
        self._noted_fallbacks: set[str] = set()

        self._ctx = StrategyContext(self)

    def _resolve_compact_mode(self) -> bool:
        """Decide whether to use the trade-aligned compact data path.

        Honours an explicit ``config.coalesce`` override, otherwise
        auto-detects from the strategy's hook signature.
        """
        compatible = (
            not self._config.queue_position and self._config.include_trades
        )
        override = self._config.coalesce
        if override is True:
            if not compatible:
                reason = ("queue_position=True" if self._config.queue_position
                          else "include_trades=False")
                raise ValueError(
                    f"coalesce=True is incompatible with {reason}."
                )
            return True
        if override is False:
            return False
        return _is_trade_only(self._strategy) and compatible

    def _resolve_history_file(self, data_dir: Path, market_id: str) -> Path | None:
        """Pick the history parquet variant for ``market_id``.

        Prefers the variant matching the strategy mode. Falls back to the
        other one with a stderr note when correctness is preserved; hard-
        errors when ``queue_position=True`` and only the compact file is
        present (compact lacks the per-delta detail queue tracking needs).
        """
        full = data_dir / f"history-{market_id}.parquet"
        compact = data_dir / f"history-{market_id}-compact.parquet"
        preferred, fallback = (compact, full) if self._compact_mode else (full, compact)

        chosen = preferred if preferred.exists() else (
            fallback if fallback.exists() else None
        )
        if chosen is None:
            return None
        if chosen is fallback:
            if self._config.queue_position and chosen == compact:
                raise ValueError(
                    f"queue_position=True requires the full-firehose history "
                    f"file, but only {compact.name} is present in {data_dir}. "
                    f"Re-run client.exports.download(..., coalesce=False)."
                )
            note = (
                "using compact data: book updates fire only at snapshot and "
                "trade boundaries" if not self._compact_mode
                else "using full data with a trade-only strategy: slower than "
                "necessary; consider re-downloading with coalesce=True"
            )
            # Emit once per run (not per market) and route through the reporter so
            # it prints above the live progress bar instead of corrupting it.
            if note not in self._noted_fallbacks:
                self._noted_fallbacks.add(note)
                self._reporter.status(note)
        self._targets.setdefault("resolved_files", {})[market_id] = chosen.name
        return chosen

    def _prelog_file_skips(
        self, markets: list[Market], data_dir: str, *, announce: bool = True,
    ) -> int:
        """Pre-resolve local files before the progress bar starts.

        Records each missing market's reason (reported once after the run by
        ``_announce_unreported_skips``) and returns the count of markets that
        have data — the correct bar total. ``_make_file_stream`` then skips missing files
        silently. Existence-only check (no side effects on resolver state).
        """
        dir_path = Path(data_dir)
        present_total = 0
        pending_ids: set[str] = set()
        failed_ids: set[str] = set()
        marker = dir_path / OUTSIDE_MARKER
        outside = json.loads(marker.read_text()) if marker.exists() else {}
        outside_ids = set(outside.get("markets", []))
        self._upgrade_url = self._upgrade_url or outside.get("upgrade_url")
        for _target, result in self._download_results:
            pending_ids.update(e.market_id for e in getattr(result, "pending", []) or [])
            failed_ids.update(e.market_id for e in getattr(result, "failed", []) or [])
        for m in markets:
            if _has_history_file(dir_path, m.id):
                present_total += 1
            else:
                if m.id in pending_ids:
                    self._record_skip(m, _export_skip_reason(None, m))
                elif m.id in failed_ids:
                    self._record_skip(m, "export failed")
                elif m.id in outside_ids:
                    self._record_skip(m, _WINDOW_SKIP)
                else:
                    self._record_skip(m, "no history file")
                if m.id in self._direct_targets:
                    self._report_empty_market(m, self._skipped[m.id].reason, announce=announce)
        return present_total

    def _outside_window(self, market: Market) -> bool:
        """A series market the account's history window is known to exclude:
        its data ended before the window, so it is skipped without a request."""
        w = self._window_start
        return (
            w is not None and market.id not in self._direct_targets
            and market.data_end is not None and market.data_end < w
        )

    def _window_skip(self, market: Market, exc: HistoryWindowError, user_before: int | None) -> None:
        """A market the history window excludes: the wall for a market or a
        window the caller named, a skip for a market a series brought in
        (every later one ending before the window is then skipped unasked)."""
        w = exc.window_start
        if w is None or market.id in self._direct_targets or (user_before is not None and user_before <= w):
            raise exc
        self._window_start, self._upgrade_url = w, exc.details.get("upgrade_url")
        self._record_skip(market, _WINDOW_SKIP)

    def _record_skip(self, market: Market, reason: str) -> None:
        if market.id in self._skipped:
            return
        self._skipped[market.id] = SkippedMarket(
            market_id=market.id, reason=reason, question=market.question,
            open_time=market.open_time, close_time=market.close_time,
            data_start=market.data_start, data_end=market.data_end,
        )

    def _keep_covered(
        self, markets: list[Market], *, after: Any = None, before: Any = None,
        announce: bool = True,
    ) -> list[Market]:
        """Drop markets whose collected order book cannot contribute to the
        window, record them, and announce one line per series.

        Coverage is metadata about when collection ran, never price data, so
        this only decides which markets to replay; the replay itself and the
        per-market windows are unchanged. Markets from a server that predates
        the data span (both bounds left out) are never skipped for it.
        """
        after_ms = _coerce_timestamp(after)
        before_ms = _coerce_timestamp(before)
        kept: list[Market] = []
        for m in markets:
            reason = _coverage_gap(m, after_ms, before_ms)
            if reason == _NO_BOOK:
                reason = self._no_book_reason
            if reason is None:
                kept.append(m)
                continue
            self._record_skip(m, reason)
            if m.id in self._direct_targets:
                self._report_empty_market(m, reason, announce=announce)
        return kept

    def _fill_target_coverage(self) -> None:
        """One ``result.coverage`` entry per target: the span of the markets a
        series target replayed (an empty window keeps the series' own span
        from the manifest), and each directly targeted market's span."""
        for target, sid in self._target_series.items():
            markets = [m for m in self._resolved_markets.values() if self._market_series.get(m.id) == sid]
            if markets:
                self._coverage[target] = _span(markets, "series")
        for mid in self._direct_targets:
            m = self._resolved_markets.get(mid)
            if m is not None:
                self._coverage.setdefault(mid, _span([m], "market"))

    def _report_empty_market(self, m: Market, reason: str, *, announce: bool = True) -> None:
        """One line for a directly targeted market that contributes nothing,
        plus its span on ``result.coverage`` so the result says why."""
        if m.id in self._announced:
            return
        self._announced.add(m.id)
        self._coverage.setdefault(m.id, {
            "kind": "market",
            "data_start": m.data_start, "data_end": m.data_end, "collection_tier": m.collection_tier,
        })
        if not (announce and self._announce):
            return
        after, before = self._window
        head = f"Market '{m.question}' ({m.id[:8]}): "
        if reason == "outside window":
            # Its life misses the window while its data may not (trading past
            # close_time), so name the life, not the data span.
            a = _coerce_timestamp(after)
            if m.close_time is not None and a is not None and m.close_time <= a:
                _prep_status(head + f"closed {_fmt_ts(m.close_time)}, before the window starting {_fmt_ts(after)}")
            else:
                _prep_status(head + f"opens {_fmt_ts(m.open_time)}, after the window ending {_fmt_ts(before)}")
            return
        line = head + f"{reason} between {_fmt_ts(after)} and {_fmt_ts(before)}"
        if m.data_start is not None:
            # A null span is either an older server or a market that never
            # had a book; neither is worth a claim.
            end = _fmt_ts(m.data_end) if m.data_end is not None else "now (still open)"
            line += f"; its data runs {_fmt_ts(m.data_start)} to {end}"
        _prep_status(line)

    def _announce_unreported_skips(self) -> None:
        """End of run: markets skipped while streaming (no events, export
        pending or failed) that no earlier line covered. Grouped per series;
        one line per directly targeted market."""
        pending = [sk for mid, sk in self._skipped.items() if mid not in self._announced]
        if not pending:
            return
        groups: dict[str, dict] = {}
        for sk in pending:
            m = self._resolved_markets.get(sk.market_id)
            if m is not None and m.id in self._direct_targets:
                self._report_empty_market(m, sk.reason)
                continue
            sid = (m.series_id if m is not None else None) or sk.market_id
            g = groups.setdefault(sid, {"reasons": {}, "ids": [], "label": (m.series_title or m.underlying if m is not None else None) or sid})
            g["reasons"][sk.reason] = g["reasons"].get(sk.reason, 0) + 1
            g["ids"].append(sk.market_id)
        # Older markets hold trades and candles only: one line, however many series.
        bookless = [sid for sid, g in groups.items() if set(g["reasons"]) == {self._no_book_reason}]
        if len(bookless) > 1:
            ids = [i for sid in bookless for i in groups.pop(sid)["ids"]]
            self._announced.update(ids)
            if self._announce:
                _prep_status(f"Skipped {len(ids)} markets in {len(bookless)} series: {self._no_book_reason}")
        for sid, g in groups.items():
            total = sum(1 for m in self._resolved_markets.values() if (m.series_id or m.id) == sid)
            self._announced.update(g["ids"])
            if not self._announce:
                continue
            multi = len(g["reasons"]) > 1
            url = self._upgrade_url
            reasons = ", ".join(
                r + (f" ({n})" if multi else "") + (f", full archive: {url}" if r == _WINDOW_SKIP and url else "")
                for r, n in g["reasons"].items()
            )
            _prep_status(f"Skipped {len(g['ids'])} of {total} markets for '{g['label']}': {reasons}")

    def _note_empty_window(self, target: str, cov: Any, after: Any, before: Any) -> None:
        """Record and announce the series' data span for a window that held
        no market, so the result can say why it is empty."""
        if cov is not None:
            self._coverage[str(target)] = {
                "kind": "series",
                "data_start": getattr(cov, "data_start", None),
                "data_end": getattr(cov, "data_end", None),
                "collection_tier": getattr(cov, "collection_tier", None),
            }
        if not self._announce or str(target) in self._reported_targets:
            return
        self._reported_targets.add(str(target))
        sid = self._target_series.get(str(target))
        if sid and any(sk.reason == self._no_book_reason and self._market_series.get(mid) == sid
                       for mid, sk in self._skipped.items()):
            return  # it holds markets, only no book: the skip line says so
        parts = [f"No markets for '{target}' between {_fmt_ts(after)} and {_fmt_ts(before)}"]
        if cov is not None and cov.data_start is not None:
            parts.append(
                f"its data runs {_fmt_ts(cov.data_start)} to "
                f"{_fmt_ts(cov.data_end) if cov.data_end is not None else 'now (still open)'}"
            )
        _prep_status("; ".join(parts))

    def _empty_series_coverage(self, client: Any, target: str, after: Any, before: Any) -> None:
        """A window with no market asks the export manifest (dry run, nothing
        billed) for the series' data span, in every mode: a reused
        ``data_dir`` skips the download that would otherwise report it."""
        try:
            manifest = client.exports.download_series(
                target, after=after, before=before, dry_run=True, progress=False,
            )
        except Exception:
            self._note_empty_window(target, None, after, before)
            return
        self._note_empty_window(target, getattr(manifest, "coverage", None), after, before)

    def _announce_empty_manifests(self, after: Any, before: Any) -> None:
        for target, result in self._download_results:
            cov = getattr(result, "coverage", None)
            if result.ready or result.pending or result.failed or result.rate_limited or getattr(result, "outside_window", None):
                continue
            self._note_empty_window(target, cov, after, before)

    def _maybe_autodownload(
        self,
        client: Any,
        id: str | list[str],
        *,
        markets: list[Market],
        after: Any,
        before: Any,
        data_dir: str | None,
        subtype: str | None = None,
    ) -> None:
        """Fetch the bulk export when a market this run replays has no file
        in ``data_dir`` (the download skips files already there).

        Called after each run-path's resolution log so the user sees:
        "Resolving markets in '...'" → "Downloading M/N" → "Backtesting M/N".
        """
        if data_dir is None:
            return
        path = Path(data_dir)
        # Markets the history window left out count as present, so a free
        # rerun does not ask the manifest again. A ".incomplete" marker means
        # an earlier download was cut short by the row allowance: retry it
        # (already-unlocked files re-download free) rather than trusting a
        # partial directory.
        marker = path / OUTSIDE_MARKER
        outside = set(json.loads(marker.read_text()).get("markets", [])) if marker.exists() else set()
        if not (path / ".incomplete").exists() and all(
            m.id in outside or _has_history_file(path, m.id) for m in markets
        ):
            return
        concurrency = max(1, min(self._config.download_concurrency, os.cpu_count() or 1))
        self._download_results = client._ensure_exports_downloaded(
            id, data_dir,
            after=after, before=before,
            coalesce=self._resolve_compact_mode(),
            progress=self._config.progress,
            concurrency=concurrency,
            subtype=subtype,
        ) or []
        self._announce_empty_manifests(after, before)

    def _with_reporter(self, n_markets: int, *, replay: bool = False, label: str | None = None):
        """Context manager that installs a progress reporter for the run.

        ``replay=True`` tells the reporter to skip the "Fetching" bar
        since the data is already on disk and no network fetch happens.
        ``label`` is appended to the "Backtesting" bar (multi-strategy runs).
        """
        engine = self
        config = self._config

        class _Ctx:
            def __enter__(self_inner):
                self_inner.reporter = make_reporter(
                    enabled=config.progress, n_markets=n_markets, label=label,
                )
                self_inner.reporter.__enter__()
                if replay:
                    self_inner.reporter.set_mode("replay")
                self_inner.prev = engine._reporter
                engine._reporter = self_inner.reporter
                return self_inner.reporter

            def __exit__(self_inner, *args):
                engine._reporter = self_inner.prev
                return self_inner.reporter.__exit__(*args)

        return _Ctx()

    @property
    def portfolio(self) -> Portfolio:
        return self._portfolio

    @property
    def current_market(self) -> Market:
        return self._current_market  # type: ignore[return-value]

    @property
    def current_book(self) -> OrderBook:
        return self._current_book  # type: ignore[return-value]

    @property
    def current_time(self) -> int:
        return self._current_time

    @property
    def open_orders(self) -> list[Order]:
        return [o for o in self._open_orders if o.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)]

    def submit_order(
        self,
        side: OrderSide,
        size: float | int | str,
        *,
        market_id: str | None = None,
        limit_price: float | int | str | None = None,
        cancel_after: int | None = None,
    ) -> Order:
        size = float(size)
        if limit_price is not None:
            limit_price = float(limit_price)

        target = market_id or self._current_market.id  # type: ignore[union-attr]
        self._order_counter += 1
        order_type = OrderType.LIMIT if limit_price is not None else OrderType.MARKET

        # Validate sell orders
        if side in (OrderSide.SELL_YES, OrderSide.SELL_NO):
            if not self._portfolio.can_sell(target, side, size):
                if side == OrderSide.SELL_YES:
                    held = self._portfolio.yes_position(target).shares
                    side_name = "YES"
                else:
                    held = self._portfolio.no_position(target).shares
                    side_name = "NO"
                raise ValueError(
                    f"Cannot sell {size:.4f} {side_name} shares: only holding {held:.4f}"
                )

        # Validate limit price
        if limit_price is not None and not 0 <= limit_price <= 1:
            raise ValueError(f"Limit price must be in [0, 1], got {limit_price}")

        order = Order(
            id=f"ord-{self._order_counter}",
            market_id=target,
            side=side,
            order_type=order_type,
            size=size,
            limit_price=limit_price,
            submitted_at=self._current_time,
            cancel_after=cancel_after,
        )
        self._orders.append(order)

        # Latency / settlement gate _when_ the fill is recorded. The price is
        # determined at activation against the live book at that moment, so
        # an order in flight is exposed to the book moves that happen during
        # the latency window (the standard adverse-selection modelling).
        activate_at = self._current_time + self._latency_ms
        if side in (OrderSide.SELL_YES, OrderSide.SELL_NO):
            activate_at = max(activate_at, self._settled_at.get(target, 0))

        if activate_at > self._current_time:
            self._pending_orders.append((activate_at, order))
        elif order_type == OrderType.MARKET:
            self._fill_market_order(order)
        else:
            self._activate_limit_order(order)

        return order

    def split(self, size: float | int | str, *, market_id: str | None = None) -> None:
        """CTF split: mint ``size`` YES + ``size`` NO shares for $``size`` cash.

        Rejected if free cash can't cover the $1-per-pair cost.
        """
        size = float(size)
        target = market_id or self._current_market.id  # type: ignore[union-attr]
        if self._portfolio.cash < size:
            self._cash_rejected += 1
            raise ValueError(
                f"Cannot split {size:.4f}: needs {size:.4f} cash, "
                f"only {self._portfolio.cash:.4f} available"
            )
        self._portfolio.split(target, size)

    def merge(self, size: float | int | str, *, market_id: str | None = None) -> None:
        """CTF merge: redeem ``size`` YES + ``size`` NO shares for $``size`` cash.

        Rejected unless both legs hold at least ``size`` shares.
        """
        size = float(size)
        target = market_id or self._current_market.id  # type: ignore[union-attr]
        yes_held = self._portfolio.yes_position(target).shares
        no_held = self._portfolio.no_position(target).shares
        if yes_held < size or no_held < size:
            raise ValueError(
                f"Cannot merge {size:.4f}: holding {yes_held:.4f} YES / "
                f"{no_held:.4f} NO shares"
            )
        self._portfolio.merge(target, size)

    def cancel_order(self, order: Order) -> None:
        if order.status in (OrderStatus.OPEN, OrderStatus.PENDING, OrderStatus.PARTIALLY_FILLED):
            order.status = OrderStatus.CANCELLED
            self._fill_sim.unregister_order(order.id)
            self._open_orders = [o for o in self._open_orders if o.id != order.id]
            self._pending_orders = [(t, o) for t, o in self._pending_orders if o.id != order.id]

    def cancel_all_orders(self, *, market_id: str | None = None) -> None:
        remaining: list[Order] = []
        for o in self._open_orders:
            if o.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED) and (
                market_id is None or o.market_id == market_id
            ):
                o.status = OrderStatus.CANCELLED
                self._fill_sim.unregister_order(o.id)
            else:
                remaining.append(o)
        self._open_orders = remaining
        remaining_pending: list[tuple[int, Order]] = []
        for t, o in self._pending_orders:
            if o.status == OrderStatus.PENDING and (
                market_id is None or o.market_id == market_id
            ):
                o.status = OrderStatus.CANCELLED
            else:
                remaining_pending.append((t, o))
        self._pending_orders = remaining_pending

    def _reject_order(self, order: Order) -> None:
        """Mark an engine-side rejection, clean up, fire ``on_reject``.

        Distinct from user-initiated ``cancel_order``: this fires when the
        engine itself decides the order cannot proceed (empty book, insufficient
        cash/shares at activation, etc.) so strategies can react.
        """
        order.status = OrderStatus.CANCELLED
        self._fill_sim.unregister_order(order.id)
        self._open_orders = [o for o in self._open_orders if o.id != order.id]
        market = self._market_objs.get(order.market_id) or self._current_market
        if market is not None:
            self._strategy.on_reject(self._ctx, market, order)

    def _activate_pending_orders(self, *, market_id: str | None = None) -> None:
        """Activate orders whose latency delay has elapsed at this event's time.

        Called from :meth:`_process_event` for orders with ``activate_at`` equal
        to the event timestamp — they activate against the just-updated
        post-event book. Orders with ``activate_at`` strictly before the event
        are handled by :meth:`_drain_pending_before`.

        When *market_id* is given, only orders for that market are considered.
        This prevents cross-market fills in event (multi-market) mode.
        """
        ready: list[Order] = []
        for activate_at, order in self._pending_orders:
            if (
                self._current_time >= activate_at
                and order.status == OrderStatus.PENDING
                and (market_id is None or order.market_id == market_id)
            ):
                ready.append(order)
        # One at a time: a hook may submit, and its cancel_all must see the rest.
        for order in ready:
            if order.status != OrderStatus.PENDING:
                continue
            self._pending_orders = [p for p in self._pending_orders if p[1] is not order]
            try:
                if order.order_type == OrderType.MARKET:
                    self._fill_market_order(order)
                else:
                    self._activate_limit_order(order)
            except ValueError:
                # Position no longer sufficient (e.g. duplicate sell from latency)
                self._reject_order(order)

    def _drain_pending_before(self, event_t: int) -> None:
        """Activate pending orders scheduled strictly before ``event_t``.

        Each order activates at its own ``activate_at`` timestamp, against the
        live per-market book as it stands right now (the post-state of the
        previous event for that market, unchanged since). This is the standard
        event-driven-simulator semantics: between events the book is a step
        function held flat, so "live book at activate_at" is exactly the most-
        recently-emitted per-market book.

        Pending orders whose market has not yet produced any event (no entry
        in ``self._books``) stay pending — they need at least one book before
        they can be priced.
        """
        if not self._pending_orders:
            return

        ready: list[tuple[int, Order]] = []
        for activate_at, order in self._pending_orders:
            if (
                order.status == OrderStatus.PENDING
                and activate_at < event_t
                and order.market_id in self._books
                and order.market_id in self._market_objs
            ):
                ready.append((activate_at, order))

        if not ready:
            return

        # Fire in chronological order so cash-draining buys take effect before
        # subsequent activations see them.
        ready.sort(key=lambda x: x[0])

        # One at a time: a hook may submit, and its cancel_all must see the rest.
        for activate_at, order in ready:
            if order.status != OrderStatus.PENDING:
                continue
            self._pending_orders = [p for p in self._pending_orders if p[1] is not order]
            market = self._market_objs[order.market_id]
            # An order from a hook of the last drain can be due before the last event.
            self._current_time = max(self._current_time, activate_at)
            self._current_market = market
            self._current_book = self._books[order.market_id]
            if self._auto_fees:
                self._fill_sim._fee_model = self._market_fees(market)
            try:
                if order.order_type == OrderType.MARKET:
                    self._fill_market_order(order)
                else:
                    self._activate_limit_order(order)
            except ValueError:
                self._reject_order(order)
            # The market may have no later event to mark the new position at.
            self._portfolio.mark_to_market(order.market_id, self._current_book)

    def _market_fees(self, market: Market) -> FeeModel:
        model = self._fee_models.get(market.id)
        if model is None:
            model = self._fee_models[market.id] = PolymarketFeeModel.for_market(market)
        return model

    def _live_book(self, order: Order) -> OrderBook:
        """Most recent per-market book for pricing ``order``.

        Always reflects the live state — there is no submission-time pin. An
        order that activates after a latency delay sees the book as it exists
        at activation, not at submission, which models price drift / depth
        loss while the order was in flight.
        """
        return self._books.get(
            order.market_id, self._current_book,  # type: ignore[arg-type]
        )

    def _activate_limit_order(self, order: Order) -> None:
        """Activate a limit order: fill crossing portion as taker, rest as maker."""
        if order.limit_price in (0.0, 1.0):
            # The quote of an empty book side, not a price anyone can trade at.
            self._reject_order(order)
            return
        book = self._live_book(order)
        crossing_fill = self._fill_sim.try_fill_crossing_limit_order(
            order, book, self._current_time,
        )
        if crossing_fill is not None:
            self._apply_fill(order, crossing_fill)

        if order.size - order.filled_size <= _EPS_SHARE:
            return

        # Rest the remainder. Register against the same live book so the
        # crossing-fill side and the queue-position side share one book state.
        order.status = OrderStatus.OPEN
        self._open_orders.append(order)
        self._fill_sim.register_limit_order(order, book)

    def _fill_market_order(self, order: Order) -> None:
        fill = self._fill_sim.try_fill_market_order(
            order, self._live_book(order), self._current_time,
        )
        if fill is None:
            self._reject_order(order)
            return
        try:
            self._apply_fill(order, fill)
        except ValueError:
            self._reject_order(order)

    def _try_fill_limit_orders(self, trade: TradeEvent) -> list[Fill]:
        fills: list[Fill] = []
        for order in list(self._open_orders):
            if order.status not in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED):
                continue
            if order.market_id != self._current_market.id:  # type: ignore[union-attr]
                continue
            fill = self._fill_sim.try_fill_limit_order(
                order, self._current_book, trade, self._current_time,  # type: ignore[arg-type]
            )
            if fill is None:
                continue
            try:
                self._apply_fill(order, fill)
                fills.append(fill)
            except ValueError:
                self._reject_order(order)
        return fills

    def _apply_fill(self, order: Order, fill: Fill) -> None:
        # Check cash sufficiency for buy orders. When auto-merge is on, net the
        # CTF-merge credit against the cost: the post-fill merge redeems matched
        # YES+NO pairs at $1 each, so a fully-funded hedge isn't falsely rejected
        # just because the gross buy notional exceeds free cash.
        if fill.side in (OrderSide.BUY_YES, OrderSide.BUY_NO):
            cost = fill.price * fill.size + fill.fee
            if self._auto_merge:
                target_side = (
                    PositionSide.YES if fill.side == OrderSide.BUY_YES else PositionSide.NO
                )
                yes_after = self._portfolio.yes_position(fill.market_id).shares + (
                    fill.size if target_side == PositionSide.YES else 0.0
                )
                no_after = self._portfolio.no_position(fill.market_id).shares + (
                    fill.size if target_side == PositionSide.NO else 0.0
                )
                cost -= min(yes_after, no_after)
            if self._portfolio._cash < cost:
                self._cash_rejected += 1
                raise ValueError("Insufficient cash")
            # Record when settlement completes (tokens become sellable)
            if self._settlement_delay_ms > 0:
                self._settled_at[fill.market_id] = fill.timestamp + self._settlement_delay_ms
        # Apply to portfolio — may also raise ValueError for insufficient shares
        self._portfolio.apply_fill(fill)

        # CTF auto-merge: redeem any matched YES+NO pairs back to cash at $1 each.
        if self._auto_merge:
            matched = min(
                self._portfolio.yes_position(fill.market_id).shares,
                self._portfolio.no_position(fill.market_id).shares,
            )
            if matched > 0:
                self._portfolio.merge(fill.market_id, matched)

        order.fills.append(fill)
        filled = order.filled_size + fill.size
        order.filled_size = filled
        order.total_fees = order.total_fees + fill.fee

        total_cost = sum(f.price * f.size for f in order.fills)
        total_filled = sum(f.size for f in order.fills)
        order.avg_fill_price = total_cost / total_filled

        if filled >= order.size - _EPS_SHARE:
            order.status = OrderStatus.FILLED
            self._open_orders = [o for o in self._open_orders if o.id != order.id]
            self._fill_sim.unregister_order(order.id)
        else:
            order.status = OrderStatus.PARTIALLY_FILLED

        self._strategy.on_fill(self._ctx, self._current_market, fill)  # type: ignore[arg-type]

    def _expire_orders(self) -> None:
        remaining: list[Order] = []
        for order in self._open_orders:
            if (
                order.cancel_after is not None
                and self._current_time >= order.cancel_after
            ):
                order.status = OrderStatus.EXPIRED
                self._fill_sim.unregister_order(order.id)
            else:
                remaining.append(order)
        self._open_orders = remaining

    def _process_event(self, event: SnapshotEvent | DeltaEvent | TradeEvent, book: OrderBook, market: Market, first_book_seen: bool) -> bool:
        """Process a single event. Returns True if this was the first book event."""
        self._current_market = market
        self._current_book = book
        self._current_time = event.t
        self._books[market.id] = book
        self._market_objs[market.id] = market
        is_first = False

        self._activate_pending_orders(market_id=market.id)

        if isinstance(event, TradeEvent):
            self._try_fill_limit_orders(event)
            self._strategy.on_trade(self._ctx, market, book, event)
        elif isinstance(event, (SnapshotEvent, DeltaEvent)):
            if isinstance(event, DeltaEvent):
                self._fill_sim.notify_delta(market.id, event.price, event.size, event.side)
            else:
                self._fill_sim.notify_snapshot(market.id, book)
            if not first_book_seen:
                self._strategy.on_market_start(self._ctx, market, book)
                is_first = True
            self._strategy.on_book(self._ctx, market, book)

        self._expire_orders()
        self._portfolio.mark_to_market(market.id, book)

        if isinstance(event, SnapshotEvent):
            equity = self._portfolio.equity
            self._equity_curve.append({
                "t": event.t,
                "market_id": market.id,
                "cash": self._portfolio.cash,
                "equity": equity,
                "pnl": equity - self._portfolio.initial_cash,
            })

        return is_first

    def _finalize_market(self, market: Market) -> None:
        self._strategy.on_market_end(self._ctx, market)
        self.cancel_all_orders(market_id=market.id)

        if market.status == "resolved" and market.winning_outcome_index is not None:
            timestamp = market.resolved_at or market.close_time or self._current_time
            series_id = self._market_series.get(market.id)
            record = self._portfolio.settle_market(market, timestamp, series_id=series_id)
            if record is not None:
                self._settlements.append(record)

        made = self._portfolio.market_result(market.id)
        if made is not None:
            self._n_traded += 1
            if made["pnl"] > made["fees"]:
                self._n_wins += 1

        self._books.pop(market.id, None)
        # Surface running stats on the progress bar (once per finalized market).
        init = self._portfolio.initial_cash
        pnl = self._portfolio.equity - init
        self._reporter.set_stats(
            pnl=pnl,
            ret=(pnl / init if init else 0.0),
            win_rate=(self._n_wins / self._n_traded if self._n_traded else None),
        )

    def _run_merged(
        self,
        streams: list[Iterator[tuple[Market, HistoryEvent, OrderBook]]],
    ) -> None:
        first_book_seen: set[str] = set()
        active: dict[str, Market] = {}  # grouping_key → current Market
        finalized: set[str] = set()  # market IDs already finalized

        streams = _prewarm_streams(streams)

        for market, event, book in merge_streams(streams):
            self._reporter.consumed(market.id, 1)
            # Skip events for markets already finalized (past close_time)
            if market.id in finalized:
                continue

            # Fire any pending orders whose activate_at falls strictly before
            # this event. They price against the live book at their own
            # activate_at — which, between events, is the most-recently-emitted
            # per-market book.
            self._drain_pending_before(event.t)

            key = self._market_group.get(market.id, market.id)

            # Market transition: previous market in this slot ended
            prev = active.get(key)
            if prev is not None and prev.id != market.id:
                self._finalize_market(prev)
                finalized.add(prev.id)
            active[key] = market

            if self._auto_fees:
                self._fill_sim._fee_model = self._market_fees(market)

            seen = market.id in first_book_seen
            if self._process_event(event, book, market, seen):
                first_book_seen.add(market.id)
            elif not seen and isinstance(event, (SnapshotEvent, DeltaEvent)):
                first_book_seen.add(market.id)

            # Finalize markets that have passed their close_time
            expired = [
                k for k, m in active.items()
                if m.close_time and self._current_time >= m.close_time
                and m.id not in finalized
            ]
            for k in expired:
                self._finalize_market(active[k])
                finalized.add(active[k].id)
                del active[k]

        # Finalize remaining
        for m in active.values():
            if m.id not in finalized:
                self._finalize_market(m)

    def _make_market_stream(
        self,
        client: Any,
        markets: list[Market],
        *,
        after: Any = None,
        before: Any = None,
    ) -> Iterator[tuple[Market, HistoryEvent, OrderBook]]:
        """Stream events from a chronological chain of time-disjoint markets.

        While market[i] is being consumed, market[i+1]'s prefetcher is
        already running so the inter-market network round-trip is
        hidden behind the previous market's tail. The first prefetcher
        starts lazily on first ``next()`` so constructing many streams
        back-to-back doesn't stampede the API.

        Per-market query bounds are clamped to the market's lifetime
        ``[open_time, close_time)`` intersected with the user window so the
        streaming endpoint never returns post-close stale events for one
        market or pre-open events that belong to a neighbouring market.
        Without this clamp, multi-market backtests over a window wider than
        any single market's lifetime see different events in streaming vs
        bulk modes — bulk's parquet is naturally bounded by ``close_time``
        but the streaming endpoint honours the user-supplied ``before``
        verbatim.
        """
        if not markets:
            return

        history_params: dict[str, Any] = {}
        if self._config.include_trades:
            history_params["include_trades"] = True
        if self._compact_mode:
            history_params["coalesce"] = True

        reporter = self._reporter
        user_after_ms = _coerce_timestamp(after)
        user_before_ms = _coerce_timestamp(before)

        def _make_prefetcher(market: Market) -> PrefetchedIterator:
            # Clamp per-market query bounds to ``[open_time, close_time)`` ∩
            # ``[user.after, user.before)``. Snapshot anchor lookup is still
            # extended ``_ANCHOR_LOWER_MARGIN_MS`` past ``open_time`` server-
            # side, so a pre-open anchor is still picked up.
            eff_after, eff_before = _stream_window(market, user_after_ms, user_before_ms)
            history = client.orderbook.history(
                market.id,
                after=None if eff_after is None else eff_after - 1,  # the route's after is exclusive
                before=eff_before,
                **history_params,
            )
            mid = market.id
            return PrefetchedIterator(
                history,
                on_fetched=lambda n, mid=mid: reporter.fetched(mid, n),
                on_done=lambda mid=mid: reporter.market_fetch_done(mid),
            )

        def _start(market: Market) -> PrefetchedIterator | None:
            return None if self._outside_window(market) else _make_prefetcher(market).start()

        current = _start(markets[0])
        next_prefetcher: PrefetchedIterator | None = None
        try:
            for i, market in enumerate(markets):
                # Prime market[i+1] before consuming market[i] so the next
                # market's first page is fetched in parallel.
                if i + 1 < len(markets):
                    next_prefetcher = _start(markets[i + 1])

                reporter.market_started(market.id, market.id)
                if current is None:
                    self._record_skip(market, _WINDOW_SKIP)
                    reporter.market_finished(market.id)
                    current, next_prefetcher = next_prefetcher, None
                    continue
                replay = OrderBookReplay(
                    current, market_id=market.id, platform=market.platform,
                    lazy_deltas=self._lazy_book,
                )
                eff_after, eff_before = _stream_window(market, user_after_ms, user_before_ms)
                yielded = False
                try:
                    for event, book in replay:
                        if eff_before is not None and event.t >= eff_before:
                            break
                        if eff_after is not None and event.t < eff_after:
                            # Silent replay: the anchor snapshot and any
                            # pre-open events seed the book; the strategy
                            # sees nothing before the market's window.
                            continue
                        yielded = True
                        yield market, event, book
                except ExportNotReadyError as exc:
                    self._record_skip(market, _export_skip_reason(exc.export_status, market))
                except StoreUnavailableError:
                    self._record_skip(market, "history store unavailable")
                except HistoryWindowError as exc:
                    self._window_skip(market, exc, user_before_ms)
                if not yielded and market.id not in self._skipped:
                    self._record_skip(market, "no events in window")
                reporter.market_finished(market.id)

                current = next_prefetcher
                next_prefetcher = None
        finally:
            # Generator close mid-iteration: stop any prefetchers we still own.
            # ``current`` is normally cleaned up by OrderBookReplay's iterator
            # finalization, but if we never even started its replay (e.g. early
            # return on empty markets) we still need to shut its thread down.
            if current is not None:
                current.close()
            if next_prefetcher is not None:
                next_prefetcher.close()

    def _make_file_stream(
        self,
        markets: list[Market],
        data_dir: str,
        *,
        after_ms: int | None = None,
        before_ms: int | None = None,
    ) -> Iterator[tuple[Market, HistoryEvent, OrderBook]]:
        """Read market history from local Parquet files instead of the API.

        Applies the same ``[after, before)`` half-open window as the streaming
        path: events with ``t < after_ms`` are silently replayed through
        ``OrderBookReplay`` so the book is fully seeded; events with
        ``t >= before_ms`` halt the per-market stream. The first event yielded
        is therefore guaranteed to come with a book that reflects every prior
        snapshot and delta — matching the streaming endpoint's anchor-then-
        replay semantics.

        Missing parquets stay non-fatal: collector downtime can leave gaps,
        and a backtest should still run on the markets it has data for.

        The end is clamped per market like the streaming path, so bulk and
        streaming replays see the same events.
        """
        reporter = self._reporter
        dir_path = Path(data_dir)
        resolved = [(m, self._resolve_history_file(dir_path, m.id)) for m in markets]
        # Missing files are skipped silently here; they were already counted and
        # logged once up-front by _prelog_file_skips (before the progress bar).
        for market, path in resolved:
            if path is None:
                continue
            # The same window the streaming path requests from the server:
            # the parquet carries pre-open rows and the post-close tail.
            eff_after, eff_before = _stream_window(market, after_ms, before_ms)
            events = _iter_history_parquet(path, after_ms=eff_after, before_ms=eff_before)
            reporter.market_started(market.id, market.id)
            replay = OrderBookReplay(
                events, market_id=market.id, platform=market.platform,
                lazy_deltas=self._lazy_book,
            )
            yielded = False
            for event, book in replay:
                if eff_before is not None and event.t >= eff_before:
                    break
                if eff_after is not None and event.t < eff_after:
                    # Silent replay: book state advances inside ``replay``;
                    # we just don't yield this pre-window event to the engine.
                    continue
                yielded = True
                yield market, event, book
            if not yielded:
                self._record_skip(market, "no events in window")
            reporter.market_finished(market.id)

    def get_reference_price(self, symbol: str | None, at_time: int) -> float | None:
        if symbol is None:
            return None
        if symbol not in self._ref_prices:
            self._load_reference_prices_for(symbol)
        prices = self._ref_prices.get(symbol)
        if not prices:
            return None
        # Each entry is a price at the time it became known (a candle close
        # is stamped at the last millisecond of its bucket, like a bar's
        # close_time).
        # Return the most recent one at or before at_time.
        idx = bisect.bisect_right(prices, (at_time, float("inf"))) - 1
        if idx < 0:
            return None
        ts, price = prices[idx]
        # Prices from data_dir files answer only inside the span one file
        # covers, so a market outside every file gets None, not a stale price.
        spans = self._ref_spans.get(symbol)
        if spans is not None and not any(
            lo <= ts and at_time <= hi + _REFERENCE_LOOKBACK_MS for lo, hi in spans
        ):
            return None
        return price

    # Tick engines fetch the reference ticks a data_dir is missing; the alpha
    # engine reads candles instead when the files fall short.
    _REF_DOWNLOAD = True

    def _reference_needs(self, symbol: str) -> list[tuple[int, int]]:
        """The replayed markets' windows on ``symbol``, touching ones merged."""
        after_ms = _coerce_timestamp(self._ref_load_ctx.get("after"))
        before_ms = _coerce_timestamp(self._ref_load_ctx.get("before"))
        spans = []
        for m in self._resolved_markets.values():
            if m.underlying != symbol or m.id in self._skipped:
                continue
            lo, hi = _effective_window(m, after_ms, before_ms)
            if lo is not None and hi is not None and lo < hi:
                spans.append((lo, hi))
        merged: list[tuple[int, int]] = []
        for lo, hi in sorted(spans):
            if merged and lo <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
            else:
                merged.append((lo, hi))
        return merged

    _REF_RESOLUTION_DEFAULT = "1m"
    _REF_RESOLUTION_MS = {
        "1s": 1_000, "5s": 5_000, "10s": 10_000, "30s": 30_000,
        "1m": 60_000, "5m": 300_000, "15m": 900_000,
        "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000,
    }

    def _load_reference_prices_for(self, symbol: str) -> None:
        """Synchronously load reference prices for one symbol on first
        request. After this returns ``self._ref_prices[symbol]`` is
        fully populated and subsequent lookups are binary-search cache
        hits. Strategies that never call ``ctx.reference_price()`` skip
        this entirely.
        """
        ctx = self._ref_load_ctx
        data_dir = ctx.get("data_dir")
        client = ctx.get("client")
        if data_dir is not None:
            path = Path(data_dir)
            needs = self._reference_needs(symbol)
            failed = None
            if client is not None and self._REF_DOWNLOAD:
                for lo, hi in needs:
                    try:
                        client.exports._ensure_reference(path, symbol, lo, hi)
                    except Exception as exc:
                        failed = exc
            files = reference_files(path, symbol)
            # Files that leave a replayed market uncovered fall back to
            # candles when a client can fetch them.
            if files and (client is None or not any(reference_gaps(files, lo, hi) for lo, hi in needs)):
                loaded: list[tuple[int, float]] = []
                for _, _, ref_path in files:
                    table = pq.read_table(ref_path, columns=["timestamp", "price"])
                    ts_col = table.column("timestamp").to_pylist()
                    loaded += zip(ts_col, (float(v) for v in table.column("price").to_pylist()))
                if len(files) > 1:
                    loaded.sort(key=lambda p: p[0])
                self._ref_prices[symbol] = loaded
                self._ref_spans[symbol] = [(lo, hi) for lo, hi, _ in files]
                return
            if failed is not None and client is not None and self._announce and not self._ref_warned:
                self._ref_warned = True
                _prep_status(
                    f"Reference trades download for {symbol} failed ({failed}); "
                    f"reference prices come from {ctx.get('resolution') or self._REF_RESOLUTION_DEFAULT} candles instead"
                )
        if client is not None:
            # Use the union of the user's window and the registered markets'
            # open/close range — book reconstruction can yield events at the
            # anchor snapshot's timestamp, which may be before `after`.
            bounds = self._underlying_bounds.get(symbol)
            after_in = _coerce_timestamp(ctx.get("after"))
            before_in = _coerce_timestamp(ctx.get("before"))
            if bounds:
                eff_after = bounds[0] if after_in is None else min(after_in, bounds[0])
                eff_before = bounds[1] if before_in is None else max(before_in, bounds[1])
            else:
                eff_after, eff_before = after_in, before_in
            if eff_after is not None and eff_before is not None:
                resolution = ctx.get("resolution") or self._REF_RESOLUTION_DEFAULT
                bucket_ms = self._REF_RESOLUTION_MS.get(resolution, 60_000)
                est_total = max(1, (eff_before - eff_after) // bucket_ms)
                self._reporter.download_started(
                    f"{symbol} reference ({resolution})", est_total,
                )
                prices: list[tuple[int, float]] = []
                for candle in client.reference.candles(
                    symbol, after=eff_after - bucket_ms, before=eff_before,
                    resolution=resolution, limit=5000,
                ):
                    # The API labels a bucket by its start; its close is only
                    # known at its end. Stamp it at the bucket's last
                    # millisecond, where a close bar of the same bucket sits.
                    prices.append((candle.timestamp + bucket_ms - 1, candle.close))
                    self._reporter.download_progress(len(prices))
                self._reporter.download_finished()
                self._ref_prices[symbol] = prices
                return
        raise ValueError(
            f"Cannot load reference prices for {symbol}. "
            f"Use client.exports.download_series() or pass a data_dir."
        )

    def _register_market(self, market: Market) -> None:
        self._resolved_markets[market.id] = market
        self._market_underlying[market.id] = market.underlying
        if market.underlying and (market.open_time or market.close_time):
            sym = market.underlying
            prev = self._underlying_bounds.get(sym)
            lo = market.open_time or market.close_time
            hi = market.close_time or market.open_time
            if prev is None:
                self._underlying_bounds[sym] = (lo, hi)
            else:
                self._underlying_bounds[sym] = (min(prev[0], lo), max(prev[1], hi))

    def _build_result(self) -> BacktestResult:
        self._announce_unreported_skips()
        self._fill_target_coverage()
        return BacktestResult(
            portfolio=self._portfolio,
            orders=self._orders,
            settlements=self._settlements,
            market_series=self._market_series,
            equity_curve=self._equity_curve,
            cash_rejected=self._cash_rejected,
            config=self._config,
            targets=dict(self._targets),
            market_names={mid: m.question for mid, m in self._market_objs.items()},
            skipped=list(self._skipped.values()),
            coverage=dict(self._coverage),
        )

    def _capture_targets(
        self,
        id: str | list[str],
        *,
        after: Any = None,
        before: Any = None,
        data_dir: str | None = None,
    ) -> None:
        self._targets = {
            "id": id,
            "after": _coerce_timestamp(after),
            "before": _coerce_timestamp(before),
            "data_dir": data_dir,
        }



class BacktestEngine(_EngineCore):
    def run(
        self,
        client: Any,
        id: str | list[str],
        *,
        after: Any = None,
        before: Any = None,
        data_dir: str | None = None,
        reference_resolution: str | None = None,
        announce: bool = True,
        label: str | None = None,
        subtype: str | None = None,
        **params: Any,
    ) -> BacktestResult:
        # ``announce`` gates the resolution-phase status lines so a multi-strategy
        # run (which replays the same targets once per strategy) logs them once.
        # ``label`` names this run's "Backtesting" bar (multi-strategy runs).
        self._capture_targets(id, after=after, before=before, data_dir=data_dir)
        self._announce = announce
        self._window = (after, before)
        # Reference prices are fetched lazily by get_reference_price() on
        # first call — strategies that don't query them pay zero cost.
        # Loaders run on background threads so the engine never blocks.
        self._ref_load_ctx = {
            "client": client, "data_dir": data_dir,
            "after": after, "before": before,
            "resolution": reference_resolution,
        }

        # Pre-coerce the user's window so both stream paths apply identical
        # half-open ``[after, before)`` filtering.
        after_ms = _coerce_timestamp(after)
        before_ms = _coerce_timestamp(before)

        def _stream(markets: list[Market]) -> Iterator[tuple[Market, HistoryEvent, OrderBook]]:
            if data_dir is not None:
                return self._make_file_stream(
                    markets, data_dir, after_ms=after_ms, before_ms=before_ms,
                )
            return self._make_market_stream(client, markets, after=after, before=before)

        replay = data_dir is not None

        if isinstance(id, list):
            if subtype is not None:
                raise ValueError(
                    "subtype= is only supported for a single series target, not a list."
                )
            if announce:
                _prep_status(f"Resolving {len(id)} target(s)…")
            streams, n_markets, all_markets = self._resolve_list(
                client, id, after=after, before=before, data_dir=data_dir,
                announce=announce, **params,
            )
            self._maybe_autodownload(client, id, markets=all_markets, after=after, before=before, data_dir=data_dir)
            if data_dir is not None:
                n_markets = self._prelog_file_skips(all_markets, data_dir, announce=announce)
            with self._with_reporter(n_markets, replay=replay, label=label):
                self._run_merged(streams)
            return self._build_result()

        # 1. Try as a market UUID
        try:
            market = client.markets.get(id)
            self._market_series[market.id] = market.series_id or market.id
            self._register_market(market)
            self._direct_targets.add(market.id)
            kept = self._keep_covered([market], after=after, before=before, announce=announce)
            self._maybe_autodownload(client, id, markets=kept, after=after, before=before, data_dir=data_dir)
            n_one = (
                self._prelog_file_skips(kept, data_dir, announce=announce)
                if data_dir is not None else len(kept)
            )
            with self._with_reporter(n_one, replay=replay, label=label):
                self._run_merged([_stream(kept)])
            return self._build_result()
        except NotFoundError:
            pass

        # 2. Try as a series
        try:
            series = client.series.get(id)
            self._target_series[str(id)] = series.id
        except NotFoundError:
            series = None

        if series is not None:
            # Rolling series stay a single sequential chain (one nature, one
            # market live at a time) — unchanged unless a subtype is forced.
            if series.is_rolling and subtype is None:
                if announce:
                    _prep_status(f"Resolving markets in '{series.title}'…")
                markets = list(client.series.walk(id, after=after, before=before, **params))
                for m in markets:
                    self._market_series[m.id] = series.id
                    self._market_group[m.id] = series.id
                    self._register_market(m)
                markets = self._keep_covered(markets, after=after, before=before, announce=announce)
                if not markets:
                    self._empty_series_coverage(client, id, after, before)
                self._maybe_autodownload(client, id, markets=markets, after=after, before=before, data_dir=data_dir)
                n_markets = (
                    self._prelog_file_skips(markets, data_dir, announce=announce)
                    if data_dir is not None else len(markets)
                )
                with self._with_reporter(n_markets, replay=replay, label=label):
                    self._run_merged([_stream(markets)])
                return self._build_result()

            # Everything else resolves to one or more time-disjoint lanes:
            #   explicit subtype  -> that cohort
            #   structured series -> the strike surface (unchanged)
            #   otherwise         -> infer the cohort by subtype (raises if the
            #                        series mixes several natures, e.g. sports)
            if subtype is not None:
                if announce:
                    _prep_status(f"Resolving '{subtype}' markets in '{series.title}'…")
                lanes = self._resolve_cohort(
                    client, id, series, subtype, after=after, before=before, **params,
                )
            elif series.structured_type:
                if announce:
                    _prep_status(f"Resolving strikes in '{series.title}'…")
                lanes = self._resolve_structured(
                    client, id, series, after=after, before=before, **params,
                )
            else:
                if announce:
                    _prep_status(f"Resolving markets in '{series.title}'…")
                lanes = self._resolve_cohort(
                    client, id, series, None, after=after, before=before, **params,
                )

            lanes = [
                self._keep_covered(lane, after=after, before=before, announce=announce)
                for lane in lanes
            ]
            if not any(lanes):
                self._empty_series_coverage(client, id, after, before)
            n_markets = sum(len(lane) for lane in lanes)
            streams = [_stream(lane) for lane in lanes]
            markets = [m for lane in lanes for m in lane]
            # Download only the cohort's bet type: the one asked for, or the
            # one every inferred cohort market carries. A structured series
            # is its whole strike surface and is never narrowed.
            bet_type = subtype
            if bet_type is None and not series.structured_type:
                kinds = {m.subtype for m in markets}
                bet_type = kinds.pop() if len(kinds) == 1 else None
            self._maybe_autodownload(
                client, id, markets=markets, after=after, before=before,
                data_dir=data_dir, subtype=bet_type,
            )
            if data_dir is not None:
                n_markets = self._prelog_file_skips(markets, data_dir, announce=announce)
            with self._with_reporter(n_markets, replay=replay, label=label):
                self._run_merged(streams)
            return self._build_result()

        # 3. Fallback: condition ID
        found = client.markets.list(condition_id=id).to_list()
        if found:
            self._market_series[found[0].id] = found[0].series_id or found[0].id
            self._register_market(found[0])
            self._direct_targets.add(found[0].id)
            kept = self._keep_covered([found[0]], after=after, before=before, announce=announce)
            self._maybe_autodownload(client, id, markets=kept, after=after, before=before, data_dir=data_dir)
            n_one = (
                self._prelog_file_skips(kept, data_dir, announce=announce)
                if data_dir is not None else len(kept)
            )
            with self._with_reporter(n_one, replay=replay, label=label):
                self._run_merged([_stream(kept)])
            return self._build_result()

        raise NotFoundError(404, "NOT_FOUND", f"No market or series found for '{id}'")

    def _resolve_list(
        self,
        client: Any,
        ids: list[str],
        *,
        after: Any = None,
        before: Any = None,
        data_dir: str | None = None,
        announce: bool = True,
        **params: Any,
    ) -> tuple[list[Iterator[tuple[Market, HistoryEvent, OrderBook]]], int, list[Market]]:
        after_ms = _coerce_timestamp(after)
        before_ms = _coerce_timestamp(before)

        def _stream(markets: list[Market]) -> Iterator[tuple[Market, HistoryEvent, OrderBook]]:
            if data_dir is not None:
                return self._make_file_stream(
                    markets, data_dir, after_ms=after_ms, before_ms=before_ms,
                )
            return self._make_market_stream(client, markets, after=after, before=before)

        streams: list[Iterator[tuple[Market, HistoryEvent, OrderBook]]] = []
        all_markets: list[Market] = []
        for item_id in ids:
            # Try market UUID
            try:
                market = client.markets.get(item_id)
                self._market_series[market.id] = market.series_id or market.id
                self._register_market(market)
                self._direct_targets.add(market.id)
                kept = self._keep_covered([market], after=after, before=before, announce=announce)
                streams.append(_stream(kept))
                all_markets.extend(kept)
                continue
            except NotFoundError:
                pass

            # Try series
            series = client.series.get(item_id)
            self._target_series[str(item_id)] = series.id
            if series.structured_type:
                lanes = self._resolve_structured(
                    client, item_id, series, after=after, before=before, **params,
                )
                lanes = [
                    self._keep_covered(lane, after=after, before=before, announce=announce)
                    for lane in lanes
                ]
                if not any(lanes):
                    self._empty_series_coverage(client, item_id, after, before)
                streams.extend(_stream(lane) for lane in lanes)
                for lane in lanes:
                    all_markets.extend(lane)
            elif series.is_rolling:
                markets = list(client.series.walk(item_id, after=after, before=before, **params))
                for m in markets:
                    self._market_series[m.id] = series.id
                    self._market_group[m.id] = series.id
                    self._register_market(m)
                markets = self._keep_covered(markets, after=after, before=before, announce=announce)
                if not markets:
                    self._empty_series_coverage(client, item_id, after, before)
                streams.append(_stream(markets))
                all_markets.extend(markets)
            else:
                raise ValueError(
                    f"Series '{series.title}' is neither rolling nor structured."
                )

        return streams, len(all_markets), all_markets

    def _resolve_structured(
        self,
        client: Any,
        series_id: str,
        series: Any,
        *,
        after: Any = None,
        before: Any = None,
        **params: Any,
    ) -> list[list[Market]]:
        """Resolve a structured series into time-disjoint market lanes.

        Each lane is a chain of non-overlapping markets that becomes
        one stream. With overlapping markets (typical for structured
        products), this collapses N markets into K = peak-concurrency
        lanes, bounding the prefetcher count to actual data concurrency.
        """
        # Markets are selected by their own life, as on the rolling walk
        # (an event's dates can differ from its markets'), but with the
        # bounds included: a market can hold books at its listed close.
        all_markets: list[Market] = list(client.series._markets_in_window(
            series.id, after=after, before=before, inclusive=True, **params,
        ))
        for m in all_markets:
            self._market_series[m.id] = series.id
            self._register_market(m)

        lanes = _pack_into_lanes(all_markets)
        # Mark all markets in a lane as belonging to the same group so
        # per-lane finalisation in ``_run_merged`` finalises the
        # outgoing market promptly when the next in the lane fires.
        for i, lane in enumerate(lanes):
            lane_key = f"lane:{series.id}:{i}"
            for m in lane:
                self._market_group[m.id] = lane_key
        return lanes

    def _resolve_cohort(
        self,
        client: Any,
        series_id: str,
        series: Any,
        subtype: str | None,
        *,
        after: Any = None,
        before: Any = None,
        **params: Any,
    ) -> list[list[Market]]:
        """Resolve a ``(series, subtype)`` cohort into time-disjoint lanes.

        A cohort is the set of markets in a series sharing one contract nature
        (``subtype``), so one strategy applies uniformly across them. Mirrors
        ``_resolve_structured`` but selects markets by subtype instead of
        unpacking a strike surface, so it covers sports and any other series
        whose markets span several natures.

        ``subtype=None`` means infer: if the series has exactly one
        backtestable subtype, use it; otherwise raise and list the choices so
        callers never silently mix natures. The subtype filter is also applied
        client-side, so it is correct whether or not the server narrows by it.
        """
        after_ms = _coerce_timestamp(after) if after is not None else None
        before_ms = _coerce_timestamp(before) if before is not None else None

        list_params = dict(params)
        if subtype is not None:
            list_params["subtype"] = subtype
        markets = client.markets.list(series_id=series_id, **list_params).to_list()

        if subtype is None:
            available = sorted(
                {m.subtype for m in markets if m.subtype and m.subtype != "rest"}
            )
            if len(available) > 1:
                raise ValueError(
                    f"Series '{series.title}' has multiple subtypes; pass "
                    f"subtype=… (available: {', '.join(available)})."
                )
            subtype = available[0] if available else None

        selected: list[Market] = []
        for m in markets:
            if subtype is not None and m.subtype != subtype:
                continue
            if after_ms is not None and m.close_time and m.close_time < after_ms:
                continue
            if before_ms is not None and m.open_time and m.open_time > before_ms:
                continue
            self._market_series[m.id] = series.id
            self._register_market(m)
            selected.append(m)

        lanes = _pack_into_lanes(selected)
        for i, lane in enumerate(lanes):
            lane_key = f"cohort:{series.id}:{subtype}:{i}"
            for m in lane:
                self._market_group[m.id] = lane_key
        return lanes


def run_strategies(
    client: Any,
    strategies: list[Strategy],
    config: BacktestConfig | AlphaConfig,
    id: str | list[str],
    *,
    labels: list[str] | None = None,
    after: Any = None,
    before: Any = None,
    data_dir: str | None = None,
    **params: Any,
) -> MultiBacktestResult:
    """Backtest several strategies over the same targets, one run each.

    Each strategy gets an independent engine (its own portfolio, orders, and
    settlements) replaying the same window, so the results are directly
    comparable. Returns a :class:`MultiBacktestResult` that overlays them.
    """
    if not strategies:
        raise ValueError("Pass at least one strategy.")
    if labels is not None and len(labels) != len(strategies):
        raise ValueError(
            f"labels length ({len(labels)}) must match strategies length "
            f"({len(strategies)})."
        )
    # Name each run's "Backtesting" bar so concurrent strategies are
    # distinguishable; fall back to the MultiBacktestResult default.
    bar_labels = labels or [f"strategy {i + 1}" for i in range(len(strategies))]
    # Every strategy replays the same targets, so the resolution-phase status
    # lines are identical — announce them once (first strategy) and stay quiet
    # for the rest.
    engine_cls = AlphaBacktestEngine if isinstance(config, AlphaConfig) else BacktestEngine
    results = [
        engine_cls(strategy, config).run(
            client, id, after=after, before=before, data_dir=data_dir,
            announce=(i == 0), label=bar_labels[i], **params,
        )
        for i, strategy in enumerate(strategies)
    ]
    return MultiBacktestResult(results, labels=labels)


class AsyncBacktestEngine(_EngineCore):
    async def run(
        self,
        client: Any,
        id: str | list[str],
        *,
        after: Any = None,
        before: Any = None,
        data_dir: str | None = None,
        reference_resolution: str | None = None,
        subtype: str | None = None,
        **params: Any,
    ) -> BacktestResult:
        self._capture_targets(id, after=after, before=before, data_dir=data_dir)
        self._window = (after, before)
        # Async path supports parquet-only reference loading (no API
        # fallback — the sync iterator can't be driven from an async hook).
        # get_reference_price() loads on first call.
        self._ref_load_ctx = {
            "client": None, "data_dir": data_dir,
            "after": after, "before": before,
            "resolution": reference_resolution,
        }
        self._async_client = client

        if isinstance(id, list):
            if subtype is not None:
                raise ValueError(
                    "subtype= is only supported for a single series target, not a list."
                )
            streams, n_markets = await self._resolve_list(client, id, after=after, before=before, **params)
            with self._with_reporter(n_markets):
                await self._run_merged(streams)
            return self._build_result()

        # 1. Try as a market UUID
        try:
            market = await client.markets.get(id)
            self._market_series[market.id] = market.series_id or market.id
            self._register_market(market)
            self._direct_targets.add(market.id)
            kept = self._keep_covered([market], after=after, before=before)
            with self._with_reporter(len(kept)):
                await self._run_merged([self._async_make_market_stream(client, kept, after=after, before=before)])
            return self._build_result()
        except NotFoundError:
            pass

        # 2. Try as a series
        try:
            series = await client.series.get(id)
            self._target_series[str(id)] = series.id
        except NotFoundError:
            series = None

        if series is not None:
            if series.is_rolling and subtype is None:
                markets = []
                async for m in client.series.walk(id, after=after, before=before, **params):
                    markets.append(m)
                for m in markets:
                    self._market_series[m.id] = series.id
                    self._market_group[m.id] = series.id
                    self._register_market(m)
                markets = self._keep_covered(markets, after=after, before=before)
                if not markets:
                    await self._async_empty_series_coverage(client, id, after, before)
                with self._with_reporter(len(markets)):
                    await self._run_merged([self._async_make_market_stream(client, markets, after=after, before=before)])
                return self._build_result()

            if subtype is not None:
                lanes = await self._async_resolve_cohort(
                    client, id, series, subtype, after=after, before=before, **params,
                )
            elif series.structured_type:
                lanes = await self._async_resolve_structured(
                    client, id, series, after=after, before=before, **params,
                )
            else:
                lanes = await self._async_resolve_cohort(
                    client, id, series, None, after=after, before=before, **params,
                )

            lanes = [self._keep_covered(lane, after=after, before=before) for lane in lanes]
            if not any(lanes):
                await self._async_empty_series_coverage(client, id, after, before)
            n_markets = sum(len(lane) for lane in lanes)
            streams = [
                self._async_make_market_stream(client, lane, after=after, before=before)
                for lane in lanes
            ]
            with self._with_reporter(n_markets):
                await self._run_merged(streams)
            return self._build_result()

        # 3. Fallback: condition ID
        found = await client.markets.list(condition_id=id).to_list()
        if found:
            self._market_series[found[0].id] = found[0].series_id or found[0].id
            self._register_market(found[0])
            self._direct_targets.add(found[0].id)
            kept = self._keep_covered([found[0]], after=after, before=before)
            with self._with_reporter(len(kept)):
                await self._run_merged([self._async_make_market_stream(client, kept, after=after, before=before)])
            return self._build_result()

        raise NotFoundError(404, "NOT_FOUND", f"No market or series found for '{id}'")

    async def _async_empty_series_coverage(self, client: Any, target: str, after: Any, before: Any) -> None:
        """Async twin of ``_empty_series_coverage``."""
        try:
            manifest = await client.exports.download_series(
                target, after=after, before=before, dry_run=True, progress=False,
            )
        except Exception:
            self._note_empty_window(target, None, after, before)
            return
        self._note_empty_window(target, getattr(manifest, "coverage", None), after, before)

    async def _resolve_list(
        self,
        client: Any,
        ids: list[str],
        *,
        after: Any = None,
        before: Any = None,
        **params: Any,
    ) -> tuple[list[AsyncIterator[tuple[Market, HistoryEvent, OrderBook]]], int]:
        streams: list[AsyncIterator[tuple[Market, HistoryEvent, OrderBook]]] = []
        n_markets = 0
        for item_id in ids:
            # Try market UUID
            try:
                market = await client.markets.get(item_id)
                self._market_series[market.id] = market.series_id or market.id
                self._register_market(market)
                self._direct_targets.add(market.id)
                kept = self._keep_covered([market], after=after, before=before)
                streams.append(self._async_make_market_stream(client, kept, after=after, before=before))
                n_markets += len(kept)
                continue
            except NotFoundError:
                pass

            # Try series
            series = await client.series.get(item_id)
            self._target_series[str(item_id)] = series.id
            if series.structured_type:
                lanes = await self._async_resolve_structured(
                    client, item_id, series, after=after, before=before, **params,
                )
                lanes = [self._keep_covered(lane, after=after, before=before) for lane in lanes]
                if not any(lanes):
                    await self._async_empty_series_coverage(client, item_id, after, before)
                streams.extend(
                    self._async_make_market_stream(client, lane, after=after, before=before)
                    for lane in lanes
                )
                n_markets += sum(len(lane) for lane in lanes)
            elif series.is_rolling:
                markets = []
                async for m in client.series.walk(item_id, after=after, before=before, **params):
                    markets.append(m)
                for m in markets:
                    self._market_series[m.id] = series.id
                    self._market_group[m.id] = series.id
                    self._register_market(m)
                markets = self._keep_covered(markets, after=after, before=before)
                if not markets:
                    await self._async_empty_series_coverage(client, item_id, after, before)
                streams.append(self._async_make_market_stream(client, markets, after=after, before=before))
                n_markets += len(markets)
            else:
                raise ValueError(
                    f"Series '{series.title}' is neither rolling nor structured."
                )

        return streams, n_markets

    async def _async_make_market_stream(
        self,
        client: Any,
        markets: list[Market],
        *,
        after: Any = None,
        before: Any = None,
    ) -> AsyncIterator[tuple[Market, HistoryEvent, OrderBook]]:
        """Async version of ``_make_market_stream``.

        Pipelines across market boundaries — see sync version's docstring.
        Per-market query bounds are clamped to ``[open_time, close_time)`` ∩
        the user window for the same reason: streaming and bulk modes must
        see the same per-market events.
        """
        history_params: dict[str, Any] = {}
        if self._config.include_trades:
            history_params["include_trades"] = True
        if self._compact_mode:
            history_params["coalesce"] = True

        reporter = self._reporter
        user_after_ms = _coerce_timestamp(after)
        user_before_ms = _coerce_timestamp(before)

        def _make_prefetcher(market: Market) -> AsyncPrefetchedIterator:
            eff_after, eff_before = _stream_window(market, user_after_ms, user_before_ms)
            history = client.orderbook.history(
                market.id,
                after=None if eff_after is None else eff_after - 1,  # the route's after is exclusive
                before=eff_before,
                **history_params,
            )
            mid = market.id
            return AsyncPrefetchedIterator(
                history,
                on_fetched=lambda n, mid=mid: reporter.fetched(mid, n),
                on_done=lambda mid=mid: reporter.market_fetch_done(mid),
            )

        if not markets:
            return

        def _start(market: Market) -> AsyncPrefetchedIterator | None:
            return None if self._outside_window(market) else _make_prefetcher(market).start()

        current = _start(markets[0])
        next_prefetcher: AsyncPrefetchedIterator | None = None
        try:
            for i, market in enumerate(markets):
                if i + 1 < len(markets):
                    next_prefetcher = _start(markets[i + 1])

                reporter.market_started(market.id, market.id)
                if current is None:
                    self._record_skip(market, _WINDOW_SKIP)
                    reporter.market_finished(market.id)
                    current, next_prefetcher = next_prefetcher, None
                    continue
                replay = AsyncOrderBookReplay(current, market_id=market.id, platform=market.platform)
                eff_after, eff_before = _stream_window(market, user_after_ms, user_before_ms)
                yielded = False
                try:
                    async for event, book in replay:
                        if eff_before is not None and event.t >= eff_before:
                            break
                        if eff_after is not None and event.t < eff_after:
                            continue
                        yielded = True
                        yield market, event, book
                except ExportNotReadyError as exc:
                    self._record_skip(market, _export_skip_reason(exc.export_status, market))
                except StoreUnavailableError:
                    self._record_skip(market, "history store unavailable")
                except HistoryWindowError as exc:
                    self._window_skip(market, exc, user_before_ms)
                if not yielded and market.id not in self._skipped:
                    self._record_skip(market, "no events in window")
                reporter.market_finished(market.id)

                current = next_prefetcher
                next_prefetcher = None
        finally:
            if current is not None:
                await current.close()
            if next_prefetcher is not None:
                await next_prefetcher.close()

    async def _run_merged(  # type: ignore[override]
        self,
        streams: list[AsyncIterator[tuple[Market, HistoryEvent, OrderBook]]],
    ) -> None:
        first_book_seen: set[str] = set()
        active: dict[str, Market] = {}

        # The lookup hook is sync and cannot fetch, so a data_dir gets the
        # reference ticks its replayed markets are missing up front.
        data_dir = self._ref_load_ctx.get("data_dir")
        if data_dir is not None:
            for symbol in {m.underlying for m in self._resolved_markets.values() if m.underlying}:
                for lo, hi in self._reference_needs(symbol):
                    try:
                        await self._async_client.exports._ensure_reference(Path(data_dir), symbol, lo, hi)
                    except Exception:
                        pass

        async for market, event, book in async_merge_streams(streams):
            self._reporter.consumed(market.id, 1)

            # Fire any pending orders scheduled before this event — see the
            # sync ``_run_merged`` for rationale.
            self._drain_pending_before(event.t)

            key = self._market_group.get(market.id, market.id)
            prev = active.get(key)
            if prev is not None and prev.id != market.id:
                self._finalize_market(prev)
            active[key] = market

            if self._auto_fees:
                self._fill_sim._fee_model = self._market_fees(market)

            seen = market.id in first_book_seen
            if self._process_event(event, book, market, seen):
                first_book_seen.add(market.id)
            elif not seen and isinstance(event, (SnapshotEvent, DeltaEvent)):
                first_book_seen.add(market.id)

        for m in active.values():
            self._finalize_market(m)

    async def _async_resolve_structured(
        self,
        client: Any,
        series_id: str,
        series: Any,
        *,
        after: Any = None,
        before: Any = None,
        **params: Any,
    ) -> list[list[Market]]:
        """Resolve a structured series into time-disjoint market lanes.

        See sync ``_resolve_structured`` for the rationale.
        """
        all_markets: list[Market] = [
            m async for m in client.series._markets_in_window(
                series.id, after=after, before=before, inclusive=True, **params,
            )
        ]
        for m in all_markets:
            self._market_series[m.id] = series.id
            self._register_market(m)

        lanes = _pack_into_lanes(all_markets)
        for i, lane in enumerate(lanes):
            lane_key = f"lane:{series.id}:{i}"
            for m in lane:
                self._market_group[m.id] = lane_key
        return lanes

    async def _async_resolve_cohort(
        self,
        client: Any,
        series_id: str,
        series: Any,
        subtype: str | None,
        *,
        after: Any = None,
        before: Any = None,
        **params: Any,
    ) -> list[list[Market]]:
        """Async ``_resolve_cohort``. See the sync version for rationale."""
        after_ms = _coerce_timestamp(after) if after is not None else None
        before_ms = _coerce_timestamp(before) if before is not None else None

        list_params = dict(params)
        if subtype is not None:
            list_params["subtype"] = subtype
        markets = await client.markets.list(series_id=series_id, **list_params).to_list()

        if subtype is None:
            available = sorted(
                {m.subtype for m in markets if m.subtype and m.subtype != "rest"}
            )
            if len(available) > 1:
                raise ValueError(
                    f"Series '{series.title}' has multiple subtypes; pass "
                    f"subtype=… (available: {', '.join(available)})."
                )
            subtype = available[0] if available else None

        selected: list[Market] = []
        for m in markets:
            if subtype is not None and m.subtype != subtype:
                continue
            if after_ms is not None and m.close_time and m.close_time < after_ms:
                continue
            if before_ms is not None and m.open_time and m.open_time > before_ms:
                continue
            self._market_series[m.id] = series.id
            self._register_market(m)
            selected.append(m)

        lanes = _pack_into_lanes(selected)
        for i, lane in enumerate(lanes):
            lane_key = f"cohort:{series.id}:{subtype}:{i}"
            for m in lane:
                self._market_group[m.id] = lane_key
        return lanes


_YEAR_MS = 365 * 86_400_000


class AlphaBacktestEngine(BacktestEngine):
    """Bar-cadence (signal-level) backtest.

    Reuses :class:`BacktestEngine`'s market resolution and ``run()`` skeleton
    verbatim and overrides only the three things that differ: the per-market
    data stream (bars from ``metrics``/``candles`` instead of the L2 firehose),
    the reconcile loop (trade the delta to each market's target), and the result
    metrics (time-series, not per-settlement). The tick engine is untouched.
    """

    _REF_DOWNLOAD = False

    def __init__(self, strategy: Strategy, config: AlphaConfig | None = None) -> None:
        alpha = config or AlphaConfig()
        alpha.validate()
        self._alpha = alpha
        # Close bars come from trades and need no book.
        self._no_book_reason = (
            None if alpha.price == "close"
            else f'{_NO_BOOK} (price="close" replays it from candles)'
        )
        # Map onto a BacktestConfig so _EngineCore's portfolio / fee model /
        # auto-merge setup is reused unchanged. Microstructure knobs are pinned
        # off — they have no meaning at bar cadence.
        bcfg = BacktestConfig(
            initial_cash=alpha.initial_cash,
            fee_model=alpha.fee_model,
            fees=alpha.fees,
            auto_merge=True,                 # net targets reconcile via CTF merge
            slippage_bps=alpha.slippage_bps,
            progress=alpha.progress,
            download_concurrency=alpha.download_concurrency,
            latency_ms=0,
            settlement_delay_ms=0,
            queue_position=False,
            include_trades=False,
        )
        super().__init__(strategy, bcfg)
        self._ctx = AlphaContext(self)
        self._fill = BarFillModel(self._fill_sim._fee_model, slippage_bps=alpha.slippage_bps)
        self._target: dict[str, tuple[str, float]] = {}   # market_id → ("w"|"s", value)
        self._bars: dict[str, Bar] = {}
        self._current_bar: Bar | None = None
        self._current_mid: float = 0.0
        self._client: Any = None            # stashed for offline lazy fetch
        self._n_bars_pending = 0            # markets skipped: bar export still building
        # Bars finer than a minute read a reference at their own cadence.
        if _RESOLUTION_MS[alpha.resolution] < 60_000:
            self._REF_RESOLUTION_DEFAULT = alpha.resolution

    # ── accessors used by AlphaContext ────────────────────────────

    @property
    def current_bar(self) -> Bar:
        return self._current_bar  # type: ignore[return-value]

    def set_target(
        self, market_id: str | None, *,
        shares: float | None = None, weight: float | None = None,
    ) -> None:
        mid = market_id or self._current_market.id  # type: ignore[union-attr]
        self._target[mid] = ("w", float(weight)) if weight is not None else ("s", float(shares))

    # ── data path overrides ───────────────────────────────────────

    def _resolve_compact_mode(self) -> bool:
        return False

    def _maybe_autodownload(self, client, id, *, markets, after, before, data_dir, subtype=None):  # type: ignore[override]
        # Bars are downloaded lazily per market in the file stream. Stash the
        # client so that path can fetch on a cache miss.
        self._client = client

    def _prelog_file_skips(self, markets, data_dir, *, announce=True):  # type: ignore[override]
        # Streaming has nothing to pre-download.
        if data_dir is None:
            return len(markets)
        # Offline: pre-download every market's bar export concurrently (with the
        # "Downloading M/N" bar), then replay from the local cache. The fan-out
        # lives in the exports resource, the bar parallel to the tick path's
        # download_series.
        result = self._client.exports.download_market_bars_batch(
            [m.id for m in markets],
            resolution=self._alpha.resolution,
            price=self._alpha.price,
            data_dir=data_dir,
            concurrency=max(1, self._alpha.download_concurrency),
            progress=self._alpha.progress,
        )
        self._n_bars_pending = len(result.pending)
        by_id = {m.id: m for m in markets}
        for entry in result.pending:
            mid = getattr(entry, "market_id", entry)
            if mid in by_id:
                m = by_id[mid]
                self._record_skip(m, "bar export not built" if m.status == "resolved" else "market not resolved yet")
        for mid, exc in result.outside.items():
            self._window_skip(by_id[mid], exc, _coerce_timestamp(self._window[1]))
        return len(markets)

    def _make_market_stream(self, client, markets, *, after=None, before=None):  # type: ignore[override]
        yield from self._bar_stream(client, markets, after=after, before=before, data_dir=None)

    def _make_file_stream(self, markets, data_dir, *, after_ms=None, before_ms=None):  # type: ignore[override]
        yield from self._bar_stream(
            self._client, markets, after=after_ms, before=before_ms, data_dir=data_dir,
        )

    def _bar_stream(self, client, markets, *, after, before, data_dir):
        from collections import deque
        from concurrent.futures import ThreadPoolExecutor

        res, price = self._alpha.resolution, self._alpha.price
        reporter = self._reporter
        user_after = _coerce_timestamp(after)
        user_before = _coerce_timestamp(before)
        concurrency = max(1, self._alpha.download_concurrency)

        def _load(market):
            eff_after, eff_before = _stream_window(market, user_after, user_before)
            if eff_after is None or eff_before is None or eff_after >= eff_before:
                return market, None, None, []
            if self._outside_window(market):
                self._record_skip(market, _WINDOW_SKIP)
                return market, None, None, []
            try:
                bars = list(self._market_bars(client, market, eff_after, eff_before, res, price, data_dir))
            except HistoryWindowError as exc:
                self._window_skip(market, exc, user_before)
                return market, None, None, []
            return market, eff_after, eff_before, bars

        # Prefetch up to `concurrency` markets ahead so their fetch (streaming) or
        # parquet read (offline) overlaps, but yield in market order so the merge
        # sees exactly the same sequence as the serial version.
        markets_it = iter(markets)
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            window = deque()
            for _ in range(concurrency):
                m = next(markets_it, None)
                if m is None:
                    break
                window.append(pool.submit(_load, m))
            while window:
                market, eff_after, eff_before, bars = window.popleft().result()
                nxt = next(markets_it, None)
                if nxt is not None:
                    window.append(pool.submit(_load, nxt))
                if eff_after is None:
                    continue
                reporter.market_started(market.id, market.id)
                n = 0
                for bar in bars:
                    # Bound by the per-market clamped window so streaming and offline
                    # see exactly the same bars (close_time is exclusive).
                    if bar.t >= eff_before:
                        break
                    if bar.t < eff_after:
                        continue
                    n += 1
                    if n % 256 == 0:
                        reporter.fetched(market.id, 256)
                    yield market, bar, None
                reporter.market_fetch_done(market.id)
                reporter.market_finished(market.id)

    def _market_bars(self, client, market, eff_after, eff_before, res, price, data_dir):
        if data_dir is None:
            return iter_bars(client.orderbook, client.markets, market.id,
                             eff_after, eff_before, resolution=res, price=price)
        # Offline: read the pre-downloaded cache (populated concurrently in
        # _prelog_file_skips). A missing file is a variant that was still building
        # at download time (already counted in _n_bars_pending), so skip it.
        path = bar_file(data_dir, market.id, res, price)
        if not path.exists():
            return iter(())
        return iter_bars_parquet(path, price=price, after_ms=eff_after, before_ms=eff_before)

    # ── reconcile loop ────────────────────────────────────────────

    def _run_merged(self, streams):  # type: ignore[override]
        first_seen: set[str] = set()
        active: dict[str, Market] = {}
        finalized: set[str] = set()
        for market, bar, _ in merge_streams(streams):
            self._reporter.consumed(market.id, 1)
            if market.id in finalized:
                continue
            key = self._market_group.get(market.id, market.id)
            prev = active.get(key)
            if prev is not None and prev.id != market.id:
                self._finalize_market(prev)
                finalized.add(prev.id)
            active[key] = market
            if self._auto_fees:
                self._fill._fee_model = self._market_fees(market)
            self._process_bar(market, bar, market.id in first_seen)
            first_seen.add(market.id)
            expired = [
                k for k, m in active.items()
                if m.close_time and self._current_time >= m.close_time
                and m.id not in finalized
            ]
            for k in expired:
                self._finalize_market(active[k])
                finalized.add(active[k].id)
                del active[k]
        for m in active.values():
            if m.id not in finalized:
                self._finalize_market(m)

        if self._n_bars_pending:
            self._reporter.status(
                f"{self._n_bars_pending} market(s) skipped: bar export not built yet."
            )

    def _process_bar(self, market: Market, bar: Bar, seen: bool) -> None:
        self._current_market = market
        self._current_bar = bar
        self._current_mid = bar.mid
        self._current_time = bar.t
        self._bars[market.id] = bar
        self._market_objs[market.id] = market

        # fill="next": reconcile the standing target against THIS bar before the
        # strategy sees it — i.e. the bar after the one the target was set on.
        if self._alpha.fill == "next":
            self._reconcile(market, bar.mid, bar.t)

        if not seen:
            self._strategy.on_market_start(self._ctx, market, bar)
        self._strategy.on_bar(self._ctx, market, bar)

        # fill="close": reconcile within the same bar (mild look-ahead, opt-in).
        if self._alpha.fill == "close":
            self._reconcile(market, bar.mid, bar.t)

        self._portfolio.mark_to_mid(market.id, bar.mid)
        equity = self._portfolio.equity
        self._equity_curve.append({
            "t": bar.t,
            "market_id": market.id,
            "cash": self._portfolio.cash,
            "equity": equity,
            "pnl": equity - self._portfolio.initial_cash,
        })

    def _reconcile(self, market: Market, mid: float, t: int) -> None:
        target = self._target.get(market.id)
        if target is None or mid <= 0.0 or mid >= 1.0:
            return
        kind, val = target
        if kind == "w":
            equity = self._portfolio.equity
            desired = (val * equity / mid) if val >= 0 else -(abs(val) * equity / (1.0 - mid))
        else:
            desired = val

        pos = self._portfolio.position(market.id)
        if pos.side == PositionSide.YES:
            current = pos.shares
        elif pos.side == PositionSide.NO:
            current = -pos.shares
        else:
            current = 0.0

        delta = desired - current
        if abs(delta) < _EPS_SHARE:
            return
        # Both increases and reductions/flips are a BUY: BUY_NO against a held
        # YES auto-merges to cash (the CTF way the tick portfolio already nets).
        side = OrderSide.BUY_YES if delta > 0 else OrderSide.BUY_NO
        size = abs(delta)
        self._order_counter += 1
        order = Order(
            id=f"reb-{self._order_counter}",
            market_id=market.id,
            side=side,
            order_type=OrderType.MARKET,
            size=size,
            submitted_at=t,
        )
        fill = self._fill.make_fill(order.id, market.id, side, size, mid, t)
        if fill.size <= 0.0:
            return
        try:
            self._apply_fill(order, fill)   # reuses cash check, portfolio, auto-merge, on_fill
        except ValueError:
            return                          # insufficient cash (counted in _apply_fill); skip
        self._orders.append(order)

    # ── result ────────────────────────────────────────────────────

    def _build_result(self) -> BacktestResult:
        self._announce_unreported_skips()
        self._fill_target_coverage()
        res_ms = _RESOLUTION_MS.get(self._alpha.resolution)
        periods_per_year = (_YEAR_MS / res_ms) if res_ms else None
        targets = dict(self._targets)
        targets.update(
            mode="alpha",
            resolution=self._alpha.resolution,
            price=self._alpha.price,
            fill=self._alpha.fill,
        )
        return BacktestResult(
            portfolio=self._portfolio,
            orders=self._orders,
            settlements=self._settlements,
            market_series=self._market_series,
            equity_curve=self._equity_curve,
            cash_rejected=self._cash_rejected,
            config=self._config,
            targets=targets,
            market_names={mid: m.question for mid, m in self._market_objs.items()},
            periods_per_year=periods_per_year,
            skipped=list(self._skipped.values()),
            coverage=dict(self._coverage),
        )
