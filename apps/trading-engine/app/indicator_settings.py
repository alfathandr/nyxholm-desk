"""Persisted indicator settings shared by the chart payload, the AI context and future MCP tools.

One JSON row per ``account_key`` lives in the ``indicator_settings`` SQLite table. Modules that
need the active values call :func:`get_indicator_settings`, which falls back to the defaults
when no store has been bound (unit tests, scripts).
"""

from __future__ import annotations

import re
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel

if TYPE_CHECKING:
    from app.ledger.store import TradingStore

DEFAULT_ACCOUNT_KEY = "default"
WIB_OFFSET_SECONDS = 7 * 3600

SweepFilter = Literal["all", "trend_aligned", "muted_counter_trend"]

INDICATOR_SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS indicator_settings (
    account_key TEXT PRIMARY KEY,
    settings_json TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
"""

_ANCHOR_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class IndicatorSettings(BaseModel):
    """Validated indicator parameters. JSON uses camelCase, Python uses snake_case."""

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        alias_generator=to_camel,
        validate_assignment=True,
    )

    ema_periods: list[int] = Field(default_factory=lambda: [20, 50, 200])
    atr_period: int = Field(default=14, ge=2, le=100)
    rsi_period: int = Field(default=14, ge=2, le=100)
    adx_period: int = Field(default=14, ge=2, le=100)
    vwap_enabled: bool = True
    # Session anchor as HH:MM in WIB (UTC+7). Default 00:00 WIB.
    vwap_anchor: str = "00:00"
    daily_pivot_enabled: bool = True
    volume_profile_enabled: bool = True
    value_area_pct: int = Field(default=70, ge=50, le=95)
    liquidity_zones_enabled: bool = True
    sweep_filter: SweepFilter = "trend_aligned"
    tweezer_enabled: bool = True

    @field_validator("ema_periods")
    @classmethod
    def _check_ema_periods(cls, value: list[int]) -> list[int]:
        if len(value) != 3:
            raise ValueError("emaPeriods harus berisi tepat 3 periode (cepat, menengah, lambat)")
        if any(p < 2 or p > 500 for p in value):
            raise ValueError("setiap periode EMA harus di antara 2 dan 500")
        if not (value[0] < value[1] < value[2]):
            raise ValueError("emaPeriods harus naik ketat: cepat < menengah < lambat")
        return value

    @field_validator("vwap_anchor")
    @classmethod
    def _check_anchor(cls, value: str) -> str:
        if not _ANCHOR_RE.match(value):
            raise ValueError("vwapAnchor harus berformat HH:MM (00:00 sampai 23:59, WIB)")
        return value

    @property
    def vwap_anchor_utc_seconds(self) -> int:
        """Seconds after UTC midnight at which the VWAP session restarts."""
        hh, mm = self.vwap_anchor.split(":")
        wib_seconds = int(hh) * 3600 + int(mm) * 60
        return (wib_seconds - WIB_OFFSET_SECONDS) % 86400


class IndicatorSettingsRecord(BaseModel):
    """Settings plus persistence metadata returned by the API."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, alias_generator=to_camel)

    settings: IndicatorSettings
    revision: int
    updated_at: str


DEFAULT_INDICATOR_SETTINGS = IndicatorSettings()

_lock = threading.Lock()
_bound_store: TradingStore | None = None
_cache: dict[str, IndicatorSettings] = {}


def bind_indicator_settings_store(store: TradingStore | None) -> None:
    """Register the store used by :func:`get_indicator_settings` and drop cached values."""
    global _bound_store
    with _lock:
        _bound_store = store
        _cache.clear()


def invalidate_indicator_settings_cache(account_key: str | None = None) -> None:
    with _lock:
        if account_key is None:
            _cache.clear()
        else:
            _cache.pop(account_key, None)


def get_indicator_settings(account_key: str = DEFAULT_ACCOUNT_KEY) -> IndicatorSettings:
    """Return the active indicator settings (defaults when nothing has been saved)."""
    with _lock:
        cached = _cache.get(account_key)
        store = _bound_store
    if cached is not None:
        return cached
    if store is None:
        return DEFAULT_INDICATOR_SETTINGS
    try:
        record = store.get_indicator_settings(account_key)
    except Exception:
        return DEFAULT_INDICATOR_SETTINGS
    value = record.settings if record is not None else DEFAULT_INDICATOR_SETTINGS
    with _lock:
        if _bound_store is store:
            _cache[account_key] = value
    return value


def now_iso() -> str:
    return datetime.now(UTC).isoformat()
