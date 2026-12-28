from __future__ import annotations

from pydantic import field_validator, model_validator


def none_to_zero(*fields: str):
    """Coerce None to 0.0 for numeric fields where missing data should
    behave as zero (sizes, depths, fees, volumes) so callers don't need
    to None-check."""

    @field_validator(*fields, mode="before")
    @classmethod
    def _coerce(cls, v):
        return 0.0 if v is None else v

    return _coerce


def none_to_half(*fields: str):
    """Coerce None to 0.5 for Polymarket price fields where missing data
    should behave as the neutral [0, 1] prior (a never-traded outcome)."""

    @field_validator(*fields, mode="before")
    @classmethod
    def _coerce(cls, v):
        return 0.5 if v is None else v

    return _coerce


def empty_side_quote():
    """Read an empty book side at the end of the price range, as the replay
    does: no bids is a best bid of 0, no asks a best ask of 1, and midpoint
    and spread follow from those two."""

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, data):
        if not isinstance(data, dict):
            return data
        bid, ask = data.get("best_bid"), data.get("best_ask")
        if bid is not None and ask is not None:
            return data
        bid = 0.0 if bid is None else float(bid)
        ask = 1.0 if ask is None else float(ask)
        return {
            **data, "best_bid": bid, "best_ask": ask,
            "spread": round(ask - bid, 4), "midpoint": round((bid + ask) / 2, 4),
        }

    return _coerce
