"""Deterministic software checks; these fixtures are never performance data."""
from __future__ import annotations

from dataclasses import replace

import pytest

from marketlens.backtest._fees import FlatFeeModel
from marketlens.backtest._fills import FillSimulator
from marketlens.backtest._engine import BacktestConfig, BacktestEngine
from marketlens.backtest._types import Order, OrderSide, OrderType
from marketlens.strategies.semantics import (
    ContractSemantics, Interval, propose_interval, verify_implication, verify_partition,
)
from marketlens.strategies.svcca import SVCCAConfig, SVCCAStrategy, _valid_book, _walk
from marketlens.types.orderbook import OrderBook, PriceLevel
from marketlens.types.history import SnapshotEvent
from marketlens.types.market import Market, Outcome


def semantics(mid: str, interval: Interval, **changes) -> ContractSemantics:
    base = ContractSemantics(
        market_id=mid, event_id="event", underlying="WTI", metric="terminal_close",
        units="USD/barrel", contract_type="terminal", observation_at="2026-06-12T20:00:00Z",
        settlement_at="2026-06-12T20:10:00Z", timezone="America/New_York",
        source="CME official final settlement", publication_rule="first official value",
        rounding_rule="cent half up", threshold_interpretation="inclusive exact",
        revision_rule="ignore later revisions",
        cancellation_rule="binary_settlement_preserved", void_rule="no_void_possible",
        dispute_rule="official final only", resolution_rules_hash="sha256:example",
        rules_captured_at=100, tick_size=0.01,
        min_order_shares=1, min_order_notional=0,
        payout_rule="binary_yes_no", yes_interval=interval,
    )
    return replace(base, **changes)


def book(mid="a", t=1000, bids=((0.65, 20),), asks=((0.67, 20),)):
    bid_levels = [PriceLevel(price=p, size=s) for p, s in bids]
    ask_levels = [PriceLevel(price=p, size=s) for p, s in asks]
    return OrderBook(market_id=mid, platform="polymarket", as_of=t,
                     bids=bid_levels, asks=ask_levels,
                     best_bid=bids[0][0] if bids else 0,
                     best_ask=asks[0][0] if asks else 0,
                     bid_levels=len(bids), ask_levels=len(asks))


def test_nested_threshold_payoff_and_equal_threshold_rejected():
    low = semantics("low", Interval(lower=85, lower_closed=True))
    high = semantics("high", Interval(lower=90, lower_closed=True))
    assert verify_implication(high, low, 1000)[0]
    assert not verify_implication(low, high, 1000)[0]
    assert verify_implication(replace(high, yes_interval=low.yes_interval), low, 1000)[1] == "equal_outcomes"
    opposite = semantics("opposite", Interval(upper=90, upper_closed=True))
    assert verify_implication(opposite, low, 1000)[1] == "no_implication"
    for price in (0, 84.99, 85, 89.99, 90, 1000):
        assert int(low.yes_interval.contains(price)) + int(not high.yes_interval.contains(price)) >= 1


@pytest.mark.parametrize("change", [
    {"source": "ICE"}, {"timezone": "UTC"},
    {"rounding_rule": "floor cents"}, {"observation_at": "2026-06-13T20:00:00Z"},
    {"contract_type": "barrier"}, {"threshold_interpretation": "strict"},
    {"void_rule": "void if source missing"}, {"rules_captured_at": 1001},
])
def test_definition_and_lookahead_mismatches_rejected(change):
    low = semantics("low", Interval(lower=85, lower_closed=True))
    high = semantics("high", Interval(lower=90, lower_closed=True), **change)
    assert not verify_implication(high, low, 1000)[0]


def test_partition_requires_both_tails_and_one_owner_per_boundary():
    a = semantics("a", Interval(upper=90))
    b = semantics("b", Interval(lower=90, lower_closed=True, upper=95))
    c = semantics("c", Interval(lower=95, lower_closed=True))
    assert verify_partition([a, b, c], 1000)[0]
    assert verify_partition([a, b], 1000)[1] == "missing_tail"
    assert verify_partition([a, replace(b, yes_interval=Interval(lower=90, upper=95)), c], 1000)[1] == "ambiguous_boundary"
    assert verify_partition([a, replace(b, yes_interval=Interval(lower=89, upper=95)), c], 1000)[1] == "gap_or_overlap"


