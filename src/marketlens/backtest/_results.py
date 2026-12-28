from __future__ import annotations

import dataclasses
import importlib.metadata
import json
import os
import shutil
import sys
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd

from marketlens.backtest._fees import (
    FeeModel,
    FlatFeeModel,
    PolymarketFeeModel,
    ZeroFeeModel,
)
from marketlens.backtest._types import (
    Fill,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    SettlementRecord,
)
from marketlens.backtest._portfolio import Portfolio

if TYPE_CHECKING:
    from marketlens.backtest._engine import BacktestConfig

_FORMAT_VERSION = 2


def _win_loss_stats(nets: list[float]) -> dict[str, float]:
    """Win and loss statistics over net P&L per traded market."""
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0
    no_loss = float("inf") if wins else 0.0
    return {
        "win_rate": len(wins) / len(nets) if nets else 0.0,
        "profit_factor": sum(wins) / abs(sum(losses)) if losses else no_loss,
        "expectancy": sum(nets) / len(nets) if nets else 0.0,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "payoff_ratio": avg_win / abs(avg_loss) if losses else no_loss,
    }


class BacktestResult:
    def __init__(
        self,
        portfolio: Portfolio,
        orders: list[Order],
        settlements: list[SettlementRecord],
        equity_curve: list[dict],
        cash_rejected: int = 0,
        *,
        config: "BacktestConfig | None" = None,
        targets: dict | None = None,
        market_names: dict[str, str] | None = None,
        periods_per_year: float | None = None,
        skipped: list | None = None,
        coverage: dict | None = None,
        market_series: dict[str, str] | None = None,
    ) -> None:
        self._portfolio = portfolio
        self._orders = orders
        self._settlements = settlements
        self._equity_curve = equity_curve
        self._fills = [f for o in orders for f in o.fills]
        self.cash_rejected = cash_rejected
        self.config = config
        self.targets = dict(targets) if targets else {}
        self.market_names: dict[str, str] = dict(market_names) if market_names else {}
        self.initial_cash = portfolio.initial_cash
        # Markets inside the window that contributed no events (SkippedMarket
        # rows), and per target the span of the data it replayed (the series'
        # own span when the window held nothing):
        # {target: {"kind", "data_start", "data_end", "collection_tier"}}.
        self.skipped: list = list(skipped) if skipped else []
        self.markets_skipped = len(self.skipped)
        self.coverage: dict[str, dict] = dict(coverage) if coverage else {}

        # One entry per traded market, however its position ended: sold, merged,
        # settled or still open. Every per-market statistic reads these, and
        # their pnl - fees adds up to total_pnl.
        self._markets: dict[str, dict] = {
            mid: {"series_id": (market_series or {}).get(mid), **made}
            for mid, made in portfolio.market_results().items()
        }

        initial = portfolio.initial_cash
        final_equity = portfolio.equity

        self.total_pnl = final_equity - initial
        self.total_return = (final_equity - initial) / initial if initial else 0.0
        self.total_trades = len(self._fills)
        self.markets_traded = len({f.market_id for f in self._fills})
        self.total_fees = portfolio.total_fees

        # Fee drag
        total_volume = sum(f.price * f.size for f in self._fills)
        self.fee_drag_bps = (
            portfolio.total_fees / total_volume * 10_000 if total_volume > 0 else 0.0
        )

        # Win rate, profit factor, expectancy, average win and loss, payoff ratio
        nets = [m["pnl"] - m["fees"] for m in self._markets.values()]
        for name, value in _win_loss_stats(nets).items():
            setattr(self, name, value)

        # Per-market returns on the cash put in (shared by Sharpe & Sortino)
        returns = [(m["pnl"] - m["fees"]) / m["cost"] for m in self._markets.values()]

        # Sharpe ratio
        self.sharpe_ratio: float | None = None
        if len(returns) >= 2:
            mean_r = sum(returns) / len(returns)
            var_r = sum((r - mean_r) ** 2 for r in returns) / (len(returns) - 1)
            std_r = var_r**0.5
            if std_r > 0:
                self.sharpe_ratio = mean_r / std_r

        # Sortino ratio
        self.sortino_ratio: float | None = None
        if len(returns) >= 2:
            neg_returns = [r for r in returns if r < 0]
            if neg_returns:
                mean_r = sum(returns) / len(returns)
                downside_var = sum(r**2 for r in neg_returns) / len(returns)
                downside_dev = downside_var**0.5
                if downside_dev > 0:
                    self.sortino_ratio = mean_r / downside_dev

        # Max drawdown & max drawdown duration
        if equity_curve:
            peak = initial
            max_dd = 0.0
            dd_start: int | None = None
            max_dur = 0
            for point in equity_curve:
                eq = float(point["equity"])
                if eq >= peak:
                    if dd_start is not None:
                        dur = point["t"] - dd_start
                        if dur > max_dur:
                            max_dur = dur
                        dd_start = None
                    peak = eq
                else:
                    if dd_start is None:
                        dd_start = point["t"]
                    dd = (peak - eq) / peak
                    if dd > max_dd:
                        max_dd = dd
            if dd_start is not None:
                dur = equity_curve[-1]["t"] - dd_start
                if dur > max_dur:
                    max_dur = dur
            self.max_drawdown = max_dd
            self.max_drawdown_duration: int = max_dur
        else:
            self.max_drawdown = 0.0
            self.max_drawdown_duration = 0

        # Avg entry price
        buy_fills = [f for f in self._fills if f.side.value.startswith("BUY")]
        if buy_fills:
            total_cost = sum(f.price * f.size for f in buy_fills)
            total_size = sum(f.size for f in buy_fills)
            self.avg_entry_price = total_cost / total_size
        else:
            self.avg_entry_price = 0.0

        # Avg holding period (ms): first fill to settlement, to the end of the run
        # if still held, or to the last fill if the position was closed.
        first: dict[str, int] = {}
        last: dict[str, int] = {}
        for f in self._fills:
            first[f.market_id] = min(f.timestamp, first.get(f.market_id, f.timestamp))
            last[f.market_id] = max(f.timestamp, last.get(f.market_id, f.timestamp))
        if equity_curve:
            last.update((p.market_id, equity_curve[-1]["t"]) for p in portfolio.positions() if p.cost_basis > 0)
        last.update((s.market_id, s.resolved_at) for s in settlements)
        durations = [last[mid] - t for mid, t in first.items()]
        self.avg_holding_ms = sum(durations) // len(durations) if durations else 0

        # Capital utilization
        if equity_curve and initial > 0:
            avg_cash = sum(float(p["cash"]) for p in equity_curve) / len(equity_curve)
            self.capital_utilization = max(0.0, 1 - avg_cash / initial)
        else:
            self.capital_utilization = 0.0

        # Turnover: total traded notional over average equity. Defined in both
        # modes, so it is always a number (never None).
        if equity_curve:
            avg_equity = sum(float(p["equity"]) for p in equity_curve) / len(equity_curve)
            self.turnover = total_volume / avg_equity if avg_equity > 0 else 0.0
        else:
            self.turnover = 0.0

        # Time-series risk (alpha mode): annualized Sharpe/Sortino/volatility from
        # the dense per-bar equity curve, replacing the per-market Sharpe and
        # Sortino above (which suit the irregular tick curve). ``None`` for tick.
        self.volatility: float | None = None
        if periods_per_year is not None and equity_curve:
            by_t: dict[int, float] = {}
            for p in equity_curve:
                by_t[int(p["t"])] = float(p["equity"])
            eqs = [by_t[t] for t in sorted(by_t)]
            rets = [
                (eqs[i] - eqs[i - 1]) / eqs[i - 1]
                for i in range(1, len(eqs)) if eqs[i - 1] > 0
            ]
            if len(rets) >= 2:
                ann = periods_per_year ** 0.5
                mean_r = sum(rets) / len(rets)
                std_r = (sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)) ** 0.5
                self.volatility = std_r * ann
                self.sharpe_ratio = (mean_r / std_r) * ann if std_r > 0 else None
                downside = [r for r in rets if r < 0]
                dd = (sum(r * r for r in downside) / len(rets)) ** 0.5 if downside else 0.0
                self.sortino_ratio = (mean_r / dd) * ann if dd > 0 else None

    def summary(self) -> dict[str, Any]:
        s: dict[str, Any] = {
            "total_pnl": f"{self.total_pnl:.4f}",
            "total_return": f"{self.total_return:.2%}",
            "win_rate": f"{self.win_rate:.2%}",
            "profit_factor": f"{self.profit_factor:.2f}",
            "max_drawdown": f"{self.max_drawdown:.2%}",
            "sharpe_ratio": (
                f"{self.sharpe_ratio:.2f}" if self.sharpe_ratio is not None else "N/A"
            ),
            "sortino_ratio": (
                f"{self.sortino_ratio:.2f}" if self.sortino_ratio is not None else "N/A"
            ),
            "volatility": (
                f"{self.volatility:.2%}" if self.volatility is not None else "N/A"
            ),
            "turnover": f"{self.turnover:.2f}",
            "expectancy": f"{self.expectancy:.4f}",
            "avg_win": f"{self.avg_win:.4f}",
            "avg_loss": f"{self.avg_loss:.4f}",
            "payoff_ratio": f"{self.payoff_ratio:.2f}",
            "avg_holding_ms": self.avg_holding_ms,
            "capital_utilization": f"{self.capital_utilization:.1%}",
            "max_drawdown_duration_ms": self.max_drawdown_duration,
            "total_trades": self.total_trades,
            "markets_traded": self.markets_traded,
            "total_fees": f"{self.total_fees:.4f}",
            "fee_drag_bps": f"{self.fee_drag_bps:.1f}",
            "avg_entry_price": f"{self.avg_entry_price:.4f}",
        }
        if self.cash_rejected > 0:
            s["cash_rejected"] = self.cash_rejected
        if self.markets_skipped > 0:
            s["markets_skipped"] = self.markets_skipped
        if self.coverage:
            s["coverage"] = {
                t: f"{c.get('kind')} {c.get('data_start')} to {c.get('data_end') if c.get('data_end') is not None else 'now'} ({c.get('collection_tier')})"
                for t, c in self.coverage.items()
            }
        return s

    def __repr__(self) -> str:
        s = self.summary()
        lines = ["BacktestResult("]
        for k, v in s.items():
            lines.append(f"  {k}={v}")
        lines.append(")")
        return "\n".join(lines)

    def trades_df(self):
        """All fills as a DataFrame."""
        if not self._fills:
            return pd.DataFrame()
        rows = [
            {
                "t": f.timestamp,
                "market_id": f.market_id,
                "side": f.side.value,
                "price": f.price,
                "size": f.size,
                "fee": f.fee,
                "is_maker": f.is_maker,
            }
            for f in self._fills
        ]
        df = pd.DataFrame(rows)
        df["t"] = pd.to_datetime(df["t"], unit="ms", utc=True)
        return df.set_index("t")

    def orders_df(self):
        """All orders as a DataFrame."""
        if not self._orders:
            return pd.DataFrame()
        rows = [
            {
                "t": o.submitted_at,
                "market_id": o.market_id,
                "side": o.side.value,
                "order_type": o.order_type.value,
                "size": o.size,
                "limit_price": o.limit_price,
                "status": o.status.value,
                "filled_size": o.filled_size,
                "avg_fill_price": o.avg_fill_price,
                "total_fees": o.total_fees,
            }
            for o in self._orders
        ]
        df = pd.DataFrame(rows)
        df["t"] = pd.to_datetime(df["t"], unit="ms", utc=True)
        return df.set_index("t")

    def settlements_df(self):
        """Per-market settlement results as a DataFrame."""
        if not self._settlements:
            return pd.DataFrame()
        rows = [
            {
                "market_id": s.market_id,
                "series_id": s.series_id,
                "side": s.side.value,
                "shares": s.shares,
                "avg_entry_price": s.avg_entry_price,
                "settlement_price": s.settlement_price,
                "pnl": s.pnl,
                "fees": s.fees,
                "winning_outcome": s.winning_outcome,
                "resolved_at": s.resolved_at,
            }
            for s in self._settlements
        ]
        df = pd.DataFrame(rows)
        if "resolved_at" in df.columns:
            df["resolved_at"] = pd.to_datetime(df["resolved_at"], unit="ms", utc=True)
        return df

    def equity_df(self):
        """Equity curve as a DataFrame."""
        if not self._equity_curve:
            return pd.DataFrame()
        df = pd.DataFrame(self._equity_curve)
        df["t"] = pd.to_datetime(df["t"], unit="ms", utc=True)
        return df.set_index("t")

    def by_series(self) -> dict[str | None, dict]:
        """Per-series breakdown of backtest results."""
        groups: dict[str | None, dict[str, dict]] = {}
        for mid, m in self._markets.items():
            groups.setdefault(m["series_id"], {})[mid] = m

        result: dict[str | None, dict] = {}
        for sid, markets in groups.items():
            nets = [m["pnl"] - m["fees"] for m in markets.values()]
            result[sid] = {
                "total_pnl": sum(nets),
                "total_fees": sum(m["fees"] for m in markets.values()),
                **_win_loss_stats(nets),
                "markets_traded": len(markets),
                "total_trades": sum(f.market_id in markets for f in self._fills),
            }
        return result

    def to_dataframe(self):
        """Alias for ``settlements_df()`` (SDK convention)."""
        return self.settlements_df()

    # ── Visualization ─────────────────────────────────────────────

    def show(
        self,
        *others: "BacktestResult",
        labels: list[str] | None = None,
        title: str | None = None,
        open_browser: bool = True,
    ) -> None:
        from marketlens.backtest._dashboard import show as _show

        _show(self, *others, labels=labels, title=title, open_browser=open_browser)

    @classmethod
    def dashboard(
        cls,
        *paths: str | Path,
        labels: list[str] | None = None,
        title: str | None = None,
        open_browser: bool = True,
    ) -> None:
        from marketlens.backtest._dashboard import dashboard as _dashboard

        _dashboard(*paths, labels=labels, title=title, open_browser=open_browser)

    # ── Persistence ───────────────────────────────────────────────

    def save(self, path: str | Path, *, overwrite: bool = False) -> Path:
        out = Path(path)
        if out.exists():
            if not overwrite:
                raise FileExistsError(
                    f"{out} already exists. Pass overwrite=True to replace it."
                )
            shutil.rmtree(out)
        out.mkdir(parents=True)

        _write_trades_parquet(out / "trades.parquet", self._fills)
        _write_orders_parquet(out / "orders.parquet", self._orders)
        _write_settlements_parquet(out / "settlements.parquet", self._settlements)
        _write_equity_parquet(out / "equity.parquet", self._equity_curve)

        manifest = {
            "format_version": _FORMAT_VERSION,
            "marketlens_version": _sdk_version(),
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "config": _serialize_config(self.config),
            "targets": dict(self.targets),
            "metrics": self._metrics_dict(),
            "cash_rejected": self.cash_rejected,
            "initial_cash": self.initial_cash,
            "market_names": self.market_names,
            "markets": self._markets,
            "skipped": [sk.model_dump() for sk in self.skipped],
            "coverage": self.coverage,
        }
        with open(out / "manifest.json", "w") as f:
            json.dump(manifest, f, indent=2)
        _log_status(f"Backtest saved to {out}")
        return out

    @classmethod
    def load(cls, path: str | Path) -> "BacktestResult":
        src = Path(path)
        with open(src / "manifest.json") as f:
            manifest = json.load(f)

        fmt = manifest.get("format_version")
        if fmt != _FORMAT_VERSION:
            raise ValueError(
                f"Unsupported format_version {fmt!r} (expected {_FORMAT_VERSION}). "
                f"Saved by marketlens=={manifest.get('marketlens_version')!r}."
            )
        saved_v = manifest.get("marketlens_version")
        if saved_v and saved_v != _sdk_version():
            warnings.warn(
                f"Loading backtest saved with marketlens=={saved_v!r}; "
                f"current is {_sdk_version()!r}.",
                stacklevel=2,
            )

        obj = cls.__new__(cls)
        obj._portfolio = None  # type: ignore[assignment]
        obj.cash_rejected = int(manifest.get("cash_rejected", 0))
        obj.initial_cash = float(manifest.get("initial_cash", 0.0))
        obj.config = _deserialize_config(manifest.get("config"))
        obj.targets = manifest.get("targets") or {}
        obj.market_names = manifest.get("market_names") or {}
        from marketlens.backtest._types import SkippedMarket
        obj.skipped = [SkippedMarket.model_validate(sk) for sk in manifest.get("skipped") or []]
        obj.markets_skipped = len(obj.skipped)
        obj.coverage = dict(manifest.get("coverage") or {})

        obj._orders, obj._fills = _read_orders_and_fills(src)
        obj._settlements = _read_settlements(src)
        obj._equity_curve = _read_equity(src)
        # Runs saved before 1.8.17 hold per-market P&L in their settlements only.
        obj._markets = manifest.get("markets") or {
            s.market_id: {"series_id": s.series_id, "pnl": s.pnl, "fees": s.fees,
                          "cost": s.avg_entry_price * s.shares}
            for s in obj._settlements
        }

        # Defaults so runs saved before these fields existed still expose them.
        obj.volatility = None
        obj.turnover = None

        for key, val in (manifest.get("metrics") or {}).items():
            if key in ("profit_factor", "payoff_ratio"):
                val = _restore_float(val)
            setattr(obj, key, val)
        return obj

    def _metrics_dict(self) -> dict[str, Any]:
        return {
            "total_pnl": self.total_pnl,
            "total_return": self.total_return,
            "total_trades": self.total_trades,
            "markets_traded": self.markets_traded,
            "total_fees": self.total_fees,
            "fee_drag_bps": self.fee_drag_bps,
            "win_rate": self.win_rate,
            "profit_factor": _json_float(self.profit_factor),
            "sharpe_ratio": self.sharpe_ratio,
            "sortino_ratio": self.sortino_ratio,
            "max_drawdown": self.max_drawdown,
            "max_drawdown_duration": self.max_drawdown_duration,
            "avg_entry_price": self.avg_entry_price,
            "expectancy": self.expectancy,
            "avg_win": self.avg_win,
            "avg_loss": self.avg_loss,
            "payoff_ratio": _json_float(self.payoff_ratio),
            "avg_holding_ms": self.avg_holding_ms,
            "capital_utilization": self.capital_utilization,
            "volatility": self.volatility,
            "turnover": self.turnover,
        }


