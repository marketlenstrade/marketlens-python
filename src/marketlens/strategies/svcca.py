"""Semantic-Verified Cross-Contract Arbitrage (research-only)."""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from math import ceil, isfinite
from typing import Any, Sequence

from marketlens.backtest import Strategy
from marketlens.backtest._types import Fill, Order, OrderStatus
from marketlens.strategies.semantics import (
    ContractSemantics, propose_interval, verify_implication, verify_partition,
)
from marketlens.types.market import Market
from marketlens.types.orderbook import OrderBook, PriceLevel


@dataclass(frozen=True)
class SVCCAConfig:
    shares: float = 10.0
    max_book_age_ms: int = 1000
    fee_per_share: float = 0.01
    slippage_bps: int = 20
    safety_per_share: float = 0.005
    min_shares: float = 1.0
    min_order_notional: float = 0.0
    hedge_timeout_ms: int = 2000
    cancel_delay_ms: int = 250

    def __post_init__(self) -> None:
        if (self.shares <= 0 or self.min_shares <= 0 or self.shares < self.min_shares
                or min(self.max_book_age_ms, self.fee_per_share, self.slippage_bps,
                       self.safety_per_share, self.min_order_notional,
                       self.hedge_timeout_ms, self.cancel_delay_ms) < 0):
            raise ValueError("invalid SVCCA execution settings")


@dataclass
class Attempt:
    kind: str
    market_ids: tuple[str, ...]
    submitted_at: int
    expected_edge: float
    orders: dict[str, Order] = field(default_factory=dict)
    fills: dict[str, float] = field(default_factory=dict)
    rejected: set[str] = field(default_factory=set)
    cancel_due: int | None = None
    unwind_orders: list[Order] = field(default_factory=list)
    status: str = "pending"


def _valid_book(book: OrderBook, now: int, max_age: int) -> str | None:
    if book.as_of > now or now - book.as_of > max_age or book.nearest == "after":
        return "stale_or_future_book"
    if not book.bids or not book.asks:
        return "empty_book"
    if any(not (0 < p.price < 1 and p.size > 0 and isfinite(p.price) and isfinite(p.size))
           for p in (*book.bids, *book.asks)):
        return "invalid_book_level"
    if (any(a.price >= b.price for a, b in zip(book.asks, book.asks[1:]))
            or any(a.price <= b.price for a, b in zip(book.bids, book.bids[1:]))
            or book.bids[0].price >= book.asks[0].price):
        return "crossed_or_unsorted_book"
    return None


def _walk(levels: Sequence[PriceLevel], shares: float) -> tuple[float, float] | None:
    remaining = shares
    cost = 0.0
    worst = 0.0
    for level in levels:
        take = min(remaining, level.size)
        cost += take * level.price
        remaining -= take
        worst = level.price
        if remaining <= 1e-8:
            return cost, worst
    return None


def _price_limit(raw: float, tick: float) -> float | None:
    if tick <= 0 or not isfinite(tick):
        return None
    # Tick-rounded crossing buy limit, never outside (0, 1).
    limit = round(ceil((raw - 1e-12) / tick) * tick, 4)
    return limit if 0 < limit < 1 else None


