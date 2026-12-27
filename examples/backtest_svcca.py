r"""Offline-first, research-only SVCCA replay on existing Marketlens Parquet.

From this repository on Windows::

    python examples/backtest_svcca.py --data-dir ..\polymarket-historical-data\apple-weekly-2026-06-12 --output reports\svcca-apple

The CSV-only mode deliberately cannot authorize a trade: it lacks historical
resolution rules and exact tick-size metadata. Supply --rules and an API key
for a trading replay once pre-event official rules have been independently
captured and verified. The strategy still refuses invalid relationships.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from statistics import median

from marketlens import MarketLens
from marketlens.backtest import BacktestConfig, BacktestEngine
from marketlens.backtest._fees import FlatFeeModel
from marketlens.exceptions import NotFoundError
from marketlens.strategies.semantics import ContractSemantics, Interval, propose_interval
from marketlens.strategies.svcca import SVCCAConfig, SVCCAStrategy
from marketlens.types.market import Market, Outcome


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)


class _CsvMarkets:
    def __init__(self, rows: list[dict[str, str]]) -> None:
        self.by_id = {}
        for row in rows:
            winner = row["winning_outcome"]
            self.by_id[row["market_id"]] = Market(
                id=row["market_id"], platform="polymarket",
                platform_market_id=row["condition_id"],
                event_id=row["event"], event_title=row["event"],
                category="equities", series_id=row["series"],
                question=row["question"], market_type="binary",
                status="resolved" if winner in ("Yes", "No") else "unresolved",
                outcomes=[Outcome(name="Yes", index=0, platform_token_id="local-yes"),
                          Outcome(name="No", index=1, platform_token_id="local-no")],
                winning_outcome=winner if winner in ("Yes", "No") else None,
                winning_outcome_index={"Yes": 0, "No": 1}.get(winner),
                tick_size=0.01,  # audit only; trades require official API metadata
                open_time=_ms(row["open_time"]), close_time=_ms(row["close_time"]),
                resolved_at=_ms(row["resolved_at"]),
                data_start=_ms(row["data_start"]), data_end=_ms(row["data_end"]),
                created_at=_ms(row["open_time"]), updated_at=_ms(row["resolved_at"]),
            )

    def get(self, market_id: str) -> Market:
        try:
            return self.by_id[market_id]
        except KeyError:
            raise NotFoundError(404, "NOT_FOUND", market_id) from None


class _CsvClient:
    def __init__(self, rows: list[dict[str, str]]) -> None:
        self.markets = _CsvMarkets(rows)


def _read_rules(path: Path) -> tuple[dict[str, ContractSemantics], list[list[str]]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    semantics = {}
    for record in raw["contracts"]:
        record = dict(record)
        record["yes_interval"] = Interval(**record["yes_interval"])
        c = ContractSemantics(**record)
        semantics[c.market_id] = c
    return semantics, raw.get("partitions", [])


def _csv(df, path: Path, columns: list[str]) -> None:
    if df.empty:
        path.write_text(",".join(columns) + "\n", encoding="utf-8")
    else:
        df.to_csv(path)


def _attempt_accounting(attempt, markets: dict[str, Market]) -> dict:
    """Reconcile all fills to cash and official binary settlement per attempt."""
    cash_flow = 0.0
    buy_cost = 0.0
    remaining: dict[tuple[str, str], float] = {}
    fill_times = []
    all_orders = list(attempt.orders.values()) + attempt.unwind_orders
    for order in all_orders:
        token = "YES" if order.side.value.endswith("YES") else "NO"
        key = (order.market_id, token)
        for fill in order.fills:
            fill_times.append(fill.timestamp)
            if order.side.value.startswith("BUY"):
                cost = fill.price * fill.size + fill.fee
                cash_flow -= cost
                buy_cost += cost
                remaining[key] = remaining.get(key, 0.0) + fill.size
            else:
                cash_flow += fill.price * fill.size - fill.fee
                remaining[key] = remaining.get(key, 0.0) - fill.size
    pending = {mid for (mid, _), size in remaining.items() if size > 1e-6
               and (markets[mid].status != "resolved"
                    or markets[mid].winning_outcome_index not in (0, 1))}
    payout = 0.0
    for (mid, token), size in remaining.items():
        if size < -1e-6:
            raise ValueError(f"over-unwound {mid} {token}")
        if mid not in pending and size > 0:
            winner = "YES" if markets[mid].winning_outcome_index == 0 else "NO"
            payout += size if token == winner else 0.0
    end_times = [markets[mid].resolved_at for mid in pending.symmetric_difference(
        {mid for (mid, _), size in remaining.items() if size > 1e-6})
        if markets[mid].resolved_at is not None]
    if not end_times and fill_times:
        end_times = [max(fill_times)]
    return {"market_ids": attempt.market_ids, "status": attempt.status,
            "net_pnl": None if pending else cash_flow + payout,
            "purchase_cash": buy_cost,
            "capital_lockup_ms": (max(end_times) - min(fill_times)
                                  if end_times and fill_times else None),
            "unresolved_markets": sorted(pending)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rules", type=Path,
                        help="Pre-event official resolution rules manifest; requires MARKETLENS_API_KEY")
    parser.add_argument("--latencies", nargs="+", type=int, default=[50, 250, 500, 1000])
    parser.add_argument("--shares", type=float, default=10.0)
    parser.add_argument("--fee-per-share", type=float, default=0.01,
                        help="Conservative upper bound per fill for every selected market")
    parser.add_argument("--slippage-bps", type=int, default=20)
    parser.add_argument("--safety-per-share", type=float, default=0.005)
    args = parser.parse_args()
    data_dir = args.data_dir.resolve()
    with (data_dir / "markets.csv").open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    ids = [row["market_id"] for row in rows]
    csv_hash = hashlib.sha256((data_dir / "markets.csv").read_bytes()).hexdigest()
    missing = [mid for mid in ids if not (data_dir / f"history-{mid}-compact.parquet").exists()
               and not (data_dir / f"history-{mid}.parquet").exists()]
    if missing:
        parser.error(f"{len(missing)} local histories missing; refusing automatic download")
    if args.rules and not os.environ.get("MARKETLENS_API_KEY"):
        parser.error("--rules requires MARKETLENS_API_KEY for official market metadata")
    semantics, partitions = _read_rules(args.rules) if args.rules else ({}, [])
    client = MarketLens() if args.rules else _CsvClient(rows)
    config = SVCCAConfig(shares=args.shares, fee_per_share=args.fee_per_share,
                         slippage_bps=args.slippage_bps,
                         safety_per_share=args.safety_per_share)
    proposals = {row["market_id"]: propose_interval(row["question"]) for row in rows}
    args.output.mkdir(parents=True, exist_ok=True)
    try:
        for latency in args.latencies:
            if latency not in (50, 250, 500, 1000):
                parser.error("latency must be one of 50, 250, 500, 1000 ms")
            strategy = SVCCAStrategy(semantics, partitions=partitions, config=config)
            engine = BacktestEngine(strategy, BacktestConfig(
                initial_cash=10_000, fees=None,
                fee_model=FlatFeeModel(config.fee_per_share),
                latency_ms=latency, slippage_bps=config.slippage_bps,
                settlement_delay_ms=5000, progress=False,
                auto_merge=False, include_trades=True,
            ))
            result = engine.run(client, ids, data_dir=str(data_dir))
            preflight_rejections = [
                {"t": _ms(row["open_time"]), "kind": "metadata",
                 "market_ids": [row["market_id"]],
                 "reason": "missing_contemporaneous_resolution_rules"}
                for row in rows if row["market_id"] not in semantics
            ]
            all_rejections = preflight_rejections + strategy.rejections
            accounting = [_attempt_accounting(a, engine._resolved_markets)
                          for a in strategy.attempts]
            out = args.output / f"latency-{latency}ms"
            out.mkdir(exist_ok=True)
            _csv(result.orders_df(), out / "orders.csv",
                 ["t", "market_id", "side", "order_type", "size", "limit_price",
                  "status", "filled_size", "avg_fill_price", "total_fees"])
            _csv(result.trades_df(), out / "fills.csv",
                 ["t", "market_id", "side", "price", "size", "fee", "is_maker"])
            _csv(result.settlements_df(), out / "settlements.csv",
                 ["market_id", "series_id", "side", "shares", "avg_entry_price",
                  "settlement_price", "pnl", "fees", "winning_outcome", "resolved_at"])
            (out / "attempts.json").write_text(
                json.dumps([{"kind": a.kind, "market_ids": a.market_ids,
                             "submitted_at": a.submitted_at, "expected_edge": a.expected_edge,
                             "status": a.status, "filled": a.fills,
                             "orders": {mid: o.id for mid, o in a.orders.items()},
                             "unwind_orders": [o.id for o in a.unwind_orders]}
                            for a in strategy.attempts], indent=2), encoding="utf-8")
            (out / "rejections.json").write_text(
                json.dumps(all_rejections, indent=2), encoding="utf-8")
            (out / "portfolio_accounting.json").write_text(
                json.dumps(accounting, indent=2), encoding="utf-8")
            unresolved = sorted({mid for a in accounting for mid in a["unresolved_markets"]})
            completed = [a for a in accounting if a["status"] == "completed"
                         and a["net_pnl"] is not None]
            locks = [a["capital_lockup_ms"] for a in accounting
                     if a["capital_lockup_ms"] is not None and not a["unresolved_markets"]]
            buy_capital = sum(a["purchase_cash"] for a in accounting)
            report = {
                "status": "NO VERIFIED EDGE" if not strategy.attempts else
                          ("SETTLEMENT INCOMPLETE" if unresolved else "SIMULATED HISTORICAL RESULT"),
                "data_dir": str(data_dir), "latency_ms": latency,
                "execution_assumptions": {"shares": config.shares,
                    "fee_per_share": config.fee_per_share,
                    "slippage_bps": config.slippage_bps,
                    "safety_per_share": config.safety_per_share,
                    "max_book_age_ms": config.max_book_age_ms,
                    "hedge_timeout_ms": config.hedge_timeout_ms,
                    "cancel_delay_ms": config.cancel_delay_ms,
                    "settlement_delay_ms": 5000},
                "markets_csv_sha256": csv_hash,
                "market_ids": ids,
                "source": "Marketlens public historical sample, CC BY 4.0",
                "markets_analyzed": len(rows),
                "events_analyzed": len({r["event"] for r in rows}),
                "question_interval_proposals": sum(x is not None for x in proposals.values()),
                "verified_relationships": len(strategy.verified_relationships),
                "candidate_best_quote_violations_distinct_states": strategy.theoretical_violations,
                "candidates_rejected_missing_or_stale": sum(r["reason"] in
                    ("missing_book", "stale_or_future_book", "empty_book") for r in all_rejections),
                "candidates_rejected_settlement_definitions": sum(r["reason"] in
                    ("missing_contemporaneous_resolution_rules", "settlement_definition_mismatch",
                     "unverified_or_later_rules", "missing_tail", "ambiguous_boundary")
                    for r in all_rejections),
                "candidates_passed_fee_and_depth": len(strategy.attempts),
                "attempted_portfolios": len(strategy.attempts),
                "fully_completed_portfolios": len(completed),
                "fully_completed_net_pnl": sum(a["net_pnl"] for a in completed),
                "hedge_failures": sum(a.status.startswith("hedge_failed") for a in strategy.attempts),
                "hedge_failures_net_pnl": sum(a["net_pnl"] for a in accounting
                    if a["status"].startswith("hedge_failed") and a["net_pnl"] is not None),
                "rejections": all_rejections,
                "missing_settlements_for_traded_markets": unresolved,
                "total_net_pnl": result.total_pnl if not unresolved else None,
                "return_on_initial_cash": result.total_return if not unresolved else None,
                "return_on_aggregate_purchase_cash": (result.total_pnl / buy_capital
                    if buy_capital and not unresolved else None),
                "maximum_drawdown": result.max_drawdown,
                "median_capital_lockup_ms": median(locks) if locks else None,
                "median_expected_edge_per_attempt": (median(a.expected_edge for a in strategy.attempts)
                                                     if strategy.attempts else None),
                "total_fees": result.total_fees,
                "out_of_sample": "not_applicable_no_parameter_tuning",
                "category": "equities" if not args.rules else "from_official_market_metadata",
                "category_results": {
                    "commodity": {"markets": 0, "net_pnl": None},
                    "freight": {"markets": 0, "net_pnl": None},
                    "economy": {"markets": 0, "net_pnl": None},
                    "other": {"markets": len(rows) if not args.rules else None,
                              "net_pnl": result.total_pnl if not args.rules else None},
                },
                "idealized_vs_realistic_pnl": None if not strategy.verified_relationships
                    else "see candidate and actual portfolio accounting",
                "data_limitations": ([] if args.rules else [
                    "CSV has no contemporaneous resolution rules, boundary convention, observation source, or official tick size; no trade is authorized."]),
            }
            (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(f"{latency} ms: {report['status']}; attempted={len(strategy.attempts)}; P&L={report['total_net_pnl']}")
    finally:
        if args.rules:
            client.close()


if __name__ == "__main__":
    main()