class MultiBacktestResult:
    """Results from running several strategies over the same targets.

    Behaves like a sequence of :class:`BacktestResult` (index, iterate, ``len``)
    and overlays them in one dashboard via :meth:`show`.
    """

    def __init__(
        self,
        results: list[BacktestResult],
        labels: list[str] | None = None,
    ) -> None:
        if not results:
            raise ValueError("MultiBacktestResult requires at least one result.")
        if labels is not None and len(labels) != len(results):
            raise ValueError(
                f"labels length ({len(labels)}) must match results length ({len(results)})."
            )
        self.results = list(results)
        self.labels = list(labels) if labels else [
            f"strategy_{i + 1}" for i in range(len(results))
        ]

    def __len__(self) -> int:
        return len(self.results)

    def __iter__(self):
        return iter(self.results)

    def __getitem__(self, key: int | str) -> BacktestResult:
        if isinstance(key, str):
            return self.results[self.labels.index(key)]
        return self.results[key]

    def summary(self) -> dict[str, Any]:
        return {lbl: r.summary() for lbl, r in zip(self.labels, self.results)}

    def __repr__(self) -> str:
        lines = ["MultiBacktestResult("]
        for lbl, r in zip(self.labels, self.results):
            lines.append(
                f"  {lbl}: pnl={r.total_pnl:.2f} return={r.total_return:.2%} "
                f"win_rate={r.win_rate:.2%} trades={r.total_trades}"
            )
        lines.append(")")
        return "\n".join(lines)

    def show(
        self,
        *labels: str,
        title: str | None = None,
        open_browser: bool = True,
    ) -> None:
        """Open one dashboard overlaying every run.

        Pass a name per run to label them (defaults to the labels the runs
        were created with). The server blocks until Ctrl+C.
        """
        from marketlens.backtest._dashboard import show as _show

        names = list(labels) if labels else self.labels
        if len(names) != len(self.results):
            raise ValueError(
                f"got {len(names)} names for {len(self.results)} runs."
            )
        _show(*self.results, labels=names, title=title, open_browser=open_browser)

    def save(self, directory: str | Path, *, overwrite: bool = False) -> Path:
        """Save each run under ``directory/<label>``."""
        out = Path(directory)
        out.mkdir(parents=True, exist_ok=True)
        for lbl, r in zip(self.labels, self.results):
            r.save(out / lbl, overwrite=overwrite)
        return out

    @classmethod
    def load(cls, directory: str | Path) -> "MultiBacktestResult":
        """Load runs saved by :meth:`save` (each under ``directory/<label>``).

        Subdirectory names become the labels; runs load in label order.
        """
        root = Path(directory)
        run_dirs = sorted(
            p for p in root.iterdir() if (p / "manifest.json").exists()
        )
        if not run_dirs:
            raise ValueError(f"No saved runs found under {root}.")
        return cls(
            [BacktestResult.load(p) for p in run_dirs],
            labels=[p.name for p in run_dirs],
        )

    @classmethod
    def dashboard(
        cls,
        directory: str | Path,
        *,
        labels: list[str] | None = None,
        title: str | None = None,
        open_browser: bool = True,
    ) -> None:
        """Load runs saved by :meth:`save` from ``directory`` and open the dashboard."""
        multi = cls.load(directory)
        names = labels if labels else multi.labels
        multi.show(*names, title=title, open_browser=open_browser)


