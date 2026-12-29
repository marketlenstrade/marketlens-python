from __future__ import annotations

from typing import Any


class MarketLensError(Exception):
    """Base exception for all SDK errors."""


class APIError(MarketLensError):
    """API returned an error response."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        # A subclass name already says what the code does; ``.code`` keeps it.
        super().__init__(f"{code}: {message}" if type(self) is APIError else message)


class AuthenticationError(APIError):
    """401 Unauthorized."""


class ForbiddenError(APIError):
    """403 Forbidden."""


class HistoryWindowError(ForbiddenError):
    """403 HISTORY_WINDOW_EXCEEDED: the market's data ended before the
    plan's history window (Free reads markets open in the last 7 days). The
    message names the window and the upgrade link; ``window_start`` is its
    start (epoch ms). Never retried.
    """

    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(status_code, code, message)
        self.details: dict = dict(details or {})
        self.window_start: int | None = self.details.get("window_start")


class NotFoundError(APIError):
    """404 Not Found."""


class DataNotAvailableError(NotFoundError):
    """404 DATA_NOT_AVAILABLE: the market holds no order book at all, or
    ``orderbook.get(nearest="before")`` found nothing at or before ``at``.

    Carries what IS available so the caller never has to parse the message:
    ``data_start`` / ``data_end`` bound the span in which the market was
    live in our data (``data_start`` is where a book becomes available;
    ``data_end`` is None while the market is still open on the platform) and
    ``collection_tier`` is "streamed" or "polled". ``details`` keeps the raw
    fields the server sent.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        super().__init__(status_code, code, message)
        self.details: dict = dict(details or {})
        coverage = self.details.get("coverage") or {}
        self.requested_at: int | None = self.details.get("requested_at")
        self.data_start: int | None = coverage.get("data_start")
        self.data_end: int | None = coverage.get("data_end")
        self.collection_tier: str | None = coverage.get("collection_tier")


class InvalidParameterError(APIError):
    """400 Invalid Parameter."""


class RateLimitError(APIError):
    """429 Rate Limit Exceeded."""

    def __init__(self, status_code: int, code: str, message: str, retry_after: int | None = None) -> None:
        super().__init__(status_code, code, message)
        self.retry_after = retry_after


class DailyBudgetExceededError(APIError):
    """429 Legacy daily event budget exhausted (grandfathered seats only).
    Resets at midnight UTC.

    Not auto-retried by the SDK (unlike :class:`RateLimitError`).
    """

    def __init__(self, status_code: int, code: str, message: str, retry_after: int | None = None) -> None:
        super().__init__(status_code, code, message)
        self.retry_after = retry_after


class FreeAllowanceExhaustedError(APIError):
    """402 FREE_ALLOWANCE_EXHAUSTED: the free plan's one time data row
    allowance is used up. It does not reset; the message carries the rows
    needed and the upgrade link. Never retried.
    """


class RowLimitExceededError(APIError):
    """429 Data row allowance exhausted (paid accounts).

    Monthly rows reset on the first of the month (UTC); Archive rows do not
    reset, and the message carries the link to add more. Not auto-retried by
    the SDK.
    """

    def __init__(self, status_code: int, code: str, message: str, retry_after: int | None = None) -> None:
        super().__init__(status_code, code, message)
        self.retry_after = retry_after


class RequestUnitsExceededError(APIError):
    """429 Daily request unit budget exhausted. Resets at midnight UTC.

    Not auto-retried by the SDK.
    """

    def __init__(self, status_code: int, code: str, message: str, retry_after: int | None = None) -> None:
        super().__init__(status_code, code, message)
        self.retry_after = retry_after


class ExportNotReadyError(APIError):
    """409 EXPORT_NOT_READY — pre-built parquet is not on the bucket yet."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        export_status: str | None = None,
        last_error: str | None = None,
    ) -> None:
        super().__init__(status_code, code, message)
        self.export_status = export_status
        self.last_error = last_error


class StoreUnavailableError(APIError):
    """503 STORE_UNAVAILABLE — the history file store did not answer in time.

    Transient: the transport already retried, honoring ``Retry-After``.
    Backtests skip the market and list it under ``result.skipped``.
    """

    def __init__(self, status_code: int, code: str, message: str, retry_after: int | None = None) -> None:
        super().__init__(status_code, code, message)
        self.retry_after = retry_after


class IncompleteExportError(MarketLensError):
    """A series export could not deliver every market in the window because
    the remaining data-row balance did not cover the missing files.

    Raised by ``download_series`` after the ready files were downloaded, on a
    plain download and inside a backtest alike, instead of silently running
    on a partial market set (which would produce plausible but wrong
    results). ``missing`` lists the market ids the server withheld;
    ``rows_needed`` is the unlock cost of those files; ``upgrade_url`` and
    ``resets_at`` (epoch ms, None when the rows do not reset) come from the
    server's ``wall`` block;
    ``result`` is the ``SeriesDownloadResult`` for what was delivered.
    Narrow the window, wait for the reset if there is one, or get more rows, then rerun
    with the same ``data_dir``: markets already downloaded are unlocked and
    free. On Free the message is the server's ``FreeAllowanceExhaustedError`` text.
    """

    def __init__(
        self, message: str, missing: list[str], rows_needed: int, *,
        upgrade_url: str | None = None, resets_at: int | None = None, result: Any = None,
    ) -> None:
        self.missing = missing
        self.rows_needed = rows_needed
        self.upgrade_url = upgrade_url
        self.resets_at = resets_at
        self.result = result
        super().__init__(message)


class ConnectionError(MarketLensError):
    """Network connection failure."""


class TimeoutError(MarketLensError):
    """Request timed out."""


_STATUS_TO_EXCEPTION: dict[int, type[APIError]] = {
    401: AuthenticationError,
    403: ForbiddenError,
    404: NotFoundError,
    429: RateLimitError,
}

_CODE_TO_EXCEPTION: dict[str, type[APIError]] = {
    "UNAUTHORIZED": AuthenticationError,
    "FORBIDDEN": ForbiddenError,
    "TIER_LIMIT_REACHED": ForbiddenError,
    "MARKET_NOT_FOUND": NotFoundError,
    "EVENT_NOT_FOUND": NotFoundError,
    "SERIES_NOT_FOUND": NotFoundError,
    "DATA_NOT_AVAILABLE": DataNotAvailableError,
    "KEY_NOT_FOUND": NotFoundError,
    "INVALID_PARAMETER": InvalidParameterError,
    "RANGE_TOO_LARGE": InvalidParameterError,
    "CURSOR_EXPIRED": InvalidParameterError,
    "RATE_LIMITED": RateLimitError,
    "DAILY_BUDGET_EXCEEDED": DailyBudgetExceededError,
    "FREE_ALLOWANCE_EXHAUSTED": FreeAllowanceExhaustedError,
    "HISTORY_WINDOW_EXCEEDED": HistoryWindowError,
    "ROW_LIMIT_EXCEEDED": RowLimitExceededError,
    "STORE_UNAVAILABLE": StoreUnavailableError,
    "UNIT_LIMIT_EXCEEDED": RequestUnitsExceededError,
    "EXPORT_NOT_READY": ExportNotReadyError,
}

# 429 codes the retry loop must never retry: these budgets reset at a fixed
# wall-clock boundary (midnight UTC or the first of the month), so retrying
# in-process only burns attempts.
NON_RETRYABLE_429_CODES = frozenset({
    "DAILY_BUDGET_EXCEEDED",
    "ROW_LIMIT_EXCEEDED",
    "UNIT_LIMIT_EXCEEDED",
})
