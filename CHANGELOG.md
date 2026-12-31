# Changelog

All notable changes to the `marketlens` Python SDK, version by version.

## [1.8.20] 2026-12-31

* A backtest skips a resolved market that has no order book with the reason `no order book`, without asking for its history first. An `AlphaStrategy` with `price="close"` still replays it from candles; with the default `price="mid"` it used to be left out without a word and is now listed on `result.skipped`.
* A backtest over several series says once, in one line, how many markets have no order book.
* The MCP `run_backtest` tool takes `resolution` and `price`, so an agent can run an `AlphaStrategy` on trade candles.
* The MCP server no longer says that a market without an order book has no trades or candles, and no longer adds that hint to errors that are not about the order book.
* Docs: order books start 2026-03-01, later for some kinds of markets; trades and candles can reach further back. A resolved market whose `data_start` is `None` has no order book.

## [1.8.19] 2026-12-30

* Up or down markets carry the prices Polymarket settled them on: `market.strike` is the official price to beat, and the new `market.final_price` and `market.resolution_source` are the price at the close and the source the market settles on. `strike` used to be `None` on these markets. The server sends it to every SDK version. Both prices are `None` where Polymarket published none, as on most daily stock and currency markets. `final_price` is known only after the close, like `winning_outcome`, so a strategy must not read it.
* Docs: `ctx.reference_price()` is Binance spot, which is not the feed up or down markets settle on.

## [1.8.18] 2026-12-29

* `IncompleteExportError` no longer says to wait for a reset when the account's rows do not reset (Archive). It gives the rows needed and the link to add more, and `resets_at` is `None`.
* Docs: the README, the MCP server instructions and both agent skills name Archive next to Pro: $149 once for 10B data rows that never expire, no subscription.

## [1.8.17] 2026-12-28

* Backtest fees are the ones Polymarket charges: a taker pays `shares * rate * price * (1 - price)`, at the last rate the market had, for all its fills. Before, every crypto market used the curve that ended on 2026-03-30, sports used an old rate, and weather, esports, politics, economics and the rest paid nothing. `market.fee_rate` carries the rate when the server knows it, otherwise the category's published rate for the close date applies. Fees a trading app adds on top (builder fees) are not included. `total_fees` and `total_pnl` change for almost every strategy that takes liquidity. `PolymarketFeeModel.for_market(market)` replaces the `crypto()`, `sports()` and `for_category()` constructors.
* An empty book side reads the same everywhere: no bids is a `best_bid` of 0, no asks a `best_ask` of 1, and `midpoint` and `spread` follow from those two. `orderbook.get()` and `metrics()` used to read a missing side as 0.5, and `walk()` and backtests as 0, so the buckets of one weather day added up to 4.5 instead of 1. A check like `if book.best_ask:` therefore no longer detects an empty side: use `book.ask_levels` and `book.bid_levels`. An order with a limit price of exactly 0 or 1 is rejected through `on_reject` instead of raising; a price outside that range still raises.
* `win_rate`, `profit_factor`, `expectancy`, `avg_win`, `avg_loss`, `payoff_ratio`, `sharpe_ratio`, `sortino_ratio`, `avg_holding_ms`, `by_series()` and the dashboard's P&L by market count every traded market, however its position ended. They used to count settlements only, so a strategy that sold before the end showed zeros and a partial exit lost its realized P&L. The parts now add up to `total_pnl`. `settlements_df()` still lists the markets held to resolution.
* `max_drawdown` is the largest fall from a peak as a share of that peak, so it cannot exceed 100%. It was divided by the initial cash.
* A position whose side of the book has no buyers is marked at 0 in the equity curve, not at its entry price. A position bought after its market's last event is marked at that market's last book, also not at its entry price.
* A replay runs to the market's close or to the time Polymarket resolved it, whichever is first. It used to stop at the last order book snapshot, which can come more than a minute earlier, so the last trades of a short market were dropped. Where the resolution time is not recorded, it still stops at that snapshot.
* An order placed in `on_fill` or `on_reject` is no longer lost. With a latency (50 ms by default) it was dropped when the hook ran for an order that had just become active, so a strategy that sold in `on_fill` often kept its position until settlement. It becomes active at the next event after its latency, at the book of that moment. An order cancelled in a hook no longer fills. Results change for strategies that trade from these two hooks.
* A `fee_model` set on `BacktestConfig` is used instead of being replaced by the Polymarket fees.
* `market.deltas_start` is the time from which every book change is recorded. Games can hold snapshots from before kickoff: `market.data_start` says since when, and `orderbook.get(at=...)` and `orderbook.history(after=..., before=...)` read them. A backtest of a game still starts at kickoff.
* A filter the API does not know is no longer ignored silently: the SDK logs the server's warning once, naming the filter and the ones the endpoint takes. Accounts created from January 15, 2027 get an `InvalidParameterError` instead.

## [1.8.16] 2026-12-28

* The MCP server instructions and both agent skills tell the agent to choose the period the question needs, and to say which dates an answer covers and where the rest is when a free key limited it. No other code changes.

## [1.8.15] 2026-12-13

* Docs: the PyPI summary and README say what the data covers, when it starts, what a free key reads and what the full archive costs. No code changes.

## [1.8.14] 2026-11-26