# ── Persistence helpers ───────────────────────────────────────────


def _sdk_version() -> str:
    try:
        return importlib.metadata.version("marketlens")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _log_status(message: str) -> None:
    if os.environ.get("MARKETLENS_PROGRESS", "").strip().lower() in {"0", "false", "no", "off"}:
        return
    try:
        sys.stderr.write(f"· {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _json_float(v: float | None) -> float | str | None:
    """Render inf/-inf as strings so the manifest stays strict-JSON."""
    if v is None:
        return None
    if v == float("inf"):
        return "inf"
    if v == float("-inf"):
        return "-inf"
    if v != v:  # NaN
        return None
    return v


def _restore_float(v: Any) -> float | None:
    if v is None:
        return None
    if v == "inf":
        return float("inf")
    if v == "-inf":
        return float("-inf")
    return float(v)


def _serialize_fee_model(model: FeeModel | None) -> dict | None:
    if model is None:
        return None
    if isinstance(model, ZeroFeeModel):
        return {"type": "zero"}
    if isinstance(model, FlatFeeModel):
        return {"type": "flat", "fee_per_share": model._fee}
    if isinstance(model, PolymarketFeeModel):
        return {
            "type": "polymarket",
            "fee_rate": model._fee_rate,
            "exponent": model._exponent,
        }
    return None


def _deserialize_fee_model(data: dict | None) -> FeeModel | None:
    if not data:
        return None
    t = data.get("type")
    if t == "zero":
        return ZeroFeeModel()
    if t == "flat":
        return FlatFeeModel(float(data["fee_per_share"]))
    if t == "polymarket":
        return PolymarketFeeModel(
            float(data["fee_rate"]),
            exponent=int(data.get("exponent", 1)),
        )
    return None


def _serialize_config(config: "BacktestConfig | None") -> dict | None:
    if config is None:
        return None
    out: dict[str, Any] = {}
    for f in dataclasses.fields(config):
        val = getattr(config, f.name)
        if f.name == "fee_model":
            out["fee_model"] = _serialize_fee_model(val)
            out["fee_model_repr"] = repr(val) if val is not None else None
        else:
            out[f.name] = val
    return out


def _deserialize_config(data: dict | None) -> "BacktestConfig | None":
    if not data:
        return None
    from marketlens.backtest._engine import BacktestConfig

    field_names = {f.name for f in dataclasses.fields(BacktestConfig)}
    kwargs: dict[str, Any] = {}
    for k, v in data.items():
        if k == "fee_model":
            kwargs["fee_model"] = _deserialize_fee_model(v)
        elif k == "fee_model_repr":
            continue
        elif k in field_names:
            kwargs[k] = v
    return BacktestConfig(**kwargs)


def _write_trades_parquet(path: Path, fills: list[Fill]) -> None:
    cols = ["order_id", "market_id", "side", "price", "size", "fee", "timestamp", "is_maker"]
    if not fills:
        df = pd.DataFrame({c: [] for c in cols})
    else:
        df = pd.DataFrame([
            {
                "order_id": f.order_id,
                "market_id": f.market_id,
                "side": f.side.value,
                "price": f.price,
                "size": f.size,
                "fee": f.fee,
                "timestamp": f.timestamp,
                "is_maker": f.is_maker,
            }
            for f in fills
        ])
    df.to_parquet(path, index=False)


def _write_orders_parquet(path: Path, orders: list[Order]) -> None:
    cols = [
        "id", "market_id", "side", "order_type", "size", "limit_price",
        "submitted_at", "status", "filled_size", "avg_fill_price",
        "total_fees", "cancel_after",
    ]
    if not orders:
        df = pd.DataFrame({c: [] for c in cols})
    else:
        df = pd.DataFrame([
            {
                "id": o.id,
                "market_id": o.market_id,
                "side": o.side.value,
                "order_type": o.order_type.value,
                "size": o.size,
                "limit_price": o.limit_price,
                "submitted_at": o.submitted_at,
                "status": o.status.value,
                "filled_size": o.filled_size,
                "avg_fill_price": o.avg_fill_price,
                "total_fees": o.total_fees,
                "cancel_after": o.cancel_after,
            }
            for o in orders
        ])
    df.to_parquet(path, index=False)


def _write_settlements_parquet(path: Path, settlements: list[SettlementRecord]) -> None:
    cols = [
        "market_id", "series_id", "side", "shares", "avg_entry_price",
        "settlement_price", "pnl", "fees", "winning_outcome", "resolved_at",
    ]
    if not settlements:
        df = pd.DataFrame({c: [] for c in cols})
    else:
        df = pd.DataFrame([
            {
                "market_id": s.market_id,
                "series_id": s.series_id,
                "side": s.side.value,
                "shares": s.shares,
                "avg_entry_price": s.avg_entry_price,
                "settlement_price": s.settlement_price,
                "pnl": s.pnl,
                "fees": s.fees,
                "winning_outcome": s.winning_outcome,
                "resolved_at": s.resolved_at,
            }
            for s in settlements
        ])
    df.to_parquet(path, index=False)


def _write_equity_parquet(path: Path, equity_curve: list[dict]) -> None:
    cols = ["t", "market_id", "cash", "equity", "pnl"]
    if not equity_curve:
        df = pd.DataFrame({c: [] for c in cols})
    else:
        df = pd.DataFrame(equity_curve, columns=cols)
    df.to_parquet(path, index=False)


def _read_orders_and_fills(src: Path) -> tuple[list[Order], list[Fill]]:
    fills_by_order: dict[str, list[Fill]] = {}
    fills_df = pd.read_parquet(src / "trades.parquet")
    fills: list[Fill] = []
    for _, row in fills_df.iterrows():
        f = Fill(
            order_id=str(row["order_id"]),
            market_id=str(row["market_id"]),
            side=OrderSide(row["side"]),
            price=float(row["price"]),
            size=float(row["size"]),
            fee=float(row["fee"]),
            timestamp=int(row["timestamp"]),
            is_maker=bool(row["is_maker"]),
        )
        fills.append(f)
        fills_by_order.setdefault(f.order_id, []).append(f)

    orders_df = pd.read_parquet(src / "orders.parquet")
    orders: list[Order] = []
    for _, row in orders_df.iterrows():
        oid = str(row["id"])
        orders.append(Order(
            id=oid,
            market_id=str(row["market_id"]),
            side=OrderSide(row["side"]),
            order_type=OrderType(row["order_type"]),
            size=float(row["size"]),
            limit_price=_or_none(row["limit_price"], cast=float),
            submitted_at=int(row["submitted_at"]),
            status=OrderStatus(row["status"]),
            filled_size=float(row["filled_size"]),
            avg_fill_price=_or_none(row["avg_fill_price"], cast=float),
            total_fees=float(row["total_fees"]),
            fills=fills_by_order.get(oid, []),
            cancel_after=_or_none(row["cancel_after"], cast=int),
        ))
    return orders, fills


def _read_settlements(src: Path) -> list[SettlementRecord]:
    df = pd.read_parquet(src / "settlements.parquet")
    out: list[SettlementRecord] = []
    for _, row in df.iterrows():
        out.append(SettlementRecord(
            market_id=str(row["market_id"]),
            series_id=_or_none(row["series_id"]),
            side=PositionSide(row["side"]),
            shares=float(row["shares"]),
            avg_entry_price=float(row["avg_entry_price"]),
            settlement_price=float(row["settlement_price"]),
            pnl=float(row["pnl"]),
            fees=float(row["fees"]),
            winning_outcome=_or_none(row["winning_outcome"]),
            resolved_at=int(row["resolved_at"]),
        ))
    return out


def _read_equity(src: Path) -> list[dict]:
    df = pd.read_parquet(src / "equity.parquet")
    out: list[dict] = []
    for _, row in df.iterrows():
        out.append({
            "t": int(row["t"]),
            "market_id": str(row["market_id"]),
            "cash": float(row["cash"]),
            "equity": float(row["equity"]),
            "pnl": float(row["pnl"]),
        })
    return out


def _or_none(v: Any, cast: Any = str) -> Any:
    """Pandas/parquet round-trips missing values as NaN; normalize to None
    and cast the rest. Use ``cast=int`` for integer columns.
    """
    if v is None:
        return None
    try:
        if v != v:  # NaN
            return None
    except TypeError:
        pass
    try:
        out = cast(v)
    except (TypeError, ValueError):
        return None
    if cast is str and (not out or out == "None"):
        return None
    return out
