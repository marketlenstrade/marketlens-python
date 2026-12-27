# Apple weekly SVCCA replay, June 5–12, 2026

**NO VERIFIED EDGE.** The public sample contains 11 contracts in one event,
151,639 compact order-book/trade rows, and an official recorded winner
(`$290–$295`). The 11 question labels suggest a complete price partition,
but the sample does not preserve a pre-event resolution-rule version. The
current rule text is post-event information and was not used to authorize
historical trades.

| Submission delay | Verified relationships | Pricing violations admitted | Completed portfolios | Hedge failures | Net account P&L |
| --- | ---: | ---: | ---: | ---: | ---: |
| 50 ms | 0 | 0 | 0 | 0 | $0.00 |
| 250 ms | 0 | 0 | 0 | 0 | $0.00 |
| 500 ms | 0 | 0 | 0 | 0 | $0.00 |
| 1,000 ms | 0 | 0 | 0 | 0 | $0.00 |

Each delay has 11 settlement-definition rejections, zero orders, zero fills,
zero realized trades, zero fees and zero drawdown. The no-trade P&L is not a
historical profitability estimate. Commodity, freight and macro categories
have no replayed history in this report; fee sensitivity and holdout results
are inapplicable without verified candidate trades. The static published
catalog lists the requested series, but an unauthenticated live API request
returned 401, so current series availability and export cost remain unknown.
The replayed data repository was at commit
`6eb9b8efda545eddafb2a8f75acb4bcbca6db019`; each JSON report also records
the exact `markets.csv` hash.

| Published catalog series | Markets | Last listed close |
| --- | ---: | --- |
| `crude-oil-cl-hit` | 224 | 2026-10-01 |
| `crude-oil-cl-settle` | 16 | 2026-06-30 |
| `wti-crude-oil-hit-price-weekly` | 347 | 2026-09-18 |
| `ships-transit-the-strait-of-hormuz` | 21 | 2026-09-13 |
| `fomc` | 23 | 2026-09-16 |
| `gdp-quarterly` | 14 | 2026-07-30 |

These are [published index](https://github.com/marketlenstrade/polymarket-historical-data/blob/main/archive-index.csv)
entries, not confirmed live API results or downloaded histories.

See [the implementation and replay instructions](../../docs/SVCCA.md).
Market IDs, the sample CSV SHA-256, all preflight reasons and blank trade logs
are retained in each `latency-*` directory. Data: Marketlens public sample,
CC BY 4.0. This is simulated historical research, not real-money profit.