* A streamed `AlphaStrategy` backtest skips a bar whose book has an empty side, as a `data_dir` run already did. The SDK reads a missing side as 0.5, so a streamed run could trade at that made-up price: the README `MomentumTilt` example on one day of `btc-up-or-down-5m` reported billions in profit streamed against a loss from `data_dir`. Both modes now give the same bars, fills and P&L. Streamed alpha results change for any strategy that met a one-sided book; `Strategy` backtests and `data_dir` runs do not change.
* The MCP order book metrics tool reports null for the price, midpoint and spread of an empty side, as the order book tool already did.
* A reused `data_dir` never reads a stale reference price. A `reference-BTC.parquet` from an earlier run counted as present for any window, so a later market read one constant price on every book. Reference files are now named by their window (`reference-BTC-<after>-<before>.parquet`), only the span no file covers is downloaded, so rows already paid for are not billed again, and `ctx.reference_price()` returns `None` outside every file's span. If the download fails, the backtest says once that reference prices come from 1 minute candles. Old `reference-{symbol}.parquet` files keep working for the span they cover.
* An enum passed as a filter is sent as its value, so `status=MarketStatus.ACTIVE` works instead of answering 400.
* `client.series.list(q="...")` searches series by title and slug (a server change, so every version gets it).
* Docs: book level sizes, `bid_depth`, `ask_depth`, trade `size` and candle `volume` are shares, and `impact()` and `slippage()` take a size in shares. History is built after a market resolves, usually within 2 hours.

## [1.8.13] 2026-11-24

* A backtest of a structured series by slug (daily weather, strikes, hit price, rate decisions) selects markets by their own open and close times instead of the event's listed end. Daily weather events list their end at 12:00 UTC on the target day while the markets trade until local midnight, so a window starting after 12:00 UTC silently left that day's markets out. `orderbook.walk` on a structured slug is fixed the same way. Resolving the markets now takes one request instead of one per event.
* On a structured series, extra filters such as `status="resolved"` now apply to its markets, as they already did on rolling series. Fills that land at the same instant in different markets can come in a different order than before; the old order followed each market's live volume and was not stable between runs.
* An `AlphaStrategy` backtest with `data_dir` no longer downloads Binance tick files. `ctx.reference_price()` loads reference candles the first time the strategy calls it, in both streaming and `data_dir` runs, so a strategy that never reads the reference downloads none. A `reference-{symbol}.parquet` already in the directory is still used.
* `ctx.reference_price()` from candles returns the close of the last finished candle. Before, a streamed lookup returned the close of the candle still in progress, up to one candle ahead of the strategy's clock, so streamed strategies that read the reference will see different results. Candles are 1 minute by default, the bar size for bars shorter than a minute, or `reference_resolution=` when you pass it.
* `subtype=` on a series backtest with `data_dir` downloads only that kind of bet. Before, every bet type in the window was downloaded and billed. `exports.download_series` takes `subtype=` too.
* `orderbook.walk(coalesce=True)` over the API returns the compact stream. It used to yield nothing; this was fixed on the server, so earlier versions get it as well.

## [1.8.12] 2026-10-21

* A backtest skips a market that has not resolved yet as "market not resolved yet" instead of "export pending", since history files are built only after a market resolves (usually within 2 hours). "export pending" now means a resolved market whose file is still being built.
* `ExportNotReadyError.last_error` is set only when the export failed. The server's message now explains why a file is not ready, and that explanation used to land in `last_error` as if it were an error.
* The MCP backtest hint for `ExportNotReadyError` says that markets have no history file until they resolve, instead of describing exports as building out of order.

## [1.8.11] 2026-10-01

* A backtest reusing a `data_dir` downloads the markets it has no file for. Before, any history file in the directory stopped the download, so a widened window or an added market replayed only the files already there and skipped the rest as "no history file". Files on disk are never fetched again, and a rerun with every file present makes no download request.
* The Downloading bar counts only the files it fetches (series exports and AlphaStrategy bars), instead of jumping through the files already on disk.
* A market you named that lies outside the window is reported with when it closed (or opens), instead of a data span that could cover the window.

## [1.8.10] 2026-09-30

* `orderbook.walk` over a structured series (strikes, weather buckets) skips a market whose history is not built yet instead of raising `ExportNotReadyError` for the whole walk. Open markets have no history file, so a window that still held one (every weekly strike event until it resolves) used to fail; the backtest engine already skipped them. A single market walk still raises.
* README and examples: windows sized to a small share of the free allowance, the sports block dropped from the general examples, `examples/event_strikes.py` walks `btc-multi-strikes-weekly`.

## [1.8.9] 2026-09-29

* A free series export that does not fit the remaining allowance now delivers the markets that fit, as paid plans do (server side, so older versions get the files too); from 1.8.4 `download_series` then raises `IncompleteExportError`. Only a window where nothing fits raises `FreeAllowanceExhaustedError` (402), replacing the 1.8.5 behavior.
* `IncompleteExportError` is shorter, and on Free it ends with the same allowance and upgrade text as `FreeAllowanceExhaustedError` (from the server's new `SeriesWall.message`), instead of a reset that never comes.
* Typed errors no longer repeat their code in the message: `str(FreeAllowanceExhaustedError)` reads "This export needs..." rather than "FREE_ALLOWANCE_EXHAUSTED: This export needs..." (the traceback and MCP errors already name the class). `.code` is unchanged, and a plain `APIError` keeps the prefix.

## [1.8.8] 2026-09-28

* The free plan window is now per market, server side: a free account reads, in full, every market open in the last 7 days, and a market that ended before them answers `HistoryWindowError` (403). `HistoryWindowError` carries `window_start` and the raw `details` (`data_end`, `upgrade_url`).
* A series backtest (streaming or `data_dir`, tick or alpha) skips the markets that ended before the window under `result.skipped` with the reason "outside the free 7 day window" instead of stopping at the first one; after the first such market the rest are skipped without a request. A market or window you name yourself still raises. `data_dir` reruns keep the reason (saved in `.outside-window`), and `BarsDownloadResult.outside` lists those markets instead of raising.
* Skips are reported once, after the run: one `Skipped N of M markets for '<series>': <reasons>` line per series, the free window reason carrying the upgrade link. The coverage reason reads "no coverage in window" and the file reason "no history file", as in `result.skipped`.
* Streaming requests order book history from 1 ms before a market's replay start (the route's `after` is exclusive), so an event at a market's first millisecond replays as it does from `data_dir`.
* `SeriesDownloadResult.upgrade_url`, set when `outside_window` is not empty.
* MCP: the instructions say a free account reads markets open in the last 7 days.

