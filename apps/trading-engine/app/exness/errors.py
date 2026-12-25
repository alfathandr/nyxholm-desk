"""Official Exness Trading API error taxonomy and client exceptions."""

from __future__ import annotations

RETRYABLE_ERROR_CODES = frozenset(
    {
        2,  # SYSTEM_TEMPORARY_UNAVAILABLE
        3,  # SYSTEM_INTERNAL_ERROR
        4004,  # MARKET_NO_QUOTES
    }
)

RATE_LIMIT_ERROR_CODES = frozenset(
    {
        1,  # SYSTEM_RATE_LIMIT
        1003,  # AUTH_RATE_LIMIT
        3015,  # REQUEST_RATE_LIMIT (non-retryable automatically per Exness docs)
    }
)

AUTH_ERROR_CODES = frozenset(
    {
        1000,  # AUTH_INVALID_API_KEY
        1001,  # AUTH_INVALID_SIGNATURE
        1002,  # AUTH_PERMISSION_DENIED
    }
)


class ExnessError(RuntimeError):
    """Base exception for Exness Trading API failures."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        code: int | None = None,
        error_message: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.error_message = error_message
        self.retry_after = retry_after

    @property
    def is_retryable(self) -> bool:
        if self.code in RATE_LIMIT_ERROR_CODES or self.code in AUTH_ERROR_CODES:
            return False
        if self.code in RETRYABLE_ERROR_CODES:
            return True
        return self.http_status in {500, 502, 503, 504}


class ExnessAuthError(ExnessError):
    """Raised on 401/403 authentication or permission failures (1000-1002)."""


class ExnessRateLimitError(ExnessError):
    """Raised on local quota exhaustion or HTTP 429 (1, 1003, 3015)."""


class ExnessTradingRuleError(ExnessError):
    """Raised on HTTP 422/409 trading rule or execution rejections (4000-6001)."""
