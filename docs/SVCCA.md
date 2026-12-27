# Semantic-Verified Cross-Contract Arbitrage (SVCCA)

Research-only strategy using Marketlens's existing tick backtester. No live
orders are sent. The two supported proofs are:

- `YES(lower threshold) + NO(higher threshold) >= 1` when the higher YES
  interval is a strict subset of the lower YES interval under identical
  settlement rules.
- One YES share in each interval of a proved exact partition pays $1 in every
  admissible state.

`ContractSemantics` in `src/marketlens/strategies/semantics.py` is the
exchange-neutral interface. An eventual SGX adapter would populate it from
actual SGX contract rules and supply Marketlens-compatible book, fee, tick,
minimum-size and settlement data. No SGX contract is presumed to exist.

## Reproduce the public Apple sample

From the repository root in PowerShell:

```powershell
git clone https://github.com/marketlenstrade/polymarket-historical-data.git ..\polymarket-historical-data
python -m pip install -e .
python examples/backtest_svcca.py --data-dir ..\polymarket-historical-data\apple-weekly-2026-06-12 --output reports\svcca-apple
```

The script refuses missing local Parquet files, so it cannot trigger an API
download. Without `--rules`, CSV metadata is used only for a no-trade audit.
Each latency directory contains orders, fills, settlement, rejected-candidate
and per-portfolio accounting files, plus a JSON report. The sample has 11
markets and 151,639 compact history rows. Compact data preserves full depth
at snapshot and trade boundaries but folds intervening level updates; it
cannot establish every sub-second arbitrage window.

To test a verified event, supply `--rules path\to\rules.json` and set
`MARKETLENS_API_KEY`. The runner then obtains official market metadata through
the SDK, reuses the local Parquet history, and still refuses to download a
missing file. The manifest has `contracts` (one JSON object per
`ContractSemantics`, including historical `tick_size`, `min_order_shares`,
`min_order_notional`, and a `yes_interval` object with
`lower`, `upper`, `lower_closed`, `upper_closed`) and `partitions` (explicit
lists of market IDs). A null interval endpoint means an unbounded tail.
Every contract needs a contemporaneous resolution-rule capture with a real
`rules_captured_at` timestamp and common measurement-rule hash. The analyst
must substantiate the source, publication, revision, cancellation, void and
dispute fields. Question text alone only proposes candidate intervals.
Do not backdate a current rules page to authorize historical trades.

The default runner models a flat fee allowance of $0.01 per share per trade, 20
basis points of adverse execution on crossing limits, a $0.005/share safety
allowance, a 1-second maximum quote age, and 50/250/500/1,000 ms submission
delays. It holds separate YES and NO positions, waits 250 ms after a failed
hedge before canceling, and submits an unwind at current depth. The engine's
5-second settlement delay can postpone that unwind further. Every acquired
position remains in account P&L even when the hedge fails. `attempts.json`
must be checked against `orders.csv` and `fills.csv`; an expected edge is not
profit. Set `--fee-per-share` to an upper bound on the actual fee for **every**
selected market; this model is unsuitable if the exchange charges a higher or
more complex schedule that cannot be bounded this way. The implementation
conservatively enters at most one portfolio per
market in a run, preventing repeated use of displayed liquidity at the cost
of missing later opportunities.

The paired crossing limits expire immediately after their taker activation.
Any unfilled remainder is rejected or marked expired; it cannot rest as an
unmodeled maker order. Passive strategies would instead require full-firehose
history and `queue_position=True`.

## Current data boundary

The [public Apple sample](https://github.com/marketlenstrade/polymarket-historical-data/tree/main/apple-weekly-2026-06-12)
contains labels and exact outcomes but no pre-event version of the complete
resolution rules or historical tick-size record. The [current Polymarket event
page](https://polymarket.com/event/aapl-week-june-12-2026) identifies the
resolution source; the public Gamma event metadata now explains boundary
handling, but it is retrieved after settlement. It cannot establish what a
strategy knew during the replay. All 11 labels are therefore rejected for
historical trading. The resulting $0 account change is a no-trade result,
not evidence that a tradable opportunity did not exist.

The public `archive-index.csv` lists `crude-oil-cl-hit`,
`crude-oil-cl-settle`, `wti-crude-oil-hit-price-weekly`, `fomc`,
`gdp-quarterly`, and `ships-transit-the-strait-of-hormuz`. The current API
returned HTTP 401 without `MARKETLENS_API_KEY`, so current IDs, coverage,
subscription access and export cost were not confirmed. No large export was
requested. Before any export, use `client.series.get()` for each slug and
`client.exports.download_series(..., dry_run=True)` for the exact window, then
review the returned coverage and cost.

The [Shi and Zhai paper](https://arxiv.org/abs/2610.23517) and
[Saguillo et al. paper](https://drops.dagstuhl.de/entities/document/10.4230/LIPIcs.AFT.2025.27)
motivate the structural proofs. Their aggregate returns are not used as this
strategy's performance estimate.