## [1.8.7] 2026-09-27

* A backtest with `data_dir` on a free account lists the markets in the window that start before the free 7 day window under `result.skipped` with the reason "outside the free 7 day window", instead of "no history file". The status line names each skip reason. `SeriesDownloadResult.outside_window` lists those market ids (empty against older servers).

## [1.8.6] 2026-09-27

* An alpha backtest with `data_dir` raises `FreeAllowanceExhaustedError` and `HistoryWindowError` instead of skipping the market as a missing bar file (every earlier version since 1.6.0 dropped it silently).

## [1.8.5] 2026-09-26

* The free plan changed server side: 2M data rows once per account (it no longer resets daily) and the last 7 days of data. Two new errors, both raised by every SDK version and retried by none: `FREE_ALLOWANCE_EXHAUSTED` (402) raises `marketlens.FreeAllowanceExhaustedError` when the free allowance is used up, naming the rows the request needed; `HISTORY_WINDOW_EXCEEDED` (403) raises `marketlens.HistoryWindowError` (a `ForbiddenError`) when a request reaches before the last 7 days, naming the range the account can read. Older SDKs raise `APIError` and `ForbiddenError` with the same code and message. A free series export that does not fit now raises instead of returning a partial manifest; `dry_run` still quotes.
* `DailyBudgetExceededError` now only covers the legacy daily budget of grandfathered paid seats.
* MCP: the instructions say a free account reads the last 7 days on a one time allowance.

## [1.8.4] 2026-09-24

* `download_series` raises `IncompleteExportError` on a plain download too, not only inside a backtest, after the ready files are on disk. The server now states the wall once on the manifest (`wall`: reason, markets withheld, rows needed to finish, reset time, upgrade link); the exception carries those as `rows_needed`, `resets_at` and `upgrade_url`, plus the partial `result`. `dry_run` never raises and its result exposes `wall` as the quote.
* `SeriesDownloadResult.wall` (`SeriesWall`), `None` when nothing was withheld or against older servers.

## [1.8.3] 2026-09-12

* README and package summary open with what the package is for: Polymarket historical data and backtesting. No code changes.

## [1.8.2] 2026-09-09

* `StoreUnavailableError` (503 `STORE_UNAVAILABLE`, carries `retry_after`): the server's history file store did not answer in time. The transport retries it like any 5xx and now waits the server's `Retry-After` before every retry, not only on 429.
* A backtest that meets it on one market skips that market ("history store unavailable" under `result.skipped`) and carries on instead of aborting the run.

## [1.8.1] 2026-09-09

* Offline backtests (`data_dir=`) over a window with no market now report the series' data span (`result.coverage` entry and the "No markets for ..." line) when the directory already holds files from an earlier download, the same as a fresh directory and streaming mode. Before, the reused directory skipped the download that carried the span and the result said nothing.

## [1.8.0] 2026-09-04

* `Market` gains `data_start` and `data_end`, the span in which the market was live in our data: `data_start` is the first non-empty order book, never before `open_time` on a well formed life; `data_end` is the platform's resolution when known, else the last non-empty book, and `None` while the market is still open. `close_time` is never used, so rolling markets overlap by the minutes between close and resolution. Both are `None` against servers that predate them.
* `DataNotAvailableError` (a `NotFoundError` subclass) carries `requested_at`, `data_start`, `data_end` and `collection_tier`; the raw server fields stay on `.details`.
* `client.orderbook.get(market_id, at=...)` answers as of `at` clamped into the live span: the book at `data_start` with `book.nearest == "after"` for an earlier `at`, the book at `data_end` for a later one, the latest state at or before `at` inside (`nearest == "before"`). Pass `nearest="before"` to get `DataNotAvailableError` instead of a later book. A market that never had a live book raises it in both directions. `OrderBook` gains `requested_at` and `nearest`.
* `client.exports.download_series()` returns an empty `SeriesDownloadResult` for a window with no market in it. `SeriesDownloadResult.coverage` (`SeriesCoverage`) is the span of the markets in the manifest, or the series' own span when the window holds none, with `collection_tier` `"mixed"` when they differ.
* Backtests replay every market inside its life clamped to `data_end`, identically in streaming, offline and async mode; a collapsed life (`close_time` at or before `open_time`) falls back to the user window. Markets that contribute no events are listed on `result.skipped` (`SkippedMarket`: reason, life and span) and counted by `result.markets_skipped`; a pending export mid-series is a reported skip, not an abort. `result.coverage` holds one `{kind, data_start, data_end, collection_tier}` entry per target, the span of what a series replayed (its own span when the window was empty) and each directly targeted market's span. Status lines: one per series target with nothing in the window, one per series for markets skipped inside it, one per directly targeted market, never repeated across the strategies of a multi-strategy run.
* MCP: data tool errors include the coverage fields and a `hint`; `get_orderbook` output carries `requested_at`, `nearest` and a `note` for a book at `data_start`; market rows carry the span; `run_backtest` results include `markets_skipped`, `skipped` and `coverage`.

## [1.7.3] 2026-08-18