def test_question_parser_is_only_a_candidate_and_metadata_bounds_must_match():
    assert propose_interval("Will oil close at or above $85?") == Interval(lower=85, lower_closed=True)
    assert propose_interval("Will Apple close at $290-$295?") == Interval(lower=290, upper=295)
    strategy = SVCCAStrategy({"low": semantics("low", Interval(lower=85, lower_closed=True))})
    strategy.markets["low"] = _market("low").model_copy(update={
        "question": "Will oil close at or above $90?"})
    assert not strategy._metadata_matches("low")


def test_depth_and_book_validation():
    b = book(bids=((0.65, 4), (0.64, 4)), asks=((0.67, 3), (0.68, 3)))
    assert _walk(b.asks, 6) == pytest.approx((4.05, 0.68))
    assert _walk(b.asks, 7) is None
    assert _valid_book(b, 1001, 10) is None
    assert _valid_book(b, 2000, 10) == "stale_or_future_book"
    assert _valid_book(book(asks=()), 1000, 10) == "empty_book"
    assert _valid_book(book(bids=((0.68, 1),)), 1000, 10) == "crossed_or_unsorted_book"


def test_buy_no_crossing_limit_uses_no_price_and_slippage():
    b = book(bids=((0.72, 10),), asks=((0.74, 10),))
    order = Order(id="o", market_id="a", side=OrderSide.BUY_NO,
                  order_type=OrderType.LIMIT, size=5, limit_price=0.29,
                  submitted_at=1000)
    fill = FillSimulator(FlatFeeModel(0.01), slippage_bps=20).try_fill_crossing_limit_order(order, b, 1000)
    assert fill is not None
    assert fill.price == pytest.approx(0.2806, abs=1e-4)
    assert fill.fee == pytest.approx(0.05)
    too_tight = order.model_copy(update={"limit_price": 0.2801})
    assert FillSimulator(FlatFeeModel(0.01), slippage_bps=20).try_fill_crossing_limit_order(too_tight, b, 1000) is None


def _market(mid: str) -> Market:
    return Market(id=mid, platform="polymarket", platform_market_id=mid,
                  event_id="event", question=mid, market_type="binary",
                  status="resolved", outcomes=[
                      Outcome(name="Yes", index=0, platform_token_id=f"{mid}-yes"),
                      Outcome(name="No", index=1, platform_token_id=f"{mid}-no")],
                  winning_outcome="Yes", winning_outcome_index=0,
                  tick_size=0.01, open_time=0, close_time=10_000,
                  resolved_at=11_000, created_at=0, updated_at=0)


def _row(market: Market, timestamp: int, b: OrderBook):
    return (market, SnapshotEvent(t=timestamp, is_reseed=False,
                                  bids=b.bids, asks=b.asks), b)


def _engine_run(fail_second: bool = False, *, fee: float = 0.01,
                fill_fraction: float = 1.0):
    low, high = _market("low"), _market("high")
    strategy = SVCCAStrategy({
        "low": semantics("low", Interval(lower=85, lower_closed=True)),
        "high": semantics("high", Interval(lower=90, lower_closed=True)),
    }, config=SVCCAConfig(shares=10, max_book_age_ms=5000,
                          fee_per_share=fee, slippage_bps=0,
                          hedge_timeout_ms=2000, cancel_delay_ms=250))
    engine = BacktestEngine(strategy, BacktestConfig(
        initial_cash=100, fees=None, fee_model=FlatFeeModel(fee),
        latency_ms=50, slippage_bps=0, progress=False, auto_merge=False,
        max_fill_fraction=fill_fraction))
    low_rows = [_row(low, 1000, book("low", 1000, bids=((0.4, 20),),
                                     asks=((0.6, 10 if fill_fraction < 1 else 20),))),
                _row(low, 2000, book("low", 2000, bids=((0.4, 20),), asks=((0.6, 20),)))]
    high_rows = [_row(high, 1001, book("high", 1001,
                                       bids=((0.7, 10 if fill_fraction < 1 else 20),),
                                       asks=((0.8, 20),)))]
    if fail_second or fill_fraction < 1:
        low_rows += [
            _row(low, 4000, book("low", 4000, bids=((0.4, 20),), asks=((0.6, 20),))),
            _row(low, 4300, book("low", 4300, bids=((0.4, 20),), asks=((0.6, 20),))),
        ]
        high_rows.append(_row(high, 7000, book("high", 7000, bids=(), asks=((0.8, 20),))))
    if fail_second:
        high_rows.insert(1, _row(high, 1020, book("high", 1020, bids=(), asks=((0.8, 20),))))
    engine._run_merged([iter(low_rows), iter(high_rows)])
    return strategy, engine._build_result()