class SVCCAStrategy(Strategy):
    """Trade only relationships proved by supplied pre-event resolution rules.

    ``partitions`` are explicit group declarations, never inferred from an event
    id. The strategy accepts exchange-neutral semantics and Marketlens books;
    it has no order-placement interface outside this historical simulator.
    """

    def __init__(self, semantics: dict[str, ContractSemantics], *,
                 partitions: Sequence[Sequence[str]] = (),
                 config: SVCCAConfig | None = None) -> None:
        self.semantics = dict(semantics)
        self.partitions = [tuple(p) for p in partitions]
        self.config = config or SVCCAConfig()
        self.markets: dict[str, Market] = {}
        self.attempts: list[Attempt] = []
        self.rejections: list[dict[str, Any]] = []
        self.verified_relationships: set[tuple[str, tuple[str, ...]]] = set()
        self.theoretical_violations = 0
        self._theoretical_seen: set[tuple[str, tuple[str, ...], tuple[float, ...]]] = set()
        self._seen_rejections: set[tuple[str, tuple[str, ...], str]] = set()
        self._entered_ids: set[str] = set()
        self._active: Attempt | None = None

    def on_market_start(self, ctx, market: Market, book: OrderBook) -> None:
        self.markets[market.id] = market

    def _reject(self, kind: str, ids: tuple[str, ...], reason: str, at: int) -> None:
        key = (kind, ids, reason)
        if key not in self._seen_rejections:
            self._seen_rejections.add(key)
            self.rejections.append({"t": at, "kind": kind, "market_ids": ids,
                                    "reason": reason})

    def _metadata_matches(self, mid: str) -> bool:
        market = self.markets[mid]
        interval = self.semantics[mid].yes_interval
        proposal = propose_interval(market.question)
        if proposal is not None and (proposal.lower != interval.lower
                                     or proposal.upper != interval.upper):
            return False
        if market.strike is not None:
            from decimal import Decimal
            strike = Decimal(str(market.strike))
            if strike not in (interval.lower, interval.upper):
                return False
        return True

    def _candidate(self, ctx, kind: str, legs: list[tuple[str, str]]) -> None:
        ids = tuple(mid for mid, _ in legs)
        if self._active or any(mid in self._entered_ids for mid in ids):
            return
        books = ctx.books
        for mid, _ in legs:
            if mid not in books or mid not in self.markets:
                self._reject(kind, ids, "missing_book", ctx.time)
                return
            error = _valid_book(books[mid], ctx.time, self.config.max_book_age_ms)
            if error:
                self._reject(kind, ids, error, ctx.time)
                return
            tick = self.semantics[mid].tick_size
            if any(abs(level.price / tick - round(level.price / tick)) > 1e-4
                   for level in (*books[mid].bids, *books[mid].asks)):
                self._reject(kind, ids, "book_tick_mismatch", ctx.time)
                return
        best_cost = sum(books[mid].asks[0].price if side == "YES"
                        else 1 - books[mid].bids[0].price for mid, side in legs)
        if best_cost < 1:
            state = (kind, ids, tuple(books[mid].asks[0].price if side == "YES"
                                      else books[mid].bids[0].price for mid, side in legs))
            if state not in self._theoretical_seen:
                self._theoretical_seen.add(state)
                self.theoretical_violations += 1
        shares = self.config.shares
        quote_cost = 0.0
        limits: list[float] = []
        for mid, side in legs:
            book = books[mid]
            terms = self.semantics[mid]
            if shares < max(self.config.min_shares, terms.min_order_shares):
                self._reject(kind, ids, "tick_or_minimum_order", ctx.time)
                return
            walked = _walk(book.asks if side == "YES" else book.bids, shares)
            if walked is None:
                self._reject(kind, ids, "insufficient_depth", ctx.time)
                return
            yes_cost, worst_yes = walked
            raw_cost = yes_cost if side == "YES" else shares - yes_cost
            worst = worst_yes if side == "YES" else 1 - worst_yes
            limit = _price_limit(worst * (1 + self.config.slippage_bps / 10000),
                                 self.semantics[mid].tick_size)
            if limit is None or raw_cost < max(self.config.min_order_notional,
                                               terms.min_order_notional):
                self._reject(kind, ids, "tick_or_minimum_order", ctx.time)
                return
            quote_cost += raw_cost * (1 + self.config.slippage_bps / 10000)
            limits.append(limit)
        fees = shares * self.config.fee_per_share * len(legs)
        edge = shares - quote_cost - fees - shares * self.config.safety_per_share
        if edge <= 0:
            self._reject(kind, ids, "fees_depth_or_safety", ctx.time)
            return
        if ctx.cash + 1e-8 < quote_cost + fees:
            self._reject(kind, ids, "insufficient_cash", ctx.time)
            return
        attempt = Attempt(kind, ids, ctx.time, edge)
        self._active = attempt
        self._entered_ids.update(ids)  # never reuse a displayed level in this event
        self.attempts.append(attempt)
        for (mid, side), limit in zip(legs, limits):
            order = (ctx.buy_yes(shares, market_id=mid, limit_price=limit,
                                 cancel_after=ctx.time)
                     if side == "YES" else
                     ctx.buy_no(shares, market_id=mid, limit_price=limit,
                                cancel_after=ctx.time))
            attempt.orders[mid] = order
            attempt.fills.setdefault(mid, 0.0)
        if all(o.status == OrderStatus.FILLED for o in attempt.orders.values()):
            attempt.status = "completed"
            self._active = None

    def on_book(self, ctx, market: Market, book: OrderBook) -> None:
        self._manage(ctx)
        if self._active:
            return
        ids = [mid for mid in self.semantics if mid in self.markets]
        for a, b in combinations(ids, 2):
            for lower, higher in ((a, b), (b, a)):
                if not self._metadata_matches(lower) or not self._metadata_matches(higher):
                    self._reject("implication", (lower, higher),
                                 "market_description_mismatch", ctx.time)
                    continue
                ok, reason = verify_implication(self.semantics[higher],
                                                self.semantics[lower], ctx.time)
                if ok:
                    self.verified_relationships.add(("implication", (lower, higher)))
                    self._candidate(ctx, "implication", [(lower, "YES"), (higher, "NO")])
                    if self._active:
                        return
                elif reason not in ("no_implication", "equal_outcomes"):
                    self._reject("implication", (lower, higher), reason, ctx.time)
        for ids in self.partitions:
            if not all(mid in self.markets and mid in self.semantics for mid in ids):
                continue
            if any(not self._metadata_matches(mid) for mid in ids):
                self._reject("partition", ids, "market_description_mismatch", ctx.time)
                continue
            ok, reason = verify_partition([self.semantics[mid] for mid in ids], ctx.time)
            if ok:
                self.verified_relationships.add(("partition", ids))
                self._candidate(ctx, "partition", [(mid, "YES") for mid in ids])
                if self._active:
                    return
            else:
                self._reject("partition", ids, reason, ctx.time)

    def on_fill(self, ctx, market: Market, fill: Fill) -> None:
        attempt = self._active
        if attempt is None:
            return
        order = attempt.orders.get(fill.market_id)
        if ((order and order.id == fill.order_id) or
                (order is None and fill.market_id in attempt.market_ids
                 and fill.side.value.startswith("BUY"))):
            attempt.fills[fill.market_id] = attempt.fills.get(fill.market_id, 0) + fill.size
            if (len(attempt.orders) == len(attempt.market_ids)
                    and all(o.status == OrderStatus.FILLED for o in attempt.orders.values())):
                attempt.status = "completed"
                self._active = None

    def on_reject(self, ctx, market: Market, order: Order) -> None:
        attempt = self._active
        if attempt and market.id in attempt.market_ids:
            attempt.rejected.add(order.id)
            attempt.cancel_due = ctx.time + self.config.cancel_delay_ms

    def _manage(self, ctx) -> None:
        attempt = self._active
        if attempt is None:
            return
        if (attempt.cancel_due is None and
                (attempt.rejected or
                 any(o.status in (OrderStatus.EXPIRED, OrderStatus.CANCELLED)
                     for o in attempt.orders.values()) or
                 ctx.time >= attempt.submitted_at
                 + self.config.hedge_timeout_ms)):
            attempt.cancel_due = ctx.time + self.config.cancel_delay_ms
        if attempt.cancel_due is None or ctx.time < attempt.cancel_due:
            return
        for order in attempt.orders.values():
            if order.status in (OrderStatus.OPEN, OrderStatus.PENDING,
                                OrderStatus.PARTIALLY_FILLED):
                ctx.cancel(order)
        # Sell every acquired leg at current depth; settlement delay is
        # enforced by the existing engine. A failed unwind remains exposed and
        # is reported as such, never as guaranteed profit.
        for mid in attempt.market_ids:
            filled = attempt.fills.get(mid, 0.0)
            if filled <= 0:
                continue
            book = ctx.books.get(mid)
            if book is None or _valid_book(book, ctx.time, self.config.max_book_age_ms):
                continue
            buy_order = attempt.orders[mid]
            if buy_order.side.value == "BUY_YES":
                walked = _walk(book.bids, filled)
                if walked:
                    limit = max(self.semantics[mid].tick_size,
                                walked[1] * (1 - self.config.slippage_bps / 10000))
                    attempt.unwind_orders.append(ctx.sell_yes(filled, market_id=mid,
                                                               limit_price=round(limit, 4)))
            else:
                walked = _walk(book.asks, filled)
                if walked:
                    limit = max(self.semantics[mid].tick_size,
                                (1 - walked[1]) * (1 - self.config.slippage_bps / 10000))
                    attempt.unwind_orders.append(ctx.sell_no(filled, market_id=mid,
                                                              limit_price=round(limit, 4)))
        attempt.status = "hedge_failed_unwind_submitted" if attempt.unwind_orders else "hedge_failed_open"
        self._active = None

    def on_market_end(self, ctx, market: Market) -> None:
        if self._active and market.id in self._active.market_ids:
            for order in self._active.orders.values():
                if order.status in (OrderStatus.OPEN, OrderStatus.PENDING,
                                    OrderStatus.PARTIALLY_FILLED):
                    ctx.cancel(order)
            self._active.status = "market_ended_with_exposure"
            self._active = None