* Server-side, no SDK change needed: the tier allowances went up. Free is now 25M data rows per day (was 5M) at 600 requests/minute (was 180), Pro is 5B rows per calendar month (was 3B), and Scale is 50B (was 16B). Request unit budgets are unchanged. `DailyBudgetExceededError`, `RowLimitExceededError`, and `RateLimitError` are raised on the same conditions as before, just far later.
* Server-side, no SDK change needed: `GET /markets` now returns 500 rows per page by default (was 100) and accepts `limit` up to 2000 (was 500). Iterating `client.markets.list()` therefore makes about five times fewer round trips for the same result, with no code change. Pass a smaller `limit` if you only want a few rows and want the page to match, or a larger one to walk the catalog in fewer calls.
* The MCP list tools (`search_markets`, `search_events`, `search_series`, `get_signals`) now send an explicit page size to the server. They previously passed only `take`, a client-side total cap, so each search fetched one server page at whatever the endpoint's default was and discarded the remainder. Harmless while the markets default was 100, wasteful now that it is 500. Results are unchanged; the call just stops fetching rows it throws away.
* Error text no longer points at archive packs as a way to clear the monthly row wall. `RowLimitExceededError`, `IncompleteExportError`, and the `download_series` docstring now name the allowance reset and a plan upgrade instead, matching what the site offers.

## [1.7.2] 2026-08-16

