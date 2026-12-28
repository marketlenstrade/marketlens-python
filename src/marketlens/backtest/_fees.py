from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from marketlens.types.market import Market


class FeeModel(ABC):
    @abstractmethod
    def calculate(self, price: float, size: float, is_maker: bool) -> float: ...


# What Polymarket charged takers per category, for a market the server reports
# no ``fee_rate`` for: (first close date, rate). Nothing before the first date.
_FINANCE = (("2026-03-30", 0.04), ("2026-11-21", 0.05))
_GENERAL = (("2026-03-30", 0.05), ("2026-11-21", 0.01))
_SPORTS = (("2026-03-30", 0.03), ("2026-07-10", 0.05))
_RATES = {
    "crypto": (("2026-03-30", 0.072), ("2026-05-07", 0.07), ("2026-11-21", 0.01)),
    "sports": _SPORTS, "esports": _SPORTS,
    "weather": _GENERAL, "culture": _GENERAL, "economy": _GENERAL,
    "equities": _FINANCE, "commodities": _FINANCE, "indices": _FINANCE,
    "politics": (("2026-03-30", 0.04), ("2026-11-21", 0.01)),
}
_OTHER = (("2026-03-30", 0.05),)


def _iso(ms: int | None) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat() if ms else "9999"


class PolymarketFeeModel(FeeModel):
    """Polymarket taker fee: ``shares * fee_rate * p * (1 - p)``. Makers pay nothing.

    ``exponent=2`` is the curve crypto markets had until 2026-03-30:
    ``shares * p * fee_rate * (p * (1 - p))^2``.
    """

    def __init__(self, fee_rate: float, exponent: int = 1) -> None:
        self._fee_rate = fee_rate
        self._exponent = exponent

    @classmethod
    def for_market(cls, market: Market) -> PolymarketFeeModel:
        """The last rate the market had: ``market.fee_rate``, else what its
        category paid on its close date."""
        if market.fee_rate is not None:
            return cls(market.fee_rate)
        category, close = (market.category or "").lower(), _iso(market.close_time)
        length = market.close_time - market.open_time if market.open_time and market.close_time else None
        if market.subtype == "up_or_down" and length is not None and length <= 3_600_000:
            category = "crypto"  # gold, stocks and indices pay the crypto rate on these
        if category == "crypto":
            short = length is not None and length <= 900_000
            if close < "2026-03-30":
                # Longer crypto markets were free when created before 2026-03-06.
                return cls(0.25, exponent=2) if short or _iso(market.open_time) >= "2026-03-06" else cls(0.0)
            if short and market.underlying == "BTC" and close >= "2026-11-21":
                return cls(0.05)
        rate = 0.0
        for since, value in _RATES.get(category, _OTHER):
            if close >= since:
                rate = value
        return cls(rate)

    def calculate(self, price: float, size: float, is_maker: bool) -> float:
        if is_maker:
            return 0.0
        curve = price * (1.0 - price)
        if self._exponent != 1:
            curve = price * curve ** self._exponent
        return size * self._fee_rate * curve


class ZeroFeeModel(FeeModel):
    """Always returns 0."""

    def calculate(self, price: float, size: float, is_maker: bool) -> float:
        return 0.0


class FlatFeeModel(FeeModel):
    """Fixed fee per share."""

    def __init__(self, fee_per_share: float) -> None:
        self._fee = fee_per_share

    def calculate(self, price: float, size: float, is_maker: bool) -> float:
        return self._fee * size
