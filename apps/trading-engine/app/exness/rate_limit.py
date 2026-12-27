"""Dynamic local rate-limit tracker fed by GET /v1/configuration/accounts/{id}/limits."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from app.exness.errors import ExnessRateLimitError


@dataclass(slots=True)
class RateRule:
    limit: int
    window_seconds: float
    extra_limits: dict[str, Any] = field(default_factory=dict)


class ExnessRateLimiter:
    """Tracks local sliding-window request counts per Exness api_operation_id and global window."""

    def __init__(self, clock: Any = None) -> None:
        self._clock = clock or time.monotonic
        self._global_rule: RateRule | None = None
        self._method_rules: dict[str, RateRule] = {}
        self._global_hits: deque[float] = deque()
        self._method_hits: dict[str, deque[float]] = {}
        self._raw_limits: dict[str, Any] = {}
        self._async_lock = asyncio.Lock()

    @property
    def loaded(self) -> bool:
        return bool(self._raw_limits)

    def configure_from_response(self, payload: dict[str, Any]) -> None:
        """Ingest response JSON from GET /v1/configuration/accounts/{account_id}/limits."""
        self._raw_limits = payload
        limits = payload.get("limits", payload)
        rest = limits.get("rest", {})

        global_rate = rest.get("global_account_rate")
        if isinstance(global_rate, dict) and "limit" in global_rate:
            self._global_rule = RateRule(
                limit=int(global_rate["limit"]),
                window_seconds=float(global_rate.get("window_seconds", 60)),
            )

        methods = rest.get("methods", [])
        if isinstance(methods, list):
            for item in methods:
                if not isinstance(item, dict):
                    continue
                op_id = item.get("api_operation_id")
                rl = item.get("rate_limit")
                if not op_id or not isinstance(rl, dict) or "limit" not in rl:
                    continue
                self._method_rules[str(op_id)] = RateRule(
                    limit=int(rl["limit"]),
                    window_seconds=float(rl.get("window_seconds", 60)),
                    extra_limits=dict(item.get("limits") or {}),
                )

    def get_operation_constant(self, api_operation_id: str, key: str) -> Any:
        """Read request-shape constant (e.g. max_candles_per_request, history_range_days)."""
        rule = self._method_rules.get(api_operation_id)
        if rule is None:
            return None
        return rule.extra_limits.get(key)

    def _prune(self, bucket: deque[float], window_seconds: float, now: float) -> None:
        cutoff = now - window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def check_and_record(self, api_operation_id: str) -> None:
        """Check local capacity and record one request; raises ExnessRateLimitError if full."""
        now = float(self._clock())

        if self._global_rule is not None:
            self._prune(self._global_hits, self._global_rule.window_seconds, now)
            if len(self._global_hits) >= self._global_rule.limit:
                raise ExnessRateLimitError(
                    f"Local global REST rate limit reached ({self._global_rule.limit}/"
                    f"{self._global_rule.window_seconds}s)",
                    http_status=429,
                    code=3015,
                    error_message="REQUEST_RATE_LIMIT",
                )

        rule = self._method_rules.get(api_operation_id)
        if rule is not None:
            hits = self._method_hits.setdefault(api_operation_id, deque())
            self._prune(hits, rule.window_seconds, now)
            if len(hits) >= rule.limit:
                raise ExnessRateLimitError(
                    f"Local REST rate limit reached for {api_operation_id} "
                    f"({rule.limit}/{rule.window_seconds}s)",
                    http_status=429,
                    code=3015,
                    error_message="REQUEST_RATE_LIMIT",
                )
            hits.append(now)

        if self._global_rule is not None:
            self._global_hits.append(now)

    def _wait_seconds_if_full(self, api_operation_id: str, now: float) -> float:
        wait = 0.0
        if self._global_rule is not None:
            self._prune(self._global_hits, self._global_rule.window_seconds, now)
            if len(self._global_hits) >= self._global_rule.limit:
                wait = max(wait, (self._global_hits[0] + self._global_rule.window_seconds) - now)
        rule = self._method_rules.get(api_operation_id)
        if rule is not None:
            hits = self._method_hits.setdefault(api_operation_id, deque())
            self._prune(hits, rule.window_seconds, now)
            if len(hits) >= rule.limit:
                wait = max(wait, (hits[0] + rule.window_seconds) - now)
        return max(0.0, wait)

    async def acquire(
        self, api_operation_id: str, *, max_wait_seconds: float = 1.5
    ) -> None:
        """Wait briefly for short sliding windows (e.g. 2/1.0s) without blocking other ops."""
        async with self._async_lock:
            now = float(self._clock())
            wait = self._wait_seconds_if_full(api_operation_id, now)
            if wait <= 0.0 or wait > max_wait_seconds:
                self.check_and_record(api_operation_id)
                return
        await asyncio.sleep(wait + 0.02)
        async with self._async_lock:
            self.check_and_record(api_operation_id)
