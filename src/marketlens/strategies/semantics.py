"""Exchange-independent, fail-closed settlement relationship proofs.

Question parsing only proposes intervals. A caller must supply a contemporaneous
resolution-rule record before any proposal becomes tradable.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal


def _d(value: Decimal | int | float | str | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


@dataclass(frozen=True)
class Interval:
    lower: Decimal | None = None
    upper: Decimal | None = None
    lower_closed: bool = False
    upper_closed: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "lower", _d(self.lower))
        object.__setattr__(self, "upper", _d(self.upper))
        if self.lower is not None and self.upper is not None and self.lower >= self.upper:
            raise ValueError("interval must have positive width")

    def contains(self, value: Decimal | int | float | str) -> bool:
        x = _d(value)
        assert x is not None
        return ((self.lower is None or x > self.lower or (x == self.lower and self.lower_closed))
                and (self.upper is None or x < self.upper or (x == self.upper and self.upper_closed)))

    def subset_of(self, other: Interval) -> bool:
        if other.lower is not None:
            if self.lower is None or self.lower < other.lower:
                return False
            if self.lower == other.lower and self.lower_closed and not other.lower_closed:
                return False
        if other.upper is not None:
            if self.upper is None or self.upper > other.upper:
                return False
            if self.upper == other.upper and self.upper_closed and not other.upper_closed:
                return False
        return True


@dataclass(frozen=True)
class ContractSemantics:
    market_id: str
    event_id: str
    underlying: str
    metric: str
    units: str
    contract_type: Literal["terminal", "barrier", "event"]
    observation_at: str
    settlement_at: str
    timezone: str
    source: str
    publication_rule: str
    rounding_rule: str
    threshold_interpretation: str
    revision_rule: str
    cancellation_rule: str
    void_rule: str
    dispute_rule: str
    resolution_rules_hash: str
    rules_captured_at: int
    tick_size: float
    min_order_shares: float
    min_order_notional: float
    payout_rule: Literal["binary_yes_no"]
    yes_interval: Interval

    def identity(self) -> tuple[str, ...]:
        return (self.event_id, self.underlying, self.metric, self.units,
                self.contract_type, self.observation_at, self.settlement_at,
                self.timezone, self.source, self.publication_rule,
                self.rounding_rule, self.threshold_interpretation,
                self.revision_rule, self.cancellation_rule, self.void_rule,
                self.dispute_rule, self.resolution_rules_hash, self.payout_rule)

    def valid_at(self, timestamp_ms: int) -> bool:
        fields = self.identity()
        return (bool(self.market_id) and all(bool(x) for x in fields)
                and 0 < self.tick_size < 1
                and self.min_order_shares > 0 and self.min_order_notional >= 0
                and self.rules_captured_at <= timestamp_ms
                and self.void_rule == "no_void_possible"
                and self.cancellation_rule == "binary_settlement_preserved"
                and self.payout_rule == "binary_yes_no")


def verify_implication(antecedent: ContractSemantics, consequent: ContractSemantics,
                       at_ms: int) -> tuple[bool, str]:
    """Prove YES(antecedent) implies YES(consequent) on a real-valued metric."""
    if antecedent.market_id == consequent.market_id:
        return False, "same_market"
    if not antecedent.valid_at(at_ms) or not consequent.valid_at(at_ms):
        return False, "unverified_or_later_rules"
    if antecedent.identity() != consequent.identity():
        return False, "settlement_definition_mismatch"
    if antecedent.yes_interval == consequent.yes_interval:
        return False, "equal_outcomes"
    if not antecedent.yes_interval.subset_of(consequent.yes_interval):
        return False, "no_implication"
    return True, "verified_implication"


def verify_partition(contracts: list[ContractSemantics], at_ms: int) -> tuple[bool, str]:
    """Prove exactly one YES payoff for every real-valued observation."""
    if len(contracts) < 2 or len({c.market_id for c in contracts}) != len(contracts):
        return False, "insufficient_or_duplicate_markets"
    if any(not c.valid_at(at_ms) for c in contracts):
        return False, "unverified_or_later_rules"
    if len({c.identity() for c in contracts}) != 1:
        return False, "settlement_definition_mismatch"
    intervals = sorted((c.yes_interval for c in contracts),
                       key=lambda r: (r.lower is not None, r.lower or Decimal(0)))
    if intervals[0].lower is not None or intervals[-1].upper is not None:
        return False, "missing_tail"
    for left, right in zip(intervals, intervals[1:]):
        if left.upper is None or right.lower is None or left.upper != right.lower:
            return False, "gap_or_overlap"
        if left.upper_closed == right.lower_closed:
            return False, "ambiguous_boundary"
    return True, "verified_partition"


_RANGE = re.compile(r"\$([\d,]+)\s*[-–]\s*\$?([\d,]+)")
_TAIL = re.compile(r"([<>]=?)\s*\$([\d,]+)")
_THRESHOLD = re.compile(
    r"\b(at or above|at least|above|greater than|at or below|at most|below|less than)"
    r"\s+\$?([\d,]+(?:\.\d+)?)", re.IGNORECASE,
)


def propose_interval(question: str) -> Interval | None:
    """Extract a *candidate* interval; inclusivity of named ranges is unknown."""
    m = _TAIL.search(question)
    if m:
        value = Decimal(m.group(2).replace(",", ""))
        op = m.group(1)
        return (Interval(upper=value, upper_closed=op == "<=") if op.startswith("<")
                else Interval(lower=value, lower_closed=op == ">="))
    m = _RANGE.search(question)
    if m:
        return Interval(Decimal(m.group(1).replace(",", "")),
                        Decimal(m.group(2).replace(",", "")))
    m = _THRESHOLD.search(question)
    if m:
        operator = m.group(1).lower()
        value = Decimal(m.group(2).replace(",", ""))
        if operator in ("at or above", "at least"):
            return Interval(lower=value, lower_closed=True)
        if operator in ("above", "greater than"):
            return Interval(lower=value)
        if operator in ("at or below", "at most"):
            return Interval(upper=value, upper_closed=True)
        return Interval(upper=value)
    return None