* `Market` gains `collection_tier`: `"streamed"` markets carry the full snapshot and delta chain, `"polled"` markets carry periodic order book snapshots without deltas (the new low-frequency collection tier for long-dated markets), and `None` means the market predates tiers and was collected streamed.
* `Market` gains five structural fields promoted from the platform payload: `game_start_time` (when the predicted real-world event happens, ms epoch; sports and esports), `sports_market_type` (platform bet-type slug like `"moneyline"`, `"spreads"`, `"totals"`, `"tennis_match_totals"`, 70+ values), `line` (the spread or total line, e.g. `-6.5`), `neg_risk` (part of a negative-risk group of mutually exclusive outcomes), and `group_item_title` (the market's short label within its event, e.g. the candidate name).
* `Event` gains `tags`: the platform tag objects (id, label, slug) as last seen on the platform.

## [1.7.1] 2026-08-12

* Streaming downloads no longer sleep on non-retryable 429s. The progress-reporting download path checked retryability before reading the streamed error body, so the budget-wall codes were invisible and every 429 was retried, honoring `Retry-After` with a blocking sleep. A budget wall hit mid `download_series` now raises its typed exception immediately, like every other request path.
* Backtests no longer run silently on a partial market set. When a series download cannot deliver every market in the window because the remaining data-row allowance does not cover the missing files, the backtest autodownload now raises `marketlens.IncompleteExportError` (naming the missing markets and the rows needed) instead of backtesting whatever arrived and reporting plausible but wrong results. The `data_dir` is marked `.incomplete`, so rerunning after a top-up or reset retries the download; already-fetched markets are unlocked and re-download free. Directories left partial by 1.7.0 predate the marker: delete them or rerun the download once.

## [1.7.0] 2026-08-12

* Support for the new two-meter pricing model. The API now bills data rows (deduplicated for exports: a file you already unlocked charges zero rows on every later download) and request units (cost-weighted requests per day), and the SDK maps the two new 429 codes to typed exceptions: `ROW_LIMIT_EXCEEDED` raises `marketlens.RowLimitExceededError` (paid monthly row allowance, resets on the first of the month UTC, archive packs top it up immediately) and `UNIT_LIMIT_EXCEEDED` raises `marketlens.RequestUnitsExceededError` (daily unit budget, resets at midnight UTC). Neither is auto-retried, matching the existing `DailyBudgetExceededError` behavior, since these budgets reset at wall-clock boundaries. Rate-limit responses carry `X-Rows-*` and `X-Units-*` headers; the `X-EventBudget-*` trio remains as an alias for this minor version.
* `SeriesDownloadResult` gains `rows_charged`, the amount the row meter actually charged (first-time unlocks only), and each `rate_limited` entry gains `rows`, the unlock cost of that market. `events_charged` and `rate_limited[].events` keep the legacy full-file semantics for this minor version. Against older servers `rows_charged` falls back to `events_charged`.
* See what a bulk download will cost before spending rows on it: `client.exports.download_series(..., dry_run=True)` returns the usual `SeriesDownloadResult` with `rows_charged` as an exact quote (files you already unlocked count as zero) and `ready` naming the markets a real call would fetch, but downloads nothing, bills nothing, and unlocks nothing. The quote partitions against your remaining row balance exactly like the real call, so a window that is too big shows up as `rate_limited` before you commit. Works on both clients.
* Requests that hit the read timeout now fail immediately with `marketlens.TimeoutError` instead of retrying. The server keeps running such a query after the client gives up, so retrying with the same deadline could never succeed and only tripled the load behind the slowdown. Connect timeouts (the request never reached the server) still retry with backoff, as do 429 and 5xx responses.

## [1.6.2] 2026-07-23

* Packaging only, no code changes. The README now carries the MCP Registry ownership marker (`mcp-name`), and the repo gains a `server.json`, so the MCP server can be published to the official MCP Registry. The registry verifies the marker against the package description on PyPI, which is why this needs a release.

## [1.6.1] 2026-07-22

* Packaging only, no code changes. The package metadata now carries `[project.urls]` (Homepage, Repository, Changelog), so PyPI links to marketlens.trade and the GitHub repo from the project sidebar. The 1.6.0 wheel was built before those URLs were added and shipped without them.

## [1.6.0] 2026-06-29

* New signal-level backtest for long-window, low-to-mid-frequency alphas. Subclass `AlphaStrategy` instead of `Strategy` and pass it to the same `client.backtest(...)`: the engine reads one bar per market per `resolution` from order-book metrics (or trade candles) rather than replaying every L2 update, so a multi-week or multi-month window stays tractable where the tick model would download and process far too much data. You set a per-market target in `on_bar` and the engine trades the delta to it; there is no order, queue, or latency to model.
* Set targets with `ctx.target_weight(w)` (signed fraction of equity, the `order_target_percent` convention: `+0.1` is long YES worth 10% of equity, `-0.1` is the NO side, `0` is flat) or `ctx.target_position(shares)` (signed share count). Targets persist until you change them, so re-asserting the same target each bar trades nothing. `ctx` also exposes `bar` (mid, spread, depth, plus OHLCV when `price="close"`) and `bars` (every market live at the current bar), alongside the same `position()`, `equity`, and `reference_price()` as the tick model.
* New `client.backtest(...)` options that apply only to an `AlphaStrategy`: `resolution` (bar cadence, `1m` to `1d` for `price="mid"`, `1s` to `1d` for `price="close"`), `price` (`"mid"` from order-book metrics, the default, or `"close"` from trade candles), and `fill` (`"next"` to fill at the next bar's mid with no look-ahead, the default, or `"close"` for the same bar). Fills take `slippage_bps` and the existing fee model. The tick-only knobs (`latency_ms`, `queue_position`, `limit_fill_rate`, `settlement_delay_ms`, `include_trades`, `coalesce`) have no meaning at bar cadence and are ignored.
* Both the streaming and the `data_dir` (offline) modes work for the signal model, and it covers every market type the tick model does (rolling, structured, and sports subtypes). Streaming chunks long windows automatically under the metrics endpoint's per-resolution span limit. Offline runs download server-built bar parquet through `client.exports.download_market_bars`, backed by two new export endpoints (`/markets/{id}/orderbook/metrics/export` and `/markets/{id}/candles/export`) that work like the history export: the static-exporter pre-builds one parquet per market and resolution (keyed by market and resolution, the whole market, no time window), and the endpoint 302-redirects to a presigned object-store URL. The first request for a variant marks it for export and may report not-ready until the worker builds it, the same progressive-readiness contract as history; the backtest skips a not-ready market and the window is applied at replay. Offline runs also fetch the reference (Binance spot) files so `ctx.reference_price()` resolves fully offline. Multi-strategy runs (a list of `AlphaStrategy`) work as before.
* `BacktestResult` keeps the same shape and now reports `turnover` (traded notional over average equity) for every backtest. A signal run additionally annualizes `sharpe_ratio` and `sortino_ratio` as time-series ratios from the dense per-bar equity curve (the standard definition, rather than the per-settlement figures the tick model reports) and adds annualized `volatility`. The signal model drops the microstructure the tick model simulates (queue position, partial fills, latency, price impact, maker/taker, spread, and intrabar path); it measures signal quality net of a stylized cost, so confirm anything whose edge lives in the microstructure on the tick engine. The async client does not yet run `AlphaStrategy`; use the synchronous `MarketLens` for now.
* The signal model now fetches and downloads markets concurrently (via `download_concurrency`, default 8): streaming overlaps the per-market metrics/candles requests, and offline runs pre-download every market's bar parquet in parallel with a progress bar, then replay purely from the local cache, so a long window is several times faster and cached re-runs faster still. New `client.exports.download_market_bars_batch(market_ids, resolution=..., price=..., data_dir=...)` does the offline pre-download in one concurrent pass (the bar parallel to `download_series`), returning which markets were `ready`, still `pending`, or `not_found`; it is PathLike, so the result drops straight into `client.backtest(..., data_dir=result)`.

## [1.5.1] 2026-06-25

* New `auto_merge` option on `client.backtest(...)` (and `AsyncMarketLens.backtest`), default `True`. With it on, a fill that leaves you holding both YES and NO on the same market nets the matched pairs back to cash at $1 per pair (a CTF merge). That is the existing behavior, so current backtests are unchanged. Set `auto_merge=False` to hold the YES and NO legs independently instead, for strategies that quote or hedge both sides and want each leg tracked, marked, and settled on its own. The MCP `run_backtest` tool takes the same flag.
* New `ctx.split(size, market_id=...)` and `ctx.merge(size, market_id=...)` methods on `StrategyContext`. `split` mints `size` YES plus `size` NO shares for `size` cash, and `merge` redeems a matched `size` of YES and NO back to `size` cash, mirroring the on-chain CTF split and merge. A split is held as two legs even when `auto_merge` is on (it is an explicit position, not an order fill), so use it when you want both sides on the book at once.
* `StrategyContext` gains `ctx.yes_position(market_id=...)` and `ctx.no_position(market_id=...)` to read each leg on its own. `ctx.position(...)` still returns the net of the two, so existing reads are unchanged; the per-leg views are most useful with `auto_merge=False`.

## [1.5.0] 2026-06-22

* Backtest a single bet type within a series using the new `subtype=` argument, e.g. `client.backtest(strategy, "mlb", subtype="moneyline", after=..., before=...)`. Rolling series (the "up or down" chains) and structured strike markets each hold one kind of bet, so they still run whole with no `subtype` needed. A sports league bundles several kinds of bets under one ticker (moneyline, spread, totals, player props); `subtype` picks one and backtests those markets together across the day's games under a shared portfolio. Leave `subtype` off for such a series and the run stops and lists the available bet types, so different kinds of bets never land in the same backtest by accident.
* The `Market` type gains a `subtype` field naming the bet type (`up_or_down`, `survival`, `density`, `barrier`, `beat_estimate`, `moneyline`, `spread`, `total`, `segment_winner`, and similar), or `rest` when it could not be classified.

## [1.4.1] 2026-06-14

* Clear error when no API key is configured. Constructing `MarketLens()` or `AsyncMarketLens()` without an `api_key` argument and without the `MARKETLENS_API_KEY` environment variable now raises `AuthenticationError` immediately with a message pointing to the sign-in page, instead of failing later on the first request with an opaque httpx `LocalProtocolError: Illegal header value b'Bearer '`.

## [1.4.0] 2026-06-14

* New MCP server for agentic access. Install with `pip install 'marketlens[mcp]'` and run the `marketlens-mcp` console script (or `python -m marketlens.mcp`); it serves over stdio and authenticates with `MARKETLENS_API_KEY`. Point any MCP client (Claude Code, Claude Desktop, Cursor) at it to research markets, pull order book data and implied-probability surfaces, and author and run backtests in natural language.
* Data tools wrap the existing typed resources: `search_markets`, `get_market`, `search_events`, `search_series`, `get_orderbook`, `get_orderbook_metrics`, `get_trades`, `get_candles`, `get_reference_candles`, `get_signals`, `get_surface`. List tools return compact rows and cap results at 200 per call; the billed endpoints (`get_trades`, `get_candles`, `get_orderbook_metrics`, `get_reference_candles`) require both `after` and `before`. Known SDK errors (budget exhausted, rate limited, not found) come back as a structured `error` dict the agent can act on instead of a raised exception.
* Strategy authoring tools: `strategy_reference` returns the `Strategy` / `StrategyContext` API so an agent writes correct code, and `run_backtest` executes that code through the backtest engine in a subprocess (hard timeout, progress suppressed) and returns headline metrics plus a saved result path openable later with `.show()`. Code runs locally on the caller's machine; set `MARKETLENS_MCP_DISABLE_BACKTEST=1` to disable it. A failed run returns a structured error; when an export in the window is still building, it includes a `hint` explaining that readiness is progressive and non-contiguous (narrow to a settled window or retry), and the noisy SDK-internal traceback is dropped for expected conditions (kept for genuine strategy-code bugs). Because a backtest downloads and replays data and can take minutes for wide windows, the result now reports `elapsed_s`, `run_backtest` accepts a `data_dir` to cache a window for much faster re-runs, and the tool/instructions recommend validating on a short window first; the timeout message points at the same levers.
* Backtest tooling for portfolios, comparison, and inspection. `run_backtest` now accepts a LIST of targets for a shared-capital multi-asset portfolio (and returns a `by_series` PnL breakdown), and rejects a delimited string with a hint to pass a list. New `compare_backtests` runs several strategies over the same target/window/config and returns their metrics side by side (data downloaded once, so it is cheaper and fair by construction). New `open_backtest` loads a saved result and returns its metrics, per-series PnL, and a per-market settlement ledger, so a run can be inspected without re-running. `strategy_reference` now documents the `Position` schema (`.shares`, not `.size`), the no-shorting / CTF two-sided-quote idiom (`buy_no` at `1 - price`), and asynchronous fills; the `run_backtest` docstring notes that `limit_fill_rate` is ignored when `queue_position=True`.
* Model ergonomics for zero-context use: the server ships `instructions` (id conventions, timestamp formats, the per-row billing rule, and the search/inspect/backtest flow) surfaced at initialize, and enum-valued params (`status`, `order`, `side`, `surface_type`, `resolution`) are declared as JSON-schema enums so valid values are visible up front rather than learned from a rejected call. Caught SDK errors are logged to stderr for the operator while the model still receives the clean error dict. `get_orderbook` reports `two_sided` and returns `null` (not a neutral placeholder) for a side with no resting orders, so a one-sided book never reads as a crossed quote; `get_orderbook` and `get_surface` docstrings spell out the imbalance sign and the implied-stat units.
* The MCP server is an optional extra with no effect on the base install; the `mcp` dependency is only imported when the server runs.

## [1.3.3] 2026-06-11

* `client.backtest(...)` accepts an optional `labels=[...]` (one name per strategy) for multi-strategy runs. The labels name each strategy's `Backtesting` progress bar and become the `MultiBacktestResult` labels; they default to `strategy 1`, `strategy 2`, ….
* Multi-strategy backtests log the resolution-phase status lines (`Resolving N target(s)…`, file-skip notes) once instead of repeating them once per strategy.
* The auto-download progress bar names the series/market being fetched (`Downloading <series>`) instead of a bare `Downloading`.
* Notebook progress bars no longer ghost a new line per tick when a labelled (or otherwise full-width) bar reaches the cell edge: the bar is held one column under the width and its columns crop/ellipsize instead of wrapping onto a second row.

## [1.3.2] 2026-06-07

* Multi-strategy backtests. Pass a list of strategies as the first argument to `client.backtest([s1, s2], ...)` to run each over the same window and get back a `MultiBacktestResult`. Each strategy runs in its own engine (independent portfolio, orders, settlements) so the results are directly comparable.
* `MultiBacktestResult` behaves like a sequence of `BacktestResult` (index by position or label, iterate, `len`), exposes `summary()` and `save(dir)`, and overlays every run in one dashboard via `result.show("name a", "name b", ...)` — names default to the run labels. Reopen saved runs with `MultiBacktestResult.load(dir)` or jump straight to the comparison dashboard with `MultiBacktestResult.dashboard(dir)` (mirrors `BacktestResult.dashboard`).
* New `marketlens.backtest.run_strategies(client, strategies, config, id, ...)` helper backing the list form, exported alongside `MultiBacktestResult`.
* Reference (underlying spot) exports now fetch a 60s lookback before the first market open. A market opening exactly on the window boundary (e.g. midnight) previously had no prior tick — the underlying's first trade lands a few hundred ms later — so `ctx.reference_price()` returned `None` for its opening events. Delete and re-download existing `reference-*.parquet` files to pick up the wider window. The price lookup is unchanged (still the closest tick at/before the query time).
* New `concurrency` parameter on `client.backtest(...)` (default 8, capped to the CPU count) controlling parallel per-market downloads on the auto-download path (`data_dir` set but empty). No effect once the files are already on disk.
* Faster full-firehose replay. Trade-only strategies now reconstruct the order book lazily from deltas, cutting replay time roughly 3x with byte-identical results across single, rolling, multi, and structured backtests.
* Progress bar fixes. Thread-safe bar creation avoids duplicate bars under concurrent prewarm, notebooks render a single clean bar with live PnL/return/win, and skip notes are logged once with correct post-skip totals. Dashboard trade/order timeline markers are now capped so large runs don't crash the browser.

## [1.3.1] 2026-05-27

* **Breaking:** numerical fields (prices, sizes, volumes, fees, OHLCV, strikes, depth) are now `float` instead of decimal strings. `book.best_bid * 0.99` works directly, no `Decimal(...)` wrap. The DB still stores at 4 d.p. precision so float round-trip is lossless within that tick. Callers that compared with `== "0.6500"` need to switch to numeric comparison (`pytest.approx(0.65)` or `abs(x - 0.65) < 1e-4`).
* **Breaking:** fields that the DB guarantees populated are no longer `Optional`. `Market.tick_size`, `Market.created_at`/`updated_at`, `Event.created_at`/`updated_at`, `Trade.price`/`size`/`platform_timestamp`/`collected_at`, `Candle.open`/`high`/`low`/`close`/`volume`/`open_time`/`close_time` drop their `None` branch.
* Fields that are legitimately sometimes-missing fall back to sensible defaults so callers don't need `is None` guards. Polymarket prices (`OrderBook.best_bid`/`best_ask`/`midpoint`, `BookMetrics.best_bid`/`best_ask`/`midpoint`, `Outcome.last_price`) default to `0.5` (the neutral [0, 1] prior). Sizes (`spread`, `bid_depth`/`ask_depth`, `Candle.vwap`, `Trade.fee_rate_bps`, `Market.volume`/`liquidity`) default to `0.0`. Detect a truly empty book with `book.bid_levels` / `book.ask_levels`. Genuinely optional fields with semantic `None` (unresolved markets' `winning_outcome`, structured-only `strike`) stay `Optional`.
* `BacktestResult` saved files now use `format_version=2` (float-typed parquet + JSON). Older `format_version=1` saves cannot be loaded; rerun the backtest to regenerate.
* Backtest engine internals (`Portfolio`, `FillSimulator`, `_results.BacktestResult`) operate on `float` throughout. `Fill`/`Order`/`Position`/`SettlementRecord` expose numeric fields as `float`. `initial_cash` still accepts `float | int | str` for backwards compatibility.
* Interactive backtest dashboard. Call `result.show()` to open a local browser dashboard with equity curve, drawdown, PnL by market, PnL distribution, trade timeline, order analysis, and a sortable settlements table. Zero new dependencies — uses plotly.js via CDN and Python's stdlib HTTP server.
* Multi-run comparison. Pass additional results to `result.show(other)` or load from disk with `BacktestResult.dashboard("path1", "path2")`. Charts overlay runs, metrics highlight the best value per row, and toggle checkboxes control visibility.
* Market names stored in backtest results. The engine now persists `Market.question` text alongside market IDs so the dashboard, charts, and tables display human-readable names instead of UUIDs. Backward compatible — older saved results fall back to truncated IDs.
* Offline backtests on structured series (multi-strike products, e.g. `btc-multi-strikes-weekly`) over a window narrower than the market lifetime now skip pre-window parquet rows instead of replaying the whole file. A 1h backtest against weekly markets runs roughly 14x faster end-to-end on a cached `data_dir`.
* Streaming backtests on structured series fan out per-lane prefetchers concurrently. Time-to-first-event drops from N round-trips to a small parallel batch for products with many overlapping markets. Rolling series and single-market backtests are unaffected (they run on a single lane).
* Streaming path no longer surfaces the API's anchor snapshot (delivered at `t <= after` to seed the order book) to the strategy. Matches the offline path's `[after, before)` half-open contract exactly.

## [1.3.0] 2026-05-26

* New `DailyBudgetExceededError` exception for 429 responses with error code `DAILY_BUDGET_EXCEEDED`. Raised when the caller's daily event budget is exhausted (resets at midnight UTC). Unlike `RateLimitError`, this is NOT auto-retried by the SDK since the budget won't reset for hours.
* RPM-based `RateLimitError` (429, code `RATE_LIMITED`) continues to be auto-retried with exponential backoff as before.
* Rate limit and budget exhaustion error messages now include upgrade information for free-tier users.
* New `on_reject(ctx, market, order)` strategy hook fires when the engine rejects an order (empty book, insufficient cash at activation, duplicate sell from latency). Distinct from user initiated cancellations so strategies can react to adverse fills.
* Orders now fill against the live book at activation time, not the book at submission. An order in flight during the latency window sees price drift and depth changes, modeling real world adverse selection.

## [1.2.2] 2026-05-18

* Series export responses now include a `rate_limited` list of markets skipped because including them would exceed the caller's daily event budget. A new `SeriesRateLimited` dataclass carries the market id and event count; retry after budget reset or with a narrower `after`/`before` window.

## [1.2.1] 2026-05-17

* Backtests fetch missing market data automatically: if `data_dir` is empty or absent, required exports download on first run with no explicit `client.exports.download()` call needed.
* More accurate progress bar updates during concurrent downloads.
* Tighter price time priority handling in limit order fill simulation.

## [1.2.0] 2026-05-15

* Pre built market exports with explicit status. `download_series()` now returns a `SeriesDownloadResult` listing `ready` markets, `pending` exports with their build status, and `failed` markets. Presigned download URLs allow parallel fetching through a thread pool.
* New `ExportNotReadyError` exception for markets whose pre built export is not yet available.
* Unified API across single market and series exports, with transparent handling of bulk computed and streaming sources.

## [1.1.2] 2026-05-10

* Consistent timestamp parsing across `events`, `signals`, `markets`, `series`, and `orderbook.history`: every endpoint accepts both epoch milliseconds and `datetime` objects.
* Streaming and bulk export paths now read identical per market event windows, clamped to `[open_time, close_time)` intersected with the user supplied range.
* Clearer error messages when event timestamps fail to parse.

## [1.1.1] 2026-05-06

* Streaming bulk downloads for series exports. Large series archives stream straight to disk instead of buffering the full response in memory, dropping peak memory use on big backtests.
* New `stream_bytes()` HTTP client method, integrating retry and progress reporting with streaming parsers.

## [1.1.0] 2026-05-04

* Automatic compact data path. The engine introspects the strategy's `on_book` hook to decide whether trades alone are sufficient, then downloads the space efficient compact parquet variant (trade snapshots only) instead of the full firehose.
* New `coalesce` parameter (None for auto, True to force compact, False to force full) for explicit control of the data path.
* Per market variant selection: the engine picks the available file that matches the strategy's needs, with a clear stderr note when it falls back.

## [1.0.10] 2026-05-03

* Persistent backtest results. `BacktestResult.save()` writes trades, orders, settlements, and the equity curve as parquet files plus a JSON manifest; `BacktestResult.load()` reconstructs the full result with metrics and dataframes intact.
* New `take` parameter on order submission to cap position growth (relative or absolute).
* Iterator based pagination on the markets endpoint.

## [1.0.9] 2026-05-03

* ISO 8601 string parsing on every timestamp field across `events`, `signals`, and market data, alongside the existing epoch milliseconds.
* Corrected candle timestamp handling in backtests so reference price lookups are no longer off by one second.

## [1.0.8] 2026-05-02

* Rich based progress reporter for backtests and downloads. Reports current status, per byte progress, and a gzip aware total size estimate.
* Lower latency backtest event stream with prefetching and lane packed structured events.
* Cross market lookahead detection and lazy reference price loading for multi market backtests.
* Native parquet reader path for faster sequential reads than PyArrow.

## [1.0.7] 2026-04-14

* Unified download API. `client.exports.download()` and `download_series()` now share a single result type carrying `ready`, `pending`, `failed`, and `events_charged`.
* Better error reporting for incomplete exports.

## [1.0.6] 2026-04-13

* CTF token pair netting at settlement. Buying the opposite side (e.g. NO while holding YES) now automatically nets matched YES plus NO pairs and credits `matched * $1` back to cash, mirroring complementary token fusion on the exchange.
* Crossing limit orders fill correctly. A limit at a price across the spread takes resting liquidity up to the limit price, then rests any remainder as a maker order.
* Crossed books (bid greater than or equal to ask) accepted under mid market conditions.
* Subsecond granularity on reference price trades for crypto underlyings.

## [1.0.5] 2026-03-24

* Warning surfaced when a backtest has no market data, preventing silent empty results.

## [1.0.4] 2026-03-24

* Lookahead bias removed from reference prices. Backtests now use the previous second's candle close instead of the current second, so prices reflect only information a live system would have at that moment.

## [1.0.3] 2026-03-23

* New `settlement_delay_ms` parameter (default 5000) controls when matched positions become available for offsetting sells, modeling on chain confirmation latency.
* Requires PyArrow at install time for parquet handling.

## [1.0.2] 2026-03-18

* Optional `data_dir` parameter on backtests reads pre downloaded market history from local parquet files instead of hitting the API, making iterative backtesting fast.
* Cleaner exports orchestration with parallel file handling.

## [1.0.1] 2026-03-17

* Fixes around missing reference prices and market ids in the strategy context.
* General robustness improvements in the backtest engine.

## [1.0.0] 2026-03-09

* First stable release. Backtest engine, exports, and public API surface stabilized.

## [0.5.0] 2026-03-09

* Bulk exports SDK. New `client.exports` resource downloads market history and reference trades as parquet files for offline analysis and backtesting.
* PnL over time tracking on backtest results.
* Engine performance improvements throughout.
* Internal refactor adding signals support.
* Barrier payouts and implied probability surfaces for exotic derivatives.

## [0.4.0] 2026-03-07

* Backtest engine. Tick by tick replay of real order book history with configurable latency, slippage, fees (Polymarket, flat, or zero), and queue position estimation.
* Strategy framework with `on_book()` and related hooks for event driven logic.
* `BacktestConfig` for fine grained simulation parameters.
* New `signals` resource for market derived indicators.

## [0.3.0] 2026-03-05

* `OrderBookWalk` refactored to iterate `(Market, OrderBook)` tuples across a series or single market, with optional `after`/`before` filtering and `to_dataframe()` support.
* Removed `MarketSlot` and `AsyncMarketSlot` in favor of the simpler walk API.
* Series resolution accepts both API ids and platform slugs.

## [0.2.0] 2026-03-05

* Renamed `MarketSlot` and `AsyncMarketSlot` to `OrderBookWalk` and `AsyncOrderBookWalk` for clarity.
* Orderbook first API redesign. `Orderbook.walk()` becomes the primary interface for cross market analysis.
* New orderbook metrics: `microprice()` (size weighted midpoint) and `spread_bps()` (spread in basis points).
* `imbalance()` accepts a configurable level depth for top of book analysis.
* Helpers refactored to share book metrics and dataframe conversion logic.
* Examples updated to the new API.

## [0.1.0] 2026-03-02

* Initial SDK release. Sync and async `MarketLens` client.
* Markets, series, and events list endpoints with automatic pagination.
* Order book snapshots and history replay via `OrderBookReplay` and `AsyncOrderBookReplay`.
* Walk interface for iterating markets in a series with lazy data loaders for candles, trades, and order books.
* Helpers for data format conversion and book reconstruction from deltas.
* Test suite and examples covering backtesting, microstructure analysis, and series replay.