def test_existing_engine_fills_both_legs_and_settles():
    strategy, result = _engine_run()
    assert len(strategy.attempts) == 1
    assert strategy.attempts[0].status == "completed"
    assert {o.market_id for o in result._orders} == {"low", "high"}
    assert all(o.filled_size == 10 for o in result._orders)
    assert result.total_pnl == pytest.approx(0.8, abs=0.01)


def test_failed_hedge_cancels_and_unwinds_after_settlement_delay():
    strategy, result = _engine_run(fail_second=True)
    assert len(strategy.attempts) == 1
    attempt = strategy.attempts[0]
    assert attempt.status == "hedge_failed_unwind_submitted"
    assert attempt.fills["low"] == 10
    assert attempt.fills["high"] == 0
    assert attempt.rejected
    assert attempt.unwind_orders and attempt.unwind_orders[0].filled_size == 10
    assert result.total_pnl < 0


def test_partial_fills_are_never_reported_as_completed():
    strategy, result = _engine_run(fill_fraction=0.5)
    assert len(strategy.attempts) == 1
    assert strategy.attempts[0].status != "completed"
    assert all(size == 5 for size in strategy.attempts[0].fills.values())
    assert all(o.status.value == "EXPIRED" for o in strategy.attempts[0].orders.values())
    assert result.total_pnl != 0


def test_rising_fees_reject_the_same_quote():
    strategy, result = _engine_run(fee=0.1)
    assert not strategy.attempts
    assert any(r["reason"] == "fees_depth_or_safety" for r in strategy.rejections)
    assert result.total_pnl == 0


def test_unresolved_settlement_is_not_realized_pnl():
    from examples.backtest_svcca import _attempt_accounting

    strategy, _ = _engine_run()
    markets = {"low": _market("low"),
               "high": _market("high").model_copy(update={
                   "status": "unresolved", "winning_outcome_index": None})}
    accounting = _attempt_accounting(strategy.attempts[0], markets)
    assert accounting["net_pnl"] is None
    assert accounting["unresolved_markets"] == ["high"]


def test_real_apple_history_rejected_without_resolution_rules():
    from pathlib import Path
    import csv
    from examples.backtest_svcca import _CsvClient

    data_dir = Path(__file__).resolve().parents[2] / "polymarket-historical-data" / "apple-weekly-2026-06-12"
    if not data_dir.is_dir():
        pytest.skip("optional real Apple sample repository not present")
    with (data_dir / "markets.csv").open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 11
    assert sum(r["winning_outcome"] == "Yes" for r in rows) == 1
    from marketlens.backtest._engine import _iter_history_parquet
    from marketlens.helpers.replay import OrderBookReplay
    winning = next(r for r in rows if r["winning_outcome"] == "Yes")
    path = data_dir / winning["file"]
    event, reconstructed_book = next(
        (e, b) for e, b in OrderBookReplay(
            _iter_history_parquet(path), market_id=winning["market_id"],
            platform="polymarket") if b.bids and b.asks)
    assert reconstructed_book.as_of == event.t
    assert reconstructed_book.bids[0].price < reconstructed_book.asks[0].price
    strategy = SVCCAStrategy({})
    engine = BacktestEngine(strategy, BacktestConfig(
        initial_cash=10_000, fees=None, fee_model=FlatFeeModel(0.01),
        latency_ms=50, progress=False))
    result = engine.run(_CsvClient(rows), [r["market_id"] for r in rows], data_dir=str(data_dir))
    assert result.total_pnl == 0
    assert not result._orders
    assert not strategy.attempts
