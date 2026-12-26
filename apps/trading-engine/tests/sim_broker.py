"""Broker tiruan untuk test: akun Exness pura-pura yang menyimpan posisi di SQLite.

Asalnya simulator demo aplikasi lama. Aplikasi tidak lagi punya mode simulasi, jadi kode ini
hanya dipakai test. ``SimRuntime`` memasangnya di tempat adapter Exness, sehingga jalur yang
diuji adalah jalur akun yang terhubung (mode ``real``).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from pydantic import Field

from app import db
from app.config import Settings
from app.domain import (
    HUNDRED,
    Q2,
    ZERO,
    InstrumentSpec,
    TickSnapshot,
    compute_hedged_used_margin,
    fmt_ledger_money,
    fmt_lot,
    fmt_money,
    fmt_price,
    parse_decimal,
    utc_now,
)
from app.exness.requote import is_requote_execution_symbol, price_to_points
from app.instruments import (
    SUPPORTED_INSTRUMENTS,
    effective_exness_leverage,
    get_instrument_profile,
    normalize_instrument,
)
from app.ledger.pairing import CloseHint, annotate_history, opposite_side
from app.ledger.performance import clear_baselines_in_tx
from app.ledger.store import OptimisticConcurrencyError, TradingStore
from app.main import create_app
from app.market_data.gateway import MarketDataGateway
from app.runtime import TradingRuntime
from app.schemas.trading import (
    CENT_ACCOUNT_CURRENCIES,
    StrictModel,
    Timeframe,
    TradingAccount,
    TradingCandle,
    TradingCandlesResponse,
    TradingHistoryItem,
    TradingHistoryResponse,
    TradingMode,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingOperationAck,
    TradingOrder,
    TradingPlaceOrderRequest,
    TradingPosition,
)
from app.timeutil import parse_ts, wib_date_str, wib_day_bounds_utc

_NY_TZ = ZoneInfo("America/New_York")
logger = logging.getLogger("nyxholm.trading.simulator")

HistoricalCandlesProvider = Callable[
    [Timeframe, int, datetime | None, datetime | None],
    Awaitable[TradingCandlesResponse],
]


def _quant_money(val: Decimal, quantum: Decimal = Q2) -> Decimal:
    return val.quantize(quantum, rounding=ROUND_HALF_UP)


def _ledger_quantum(account_units_per_usd: Decimal) -> Decimal:
    # Keep enough USD decimal places to render a cent in the simulated account currency.
    return (
        Decimal(1).scaleb(-max(2, account_units_per_usd.adjusted() + 4))
        if account_units_per_usd > 1
        else Q2
    )


TradingDemoAccountType = Literal["standard", "standard_cent", "pro", "raw_spread", "zero"]
TradingDemoCurrency = Literal[
    "AED",
    "ARS",
    "AUD",
    "AZN",
    "BDT",
    "BHD",
    "BND",
    "BRL",
    "CAD",
    "CHF",
    "CNY",
    "EGP",
    "EUR",
    "GBP",
    "GHS",
    "HKD",
    "HUF",
    "IDR",
    "INR",
    "JOD",
    "JPY",
    "KES",
    "KRW",
    "KWD",
    "KZT",
    "MAD",
    "MBT",
    "MXN",
    "MYR",
    "NGN",
    "NZD",
    "OMR",
    "PHP",
    "PKR",
    "QAR",
    "SAR",
    "SGD",
    "THB",
    "UAH",
    "UGX",
    "USD",
    "UZS",
    "VND",
    "XOF",
    "ZAR",
    "USC",
    "EUC",
    "GBC",
    "CHC",
    "AUC",
    "CAC",
    "IDC",
    "VNC",
    "JPC",
    "THC",
]

class TradingDemoProfile(StrictModel):
    initial_balance: str = Field(alias="initialBalance")
    account_type: TradingDemoAccountType = Field(alias="accountType")
    currency: TradingDemoCurrency = "USD"
    account_units_per_usd: str = Field(default="1", alias="accountUnitsPerUsd")
    leverage: int = Field(ge=2, le=2000)
    contract_size: str = Field(default="100", alias="contractSize")
    commission_per_lot_side: str = Field(alias="commissionPerLotSide")
    swap_free: bool = Field(alias="swapFree")
    swap_long_per_lot: str = Field(alias="swapLongPerLot")
    swap_short_per_lot: str = Field(alias="swapShortPerLot")
    margin_call_level_pct: str = Field(alias="marginCallLevelPct")
    stop_out_level_pct: str = Field(alias="stopOutLevelPct")
    revision: int = Field(ge=0)
    updated_at: datetime = Field(alias="updatedAt")


class TradingDemoProfileUpdate(StrictModel):
    """Every field is optional: omitted or null keeps the stored value (or the account-type
    default where the engine already falls back to one). Sent values are validated as before."""

    initial_balance: str | None = Field(default=None, alias="initialBalance")
    account_type: TradingDemoAccountType | None = Field(default=None, alias="accountType")
    currency: TradingDemoCurrency | None = None
    account_units_per_usd: str | None = Field(default=None, alias="accountUnitsPerUsd")
    leverage: int | None = Field(default=None, ge=2, le=2000)
    commission_per_lot_side: str | None = Field(default=None, alias="commissionPerLotSide")
    swap_free: bool | None = Field(default=None, alias="swapFree")
    swap_long_per_lot: str | None = Field(default=None, alias="swapLongPerLot")
    swap_short_per_lot: str | None = Field(default=None, alias="swapShortPerLot")
    stop_out_level_pct: str | None = Field(default=None, alias="stopOutLevelPct")


class TradingDemoResetRequest(StrictModel):
    initial_balance: str | None = Field(default=None, alias="initialBalance")


ACCOUNT_TYPE_PRESETS: dict[TradingDemoAccountType, dict[str, str]] = {
    "standard": {
        "commission_per_lot_side": "0.00",
        "margin_call_level_pct": "60.00",
        "stop_out_level_pct": "0.00",
    },
    "standard_cent": {
        "commission_per_lot_side": "0.00",
        "margin_call_level_pct": "60.00",
        "stop_out_level_pct": "0.00",
    },
    "pro": {
        "commission_per_lot_side": "0.00",
        "margin_call_level_pct": "30.00",
        "stop_out_level_pct": "0.00",
    },
    "raw_spread": {
        "commission_per_lot_side": "3.50",
        "margin_call_level_pct": "30.00",
        "stop_out_level_pct": "0.00",
    },
    "zero": {
        "commission_per_lot_side": "5.50",
        "margin_call_level_pct": "30.00",
        "stop_out_level_pct": "0.00",
    },
}

DEMO_ACCOUNT_KEY = "real"

DEMO_SCHEMA = """
CREATE TABLE IF NOT EXISTS demo_profile (
    id BIGINT PRIMARY KEY CHECK (id = 1),
    initial_balance TEXT NOT NULL,
    ledger_initial_balance TEXT,
    balance TEXT NOT NULL,
    account_type TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    account_units_per_usd TEXT NOT NULL DEFAULT '1',
    leverage BIGINT NOT NULL,
    contract_size TEXT NOT NULL DEFAULT '100',
    commission_per_lot_side TEXT NOT NULL,
    swap_free BIGINT NOT NULL DEFAULT 1,
    swap_long_per_lot TEXT NOT NULL DEFAULT '-18.50',
    swap_short_per_lot TEXT NOT NULL DEFAULT '4.20',
    margin_call_level_pct TEXT NOT NULL DEFAULT '60.00',
    stop_out_level_pct TEXT NOT NULL DEFAULT '0.00',
    day_start_date TEXT NOT NULL,
    day_start_equity TEXT NOT NULL,
    revision BIGINT NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS demo_positions (
    id TEXT PRIMARY KEY,
    instrument TEXT NOT NULL,
    side TEXT NOT NULL,
    volume TEXT NOT NULL,
    initial_volume TEXT NOT NULL,
    open_price TEXT NOT NULL,
    stop_loss TEXT,
    take_profit TEXT,
    sltp_order_id TEXT,
    commission TEXT NOT NULL DEFAULT '0.00',
    swap TEXT NOT NULL DEFAULT '0.00',
    state TEXT NOT NULL DEFAULT 'open',
    comment TEXT,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS demo_orders (
    id TEXT PRIMARY KEY,
    position_id TEXT,
    instrument TEXT NOT NULL,
    order_type TEXT NOT NULL,
    state TEXT NOT NULL,
    side TEXT,
    volume TEXT,
    price TEXT,
    stop_loss TEXT,
    take_profit TEXT,
    comment TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS demo_deals (
    id TEXT PRIMARY KEY,
    position_id TEXT,
    order_id TEXT,
    kind TEXT NOT NULL,
    instrument TEXT NOT NULL,
    side TEXT,
    volume TEXT NOT NULL,
    entry_price TEXT,
    exit_price TEXT,
    spread_usd TEXT,
    spread_points TEXT,
    commission TEXT NOT NULL DEFAULT '0.00',
    swap TEXT NOT NULL DEFAULT '0.00',
    net_pnl TEXT NOT NULL DEFAULT '0.00',
    balance_delta TEXT NOT NULL DEFAULT '0.00',
    reason TEXT,
    timestamp TEXT NOT NULL,
    rowid BIGINT GENERATED ALWAYS AS IDENTITY
);
CREATE INDEX IF NOT EXISTS idx_demo_deals_timestamp ON demo_deals(timestamp);
"""

DEMO_PROFILE_INSERT = """
                INSERT INTO demo_profile (
                    id, initial_balance, balance, account_type, leverage, contract_size,
                    commission_per_lot_side, swap_free, swap_long_per_lot, swap_short_per_lot,
                    margin_call_level_pct, stop_out_level_pct, day_start_date, day_start_equity,
                    revision, updated_at
                ) VALUES (
                    1, '20.00', '20.00', 'standard', 2000, '100',
                    '0.00', 1, '-18.50', '4.20',
                    '60.00', '0.00', ?, '20.00', 0, ?
                ) ON CONFLICT DO NOTHING
                """


@dataclass(frozen=True, slots=True)
class DemoReconciliationReport:
    ok: bool
    replayed_balance: Decimal
    stored_balance: Decimal
    floating_pnl: Decimal
    replayed_equity: Decimal
    used_margin: Decimal
    free_margin: Decimal
    discrepancies: list[str] = field(default_factory=list)


def reconcile_demo_ledger(
    store: TradingStore,
    quote: TickSnapshot | None = None,
) -> DemoReconciliationReport:
    """Independently replay all demo_deals and open positions with Decimal arithmetic."""
    with store.connect() as conn:
        profile = conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone()
        deals = conn.execute("SELECT * FROM demo_deals ORDER BY rowid ASC").fetchall()
        positions = conn.execute(
                "SELECT * FROM demo_positions WHERE state = 'open' ORDER BY opened_at"
            ).fetchall()

    initial_balance = parse_decimal(
        profile["ledger_initial_balance"] or profile["initial_balance"],
        name="ledger_initial_balance",
    )
    stored_balance = parse_decimal(profile["balance"], name="balance")
    contract_size = parse_decimal(profile["contract_size"], name="contract_size")
    leverage = Decimal(int(profile["leverage"]))

    replayed_balance = initial_balance
    for deal in deals:
        delta = parse_decimal(deal["balance_delta"], name="balance_delta")
        replayed_balance += delta

    floating_pnl = ZERO
    buy_vol = ZERO
    sell_vol = ZERO
    buy_notional = ZERO
    sell_notional = ZERO

    for pos in positions:
        vol = parse_decimal(pos["volume"], name="volume")
        open_p = parse_decimal(pos["open_price"], name="open_price")
        side = str(pos["side"])
        if side == "buy":
            buy_vol += vol
            buy_notional += vol * open_p
            if quote is not None:
                floating_pnl += vol * (quote.bid - open_p) * contract_size
        else:
            sell_vol += vol
            sell_notional += vol * open_p
            if quote is not None:
                floating_pnl += vol * (open_p - quote.ask) * contract_size

    # Exness hedged margin rule: fully hedged = 0% margin; partially hedged = net unhedged leg.
    if buy_vol > sell_vol:
        unhedged_vol = buy_vol - sell_vol
        avg_open = buy_notional / buy_vol
        used_margin = (unhedged_vol * contract_size * avg_open) / leverage
    elif sell_vol > buy_vol:
        unhedged_vol = sell_vol - buy_vol
        avg_open = sell_notional / sell_vol
        used_margin = (unhedged_vol * contract_size * avg_open) / leverage
    else:
        used_margin = ZERO

    replayed_equity = replayed_balance + floating_pnl
    free_margin = replayed_equity - used_margin

    discrepancies: list[str] = []
    if replayed_balance != stored_balance:
        discrepancies.append(
            f"balance_mismatch: replayed={fmt_ledger_money(replayed_balance)} "
            f"stored={fmt_ledger_money(stored_balance)}"
        )

    return DemoReconciliationReport(
        ok=len(discrepancies) == 0,
        replayed_balance=replayed_balance,
        stored_balance=stored_balance,
        floating_pnl=floating_pnl,
        replayed_equity=replayed_equity,
        used_margin=used_margin,
        free_margin=free_margin,
        discrepancies=discrepancies,
    )


def is_demo_hmr_window(
    symbol: str | None,
    now: datetime | None = None,
    *,
    calendar_blackout: bool = False,
) -> bool:
    """True when Exness HMR applies in the simulator (news blackout, pre-weekend close, reopen)."""
    if calendar_blackout:
        return True
    profile = get_instrument_profile(symbol)
    if profile.is_24x7:
        return False
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    ny_now = now_utc.astimezone(_NY_TZ)
    wd = ny_now.weekday()
    hr = ny_now.hour
    # Friday 14:00-17:00 NY (3 hours before weekend close)
    if wd == 4 and 14 <= hr < 17:
        return True
    # First hour after Sunday reopen
    if wd == 6:
        if profile.symbol == "XAUUSD" and 18 <= hr < 19:
            return True
        if profile.symbol != "XAUUSD" and 17 <= hr < 18:
            return True
    return False


def value_per_price_unit(
    symbol: str | None,
    volume: Decimal,
    contract_size: Decimal | None = None,
) -> Decimal:
    """Return USD PnL per 1.00 quote price unit move for ``symbol`` at ``volume`` lots."""
    return get_instrument_profile(symbol).value_per_price_unit(
        volume, contract_size=contract_size
    )


def pnl_usd(
    symbol: str | None,
    price_delta: Decimal,
    volume: Decimal,
    contract_size: Decimal | None = None,
) -> Decimal:
    """Return USD PnL magnitude for ``symbol`` given price movement and lot volume."""
    return get_instrument_profile(symbol).pnl_usd(
        price_delta, volume, contract_size=contract_size
    )


def price_distance_for_usd(
    symbol: str | None,
    target_usd: Decimal,
    volume: Decimal,
    contract_size: Decimal | None = None,
) -> Decimal:
    """Convert target USD into quote price distance for ``symbol``, quantized to point_digits."""
    return get_instrument_profile(symbol).price_distance_for_usd(
        target_usd, volume, contract_size=contract_size
    )


def spread_cost_usd(
    symbol: str | None,
    spread_price: Decimal,
    volume: Decimal | None = None,
    contract_size: Decimal | None = None,
) -> Decimal:
    """Return actual spread cost in USD for ``symbol`` at ``volume`` (defaults to volume_min)."""
    return get_instrument_profile(symbol).spread_cost_usd(
        spread_price, volume=volume, contract_size=contract_size
    )


class DemoSimulatorAdapter:
    """SQLite-backed Exness-Mirrored Demo Simulator with live-tick SL/TP & Stop-Out execution."""

    def __init__(
        self,
        store: TradingStore,
        market_data: MarketDataGateway,
        *,
        historical_candles_ttl_seconds: float = 15.0,
    ) -> None:
        self._store = store
        self._rest = SimRest(self)
        self._snapshot_cache: dict[str, Any] | None = None
        with store.transaction() as conn:
            for stmt in DEMO_SCHEMA.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
            now_iso = utc_now().isoformat()
            conn.execute(DEMO_PROFILE_INSERT, (wib_date_str(utc_now()), now_iso))
        self._market_data = market_data
        self._historical_candles_provider: HistoricalCandlesProvider | None = None
        self._historical_candles_ttl = historical_candles_ttl_seconds
        # Set by the runtime: per-position close hints (actor, last SL/TP, known side)
        self.history_hint_provider: Callable[[], Mapping[str, CloseHint]] | None = None
        self._historical_candles_cache: dict[
            tuple[Timeframe, int], tuple[float, TradingCandlesResponse]
        ] = {}
        # Set by the runtime: latest quote of any instrument (multi-instrument Python bots).
        # Positions of an instrument other than the ticked one are valued at their own quote.
        self.quote_lookup: Callable[[str], TickSnapshot | None] | None = None
        # Set by the runtime: True when Exness HMR applies to an instrument in the simulator.
        self.hmr_provider: Callable[[str], bool] | None = None
        self.dynamic_leverage_enabled: bool = False
        self._margin_call_active: bool = False

    def _quote_for(self, instrument: str, quote: TickSnapshot | None) -> TickSnapshot | None:
        """Quote of ``instrument``: ``quote`` when it is that instrument, else the runtime book."""
        canon = normalize_instrument(instrument)
        if quote is not None and normalize_instrument(quote.instrument) == canon:
            return quote
        if self.quote_lookup is not None:
            try:
                found = self.quote_lookup(canon)
            except Exception:  # pragma: no cover - defensive
                found = None
            if found is not None and normalize_instrument(found.instrument) == canon:
                return found
        return None

    def _contract_size_for(self, profile: Mapping[str, Any], instrument: str) -> Decimal:
        """Contract size of ``instrument``: the synced profile value for the active instrument,
        the instrument profile (account type aware) for any other one."""
        inst = str(instrument or self._active_instrument())
        if normalize_instrument(inst) == normalize_instrument(self._active_instrument()):
            return parse_decimal(profile["contract_size"])
        return get_instrument_profile(inst).effective_contract_size(str(profile["account_type"]))

    def _commission_side_for(self, profile: Mapping[str, Any], instrument: str) -> Decimal:
        """Per-lot per-side commission of ``instrument`` (profile value for the active one)."""
        inst = str(instrument or self._active_instrument())
        if normalize_instrument(inst) == normalize_instrument(self._active_instrument()):
            return parse_decimal(profile["commission_per_lot_side"])
        return get_instrument_profile(inst).commission_per_lot_side(str(profile["account_type"]))

    def _swap_rates_for(
        self, profile: Mapping[str, Any], instrument: str
    ) -> tuple[Decimal, Decimal]:
        """(swap_long_per_lot, swap_short_per_lot) for ``instrument``."""
        inst = str(instrument or self._active_instrument())
        if normalize_instrument(inst) == normalize_instrument(self._active_instrument()):
            return (
                parse_decimal(profile["swap_long_per_lot"]),
                parse_decimal(profile["swap_short_per_lot"]),
            )
        inst_prof = get_instrument_profile(inst)
        is_cent = str(profile["account_type"]) == "standard_cent" and inst_prof.supports_cent
        return (
            parse_decimal(self._format_default_swap(inst_prof.default_swap_long, is_cent=is_cent)),
            parse_decimal(self._format_default_swap(inst_prof.default_swap_short, is_cent=is_cent)),
        )

    def _effective_leverage_for(
        self,
        profile: Mapping[str, Any],
        instrument: str,
        *,
        equity_usd: Decimal | None = None,
    ) -> Decimal:
        base_lev = int(profile["leverage"])
        hmr = False
        if self.hmr_provider is not None:
            try:
                hmr = bool(self.hmr_provider(normalize_instrument(instrument)))
            except Exception:  # pragma: no cover - defensive
                hmr = False
        if not hmr and not self.dynamic_leverage_enabled:
            return Decimal(base_lev)
        eq = equity_usd if equity_usd is not None else parse_decimal(profile["balance"])
        if self.dynamic_leverage_enabled:
            return Decimal(
                effective_exness_leverage(
                    base_lev, equity_usd=eq, instrument=instrument, hmr_active=hmr
                )
            )
        hmr_cap = get_instrument_profile(instrument).hmr_max_leverage
        return Decimal(max(2, min(base_lev, hmr_cap)))

    def _used_margin(
        self,
        profile: Mapping[str, Any],
        legs: list[tuple[str, str, Decimal, Decimal]],
        quantum: Decimal,
        *,
        equity_usd: Decimal | None = None,
    ) -> Decimal:
        """Exness hedged margin, netted per instrument (instrument, side, volume, open price)."""
        groups: dict[str, list[Decimal]] = {}
        for inst, side, vol, px in legs:
            g = groups.setdefault(normalize_instrument(inst), [ZERO, ZERO, ZERO, ZERO])
            if side == "buy":
                g[0] += vol
                g[1] += vol * px
            else:
                g[2] += vol
                g[3] += vol * px
        total = ZERO
        for inst, g in groups.items():
            eff_leverage = self._effective_leverage_for(profile, inst, equity_usd=equity_usd)
            total += _quant_money(
                compute_hedged_used_margin(
                    buy_vol=g[0],
                    buy_notional=g[1],
                    sell_vol=g[2],
                    sell_notional=g[3],
                    contract_size=self._contract_size_for(profile, inst),
                    leverage=eff_leverage,
                    quantum=quantum,
                ),
                quantum,
            )
        return _quant_money(total, quantum)

    def set_historical_candles_provider(self, provider: HistoricalCandlesProvider | None) -> None:
        """Attach an upstream historical candles provider (e.g. Exness REST) for chart backfill."""
        self._historical_candles_provider = provider
        self._historical_candles_cache.clear()

    def clear_candles_cache(self) -> None:
        """Clear cached historical candles (e.g. after switching active instrument)."""
        self._historical_candles_cache.clear()

    def _active_instrument(self) -> str:
        return self._store.get_instrument()

    @staticmethod
    def _format_default_swap(swap_val: Decimal, *, is_cent: bool) -> str:
        if is_cent:
            scaled = (swap_val * Decimal("0.01")).normalize()
            return "0.00" if scaled == ZERO else format(scaled, "f")
        return fmt_money(swap_val)

    def sync_instrument(self, instrument: str) -> TradingDemoProfile:
        """Update demo_profile contract_size, commission, and swaps for the active instrument."""
        profile = get_instrument_profile(instrument)
        self.clear_candles_cache()
        now_iso = utc_now().isoformat()
        with self._store.transaction() as conn:
            cur_row = conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone()
            account_type = str(cur_row["account_type"])
            is_cent = account_type == "standard_cent" and profile.supports_cent
            contract_size = str(profile.effective_contract_size(account_type))
            comm_side = format(profile.commission_per_lot_side(account_type), "f")
            swap_long = self._format_default_swap(profile.default_swap_long, is_cent=is_cent)
            swap_short = self._format_default_swap(profile.default_swap_short, is_cent=is_cent)
            conn.execute(
                """
                UPDATE demo_profile
                SET contract_size = ?,
                    commission_per_lot_side = ?,
                    swap_long_per_lot = ?,
                    swap_short_per_lot = ?,
                    revision = revision + 1,
                    updated_at = ?
                WHERE id = 1
                """,
                (contract_size, comm_side, swap_long, swap_short, now_iso),
            )
            self._store._append_audit_in_tx(
                conn,
                "demo.profile.instrument_synced",
                {
                    "instrument": profile.symbol,
                    "contractSize": contract_size,
                    "commissionPerLotSide": comm_side,
                    "swapLongPerLot": swap_long,
                    "swapShortPerLot": swap_short,
                },
            )
        return self.get_demo_profile()

    @property
    def mode(self) -> TradingMode:
        return "real"

    def get_demo_profile_row(self) -> dict[str, Any]:
        with self._store.connect() as conn:
            row = conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone()
            return dict(row)

    def get_demo_profile(self) -> TradingDemoProfile:
        row = self.get_demo_profile_row()
        return TradingDemoProfile(
            initialBalance=fmt_money(
                parse_decimal(row["initial_balance"]) * parse_decimal(row["account_units_per_usd"])
            ),
            accountType=row["account_type"],
            currency=row["currency"],
            accountUnitsPerUsd=row["account_units_per_usd"],
            leverage=int(row["leverage"]),
            contractSize=row["contract_size"],
            commissionPerLotSide=row["commission_per_lot_side"],
            swapFree=bool(row["swap_free"]),
            swapLongPerLot=row["swap_long_per_lot"],
            swapShortPerLot=row["swap_short_per_lot"],
            marginCallLevelPct=row["margin_call_level_pct"],
            stopOutLevelPct=row["stop_out_level_pct"],
            revision=int(row["revision"]),
            updatedAt=row["updated_at"],
        )

    def bump_demo_balance_optimistic(
        self,
        conn: db.Connection,
        *,
        expected_revision: int,
        new_balance: Decimal,
    ) -> int:
        """Atomically update demo balance only if revision matches (optimistic concurrency)."""
        now_iso = utc_now().isoformat()
        cur = conn.execute(
            """
            UPDATE demo_profile
            SET balance = ?, revision = revision + 1, updated_at = ?
            WHERE id = 1 AND revision = ?
            """,
            (fmt_ledger_money(new_balance), now_iso, expected_revision),
        )
        if cur.rowcount != 1:
            raise OptimisticConcurrencyError(
                f"Demo ledger revision conflict (expected_revision={expected_revision})"
            )
        return expected_revision + 1

    # -- Profile & Reset -----------------------------------------------------

    def get_profile(self) -> TradingDemoProfile:
        return self.get_demo_profile()

    def close_commission_usd(self, volume: Decimal, instrument: str | None = None) -> Decimal:
        profile = self.get_demo_profile_row()
        comm_side = (
            self._commission_side_for(profile, instrument)
            if instrument
            else parse_decimal(profile["commission_per_lot_side"])
        )
        return _quant_money(
            volume * comm_side,
            _ledger_quantum(parse_decimal(profile["account_units_per_usd"])),
        )

    def update_profile(
        self,
        req: TradingDemoProfileUpdate,
        *,
        expected_revision: int | None = None,
    ) -> TradingDemoProfile:
        # Nothing is mandatory: an omitted/null field keeps the stored value.
        if req.account_type is None or req.leverage is None or req.swap_free is None:
            stored = self.get_demo_profile_row()
            req = req.model_copy(
                update={
                    "account_type": req.account_type or stored["account_type"],
                    "leverage": req.leverage if req.leverage is not None else int(
                        stored["leverage"]
                    ),
                    "swap_free": req.swap_free
                    if req.swap_free is not None
                    else bool(stored["swap_free"]),
                }
            )
        preset = ACCOUNT_TYPE_PRESETS[req.account_type]
        inst_profile = get_instrument_profile(self._active_instrument())
        is_cent = req.account_type == "standard_cent"
        use_cent_scale = is_cent and inst_profile.supports_cent
        contract_size = str(inst_profile.effective_contract_size(req.account_type))
        default_comm_side = format(inst_profile.commission_per_lot_side(req.account_type), "f")
        default_swap_long = self._format_default_swap(
            inst_profile.default_swap_long, is_cent=use_cent_scale
        )
        default_swap_short = self._format_default_swap(
            inst_profile.default_swap_short, is_cent=use_cent_scale
        )
        now_iso = utc_now().isoformat()
        today = wib_date_str(utc_now())
        with self._store.transaction() as conn:
            cur_row = conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone()
            same_type = req.account_type == cur_row["account_type"]
            comm = (
                parse_decimal(req.commission_per_lot_side, name="commissionPerLotSide")
                if req.commission_per_lot_side is not None
                else parse_decimal(
                    cur_row["commission_per_lot_side"] if same_type else default_comm_side
                )
            )
            if comm < ZERO:
                raise ValueError("commissionPerLotSide must be non-negative")
            swap_long = (
                parse_decimal(req.swap_long_per_lot, name="swapLongPerLot")
                if req.swap_long_per_lot is not None
                else parse_decimal(
                    cur_row["swap_long_per_lot"] if same_type else default_swap_long
                )
            )
            swap_short = (
                parse_decimal(req.swap_short_per_lot, name="swapShortPerLot")
                if req.swap_short_per_lot is not None
                else parse_decimal(
                    cur_row["swap_short_per_lot"] if same_type else default_swap_short
                )
            )
            stop_out = (
                parse_decimal(req.stop_out_level_pct, name="stopOutLevelPct")
                if req.stop_out_level_pct is not None
                else parse_decimal(
                    cur_row["stop_out_level_pct"] if same_type else preset["stop_out_level_pct"]
                )
            )
            if stop_out < ZERO or stop_out >= HUNDRED:
                raise ValueError("stopOutLevelPct must be in [0, 100)")

            rev = int(cur_row["revision"]) if expected_revision is None else expected_revision
            currency = req.currency or cur_row["currency"]
            if is_cent != (currency in CENT_ACCOUNT_CURRENCIES):
                raise ValueError(
                    "Select a cent currency for Standard Cent "
                    "and a regular currency for other account types"
                )

            rate_raw = req.account_units_per_usd
            if currency == "USD":
                rate_raw = "1"
            elif currency == "USC":
                rate_raw = "100"
            elif rate_raw is None and currency == cur_row["currency"]:
                rate_raw = cur_row["account_units_per_usd"]
            if rate_raw is None:
                raise ValueError("accountUnitsPerUsd is required for a new non-USD currency")
            rate = parse_decimal(rate_raw, name="accountUnitsPerUsd")
            if not Decimal("0.00000001") <= rate <= Decimal("100000000"):
                raise ValueError("accountUnitsPerUsd must be between 0.00000001 and 100000000")
            initial_bal = (
                _quant_money(
                    parse_decimal(req.initial_balance, name="initialBalance") / rate,
                    _ledger_quantum(rate),
                )
                if req.initial_balance is not None
                else parse_decimal(cur_row["initial_balance"])  # same USD value, any currency
            )
            if initial_bal <= ZERO:
                raise ValueError(
                    "initialBalance must be positive and representable at the selected rate"
                )
            old_initial = parse_decimal(cur_row["initial_balance"])
            ledger_initial = parse_decimal(
                cur_row["ledger_initial_balance"] or cur_row["initial_balance"]
            )
            open_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM demo_positions WHERE state = 'open'"
                ).fetchone()["c"]
            )
            if contract_size != cur_row["contract_size"]:
                pending_order = conn.execute(
                    "SELECT 1 FROM demo_orders WHERE order_type IN ('limit', 'stop') "
                    "AND state IN ('pending_new', 'placed') LIMIT 1"
                ).fetchone()
                if open_count or pending_order:
                    raise ValueError(
                        "Close demo positions and cancel pending orders before "
                        "switching between standard and cent lots"
                    )
            sync_balance = open_count == 0 and initial_bal != old_initial
            balance = parse_decimal(cur_row["balance"])
            next_balance = (
                fmt_ledger_money(balance + initial_bal - ledger_initial)
                if sync_balance
                else str(cur_row["balance"])
            )
            next_day_date = today if sync_balance else str(cur_row["day_start_date"])
            next_day_eq = next_balance if sync_balance else str(cur_row["day_start_equity"])
            updated = conn.execute(
                """
                UPDATE demo_profile
                SET initial_balance = ?,
                    ledger_initial_balance = ?,
                    balance = ?,
                    day_start_date = ?,
                    day_start_equity = ?,
                    account_type = ?,
                    currency = ?,
                    account_units_per_usd = ?,
                    contract_size = ?,
                    leverage = ?,
                    commission_per_lot_side = ?,
                    swap_free = ?,
                    swap_long_per_lot = ?,
                    swap_short_per_lot = ?,
                    margin_call_level_pct = ?,
                    stop_out_level_pct = ?,
                    revision = revision + 1,
                    updated_at = ?
                WHERE id = 1 AND revision = ?
                """,
                (
                    fmt_ledger_money(initial_bal),
                    fmt_ledger_money(initial_bal if sync_balance else ledger_initial),
                    next_balance,
                    next_day_date,
                    next_day_eq,
                    req.account_type,
                    currency,
                    str(rate),
                    contract_size,
                    req.leverage,
                    fmt_money(comm),
                    1 if req.swap_free else 0,
                    str(swap_long) if is_cent else fmt_money(swap_long),
                    str(swap_short) if is_cent else fmt_money(swap_short),
                    preset["margin_call_level_pct"],
                    fmt_money(stop_out),
                    now_iso,
                    rev,
                ),
            )
            if updated.rowcount != 1:
                from app.ledger.store import OptimisticConcurrencyError

                raise OptimisticConcurrencyError(f"Demo profile revision conflict (expected={rev})")
            if sync_balance or str(rate) != str(cur_row["account_units_per_usd"]):
                # Balance or display units changed: the next summary re-seeds the baseline.
                clear_baselines_in_tx(conn, DEMO_ACCOUNT_KEY)
            self._store._append_audit_in_tx(
                conn,
                "demo.profile.updated",
                {
                    "accountType": req.account_type,
                    "accountCurrency": currency,
                    "accountUnitsPerUsd": str(rate),
                    "leverage": req.leverage,
                    "initialBalance": fmt_ledger_money(initial_bal),
                    "balanceSynced": sync_balance,
                    "swapFree": req.swap_free,
                },
            )
        return self.get_demo_profile()

    def reset_demo(
        self,
        req: TradingDemoResetRequest | None = None,
        *,
        expected_revision: int | None = None,
    ) -> TradingDemoProfile:
        now_iso = utc_now().isoformat()
        today = wib_date_str(utc_now())
        with self._store.transaction() as conn:
            row = conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone()
            rev = int(row["revision"]) if expected_revision is None else expected_revision
            rate = parse_decimal(row["account_units_per_usd"])
            new_bal = (
                _quant_money(
                    parse_decimal(req.initial_balance, name="initialBalance") / rate,
                    _ledger_quantum(rate),
                )
                if req is not None and req.initial_balance is not None
                else parse_decimal(row["initial_balance"])
            )
            if new_bal <= ZERO:
                raise ValueError("initialBalance must be positive")
            updated = conn.execute(
                """
                UPDATE demo_profile
                SET initial_balance = ?,
                    ledger_initial_balance = ?,
                    balance = ?,
                    day_start_date = ?,
                    day_start_equity = ?,
                    revision = revision + 1,
                    updated_at = ?
                WHERE id = 1 AND revision = ?
                """,
                (
                    fmt_ledger_money(new_bal),
                    fmt_ledger_money(new_bal),
                    fmt_ledger_money(new_bal),
                    today,
                    fmt_ledger_money(new_bal),
                    now_iso,
                    rev,
                ),
            )
            if updated.rowcount != 1:
                from app.ledger.store import OptimisticConcurrencyError

                raise OptimisticConcurrencyError(f"Demo reset revision conflict (expected={rev})")
            conn.execute("DELETE FROM demo_positions")
            conn.execute("DELETE FROM demo_orders")
            conn.execute("DELETE FROM demo_deals")
            conn.execute("DELETE FROM chart_activity WHERE mode = 'real'")
            conn.execute("DELETE FROM trade_journal WHERE mode = 'real'")
            clear_baselines_in_tx(conn, DEMO_ACCOUNT_KEY)
            self._store._append_audit_in_tx(
                conn,
                "demo.ledger.reset",
                {"initialBalance": fmt_ledger_money(new_bal), "revision": rev + 1},
            )
        return self.get_demo_profile()

    # -- Calculations --------------------------------------------------------

    def _compute_metrics(
        self,
        profile: dict[str, Any],
        positions: list[dict[str, Any]],
        quote: TickSnapshot | None,
        realized_today: Decimal,
    ) -> dict[str, Any]:
        balance = parse_decimal(profile["balance"])
        quantum = _ledger_quantum(parse_decimal(profile["account_units_per_usd"]))
        day_start_equity = parse_decimal(profile["day_start_equity"])

        floating_pnl = ZERO
        legs: list[tuple[str, str, Decimal, Decimal]] = []
        pos_details: list[dict[str, Any]] = []

        for p in positions:
            vol = parse_decimal(p["volume"])
            open_p = parse_decimal(p["open_price"])
            side = str(p["side"])
            inst = str(p.get("instrument") or self._active_instrument())
            pq = self._quote_for(inst, quote)
            contract_size = self._contract_size_for(profile, inst)
            if side == "buy":
                cur_p = pq.bid if pq is not None else open_p
                pnl = _quant_money(vol * (cur_p - open_p) * contract_size, quantum)
            else:
                cur_p = pq.ask if pq is not None else open_p
                pnl = _quant_money(vol * (open_p - cur_p) * contract_size, quantum)
            legs.append((inst, side, vol, open_p))
            floating_pnl += pnl
            pos_details.append(
                {
                    "row": p,
                    "instrument": inst,
                    "volume": vol,
                    "open_price": open_p,
                    "contract_size": contract_size,
                    "current_price": cur_p,
                    "floating_pnl": pnl,
                    "used_margin": ZERO,
                    "quote": pq,
                }
            )

        equity = _quant_money(balance + floating_pnl, quantum)
        for entry in pos_details:
            eff_lev = self._effective_leverage_for(profile, entry["instrument"], equity_usd=equity)
            entry["used_margin"] = _quant_money(
                (entry["volume"] * entry["contract_size"] * entry["open_price"]) / eff_lev,
                quantum,
            )

        used_margin = self._used_margin(profile, legs, quantum, equity_usd=equity)
        free_margin = _quant_money(equity - used_margin, quantum)
        margin_level: Decimal | None = (
            _quant_money((equity / used_margin) * HUNDRED) if used_margin > ZERO else None
        )

        daily_dd_pct = ZERO
        daily_profit_pct = ZERO
        if day_start_equity > ZERO:
            pct_change = ((equity - day_start_equity) / day_start_equity) * HUNDRED
            if pct_change < ZERO:
                daily_dd_pct = _quant_money(-pct_change)
            elif pct_change > ZERO:
                daily_profit_pct = _quant_money(pct_change)

        return {
            "balance": balance,
            "equity": equity,
            "used_margin": used_margin,
            "free_margin": free_margin,
            "margin_level": margin_level,
            "floating_pnl": floating_pnl,
            "realized_today": realized_today,
            "daily_dd_pct": daily_dd_pct,
            "daily_profit_pct": daily_profit_pct,
            "positions": pos_details,
        }

    @staticmethod
    def _season_baseline(conn: Any) -> tuple[datetime, Decimal] | None:
        """(timestamp, balance in account units) of the latest Reset Season baseline (season 2+)."""
        row = conn.execute(
            "SELECT baseline_timestamp, baseline_balance FROM desk_baselines "
            "WHERE season_id > 1 ORDER BY season_id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        ts = parse_ts(row["baseline_timestamp"])
        try:
            bal = parse_decimal(str(row["baseline_balance"]))
        except ValueError:
            return None
        if ts is None or bal <= ZERO:
            return None
        return ts, bal

    def _season_day_start(
        self, conn: Any, wib_day: str
    ) -> tuple[datetime, Decimal | None]:
        """Start of the daily-loss window: WIB midnight, or the season baseline when later.

        A Reset Season in the middle of a WIB day starts a fresh daily-loss budget: deals and
        equity before the baseline no longer count against ``maxDailyLossUsd``. Returns the
        window start and, when the baseline wins, its balance in account units.
        """
        start, _ = wib_day_bounds_utc(wib_day)
        base = self._season_baseline(conn)
        if base is not None and base[0] > start:
            start, units = base[0], base[1]
        else:
            units = None
        reset_at = self._loss_reset_at(conn)
        if reset_at is not None and reset_at > start:
            # Halt Reset: the loss window restarts now; the day-start balance stays as it was.
            return reset_at, None if units is None else units
        return start, units

    @staticmethod
    def _loss_reset_at(conn: Any) -> datetime | None:
        row = conn.execute("SELECT loss_reset_at FROM app_state WHERE id = 1").fetchone()
        return parse_ts(row["loss_reset_at"]) if row and row["loss_reset_at"] else None

    def _profile_for_day(self, conn: Any, profile: dict[str, Any], wib_day: str) -> dict[str, Any]:
        """Profile copy whose ``day_start_equity`` is the season baseline when it is later."""
        _, base_units = self._season_day_start(conn, wib_day)
        if base_units is None:
            return profile
        rate = parse_decimal(str(profile.get("account_units_per_usd") or "1"))
        if rate <= ZERO:
            return profile
        out = dict(profile)
        out["day_start_equity"] = fmt_ledger_money(base_units / rate)
        return out

    def _realized_pnl_today(self, conn: Any, wib_day: str) -> Decimal:
        """Sum of deal balance deltas since the daily-loss window start of `wib_day`.

        The window starts at WIB midnight, or at the Reset Season baseline when that is later.
        """
        _, end = wib_day_bounds_utc(wib_day)
        start, _ = self._season_day_start(conn, wib_day)
        rows = conn.execute(
            "SELECT balance_delta, timestamp FROM demo_deals "
            "WHERE timestamp >= ? AND timestamp < ?",
            # Widen the SQL prefilter by a day; the exact bound check runs in Python so mixed
            # timestamp formats (Z vs +00:00, with or without microseconds) stay correct.
            (
                (start - timedelta(days=1)).date().isoformat(),
                (end + timedelta(days=1)).date().isoformat(),
            ),
        ).fetchall()
        total = ZERO
        for r in rows:
            ts = parse_ts(r["timestamp"])
            if ts is not None and start <= ts < end:
                total += parse_decimal(r["balance_delta"])
        return total

    def _rollover_day_if_needed(self, conn: Any, profile: dict[str, Any], equity: Decimal) -> None:
        today = wib_date_str(utc_now())
        if profile["day_start_date"] != today:
            conn.execute(
                "UPDATE demo_profile SET day_start_date = ?, day_start_equity = ? WHERE id = 1",
                (today, fmt_ledger_money(equity)),
            )
            profile["day_start_date"] = today
            profile["day_start_equity"] = fmt_ledger_money(equity)

    # -- TradingAdapter implementation ---------------------------------------

    async def get_account(self, quote: TickSnapshot | None) -> TradingAccount:
        today = wib_date_str(utc_now())
        with self._store.connect() as conn:
            profile = dict(conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone())
            open_pos = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM demo_positions WHERE state = 'open' ORDER BY opened_at"
                ).fetchall()
            ]
            realized_today = self._realized_pnl_today(conn, today)

        metrics = self._compute_metrics(profile, open_pos, quote, realized_today)
        if profile["day_start_date"] != today:
            with self._store.transaction() as conn:
                profile = dict(conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone())
                if profile["day_start_date"] != today:
                    open_pos = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM demo_positions WHERE state = 'open' ORDER BY opened_at"
                        ).fetchall()
                    ]
                    realized_today = self._realized_pnl_today(conn, today)
                    metrics = self._compute_metrics(profile, open_pos, quote, realized_today)
                    self._rollover_day_if_needed(conn, profile, metrics["equity"])
                    metrics = self._compute_metrics(profile, open_pos, quote, realized_today)
        with self._store.connect() as conn:
            day_profile = self._profile_for_day(conn, profile, today)
        if day_profile is not profile:
            # Daily drawdown % starts from the Reset Season baseline when it is later today.
            metrics = self._compute_metrics(day_profile, open_pos, quote, realized_today)
        rate = parse_decimal(profile["account_units_per_usd"])
        return TradingAccount(
            mode="real",
            accountType=profile["account_type"],
            currency=profile["currency"],
            accountUnitsPerUsd=profile["account_units_per_usd"],
            contractSize=profile["contract_size"],
            leverage=int(profile["leverage"]),
            balance=fmt_money(metrics["balance"] * rate),
            equity=fmt_money(metrics["equity"] * rate),
            usedMargin=fmt_money(metrics["used_margin"] * rate),
            freeMargin=fmt_money(metrics["free_margin"] * rate),
            marginLevelPct=(
                fmt_money(metrics["margin_level"]) if metrics["margin_level"] is not None else None
            ),
            floatingPnl=fmt_money(metrics["floating_pnl"] * rate),
            realizedPnlToday=fmt_money(metrics["realized_today"] * rate),
            dailyDrawdownPct=fmt_money(metrics["daily_dd_pct"]),
            dailyProfitPct=fmt_money(metrics["daily_profit_pct"]),
            marginCallLevelPct=profile["margin_call_level_pct"],
            stopOutLevelPct=profile["stop_out_level_pct"],
            openPositionsCount=len(open_pos),
            revision=int(profile["revision"]),
            updatedAt=utc_now(),
        )

    async def get_candles(
        self,
        timeframe: Timeframe,
        count: int = 200,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> TradingCandlesResponse:
        live = self._market_data.get_candles(timeframe, count=count)
        provider = self._historical_candles_provider
        if provider is None:
            return live

        hist: TradingCandlesResponse | None = None
        cache_key = (timeframe, count)
        use_cache = start is None and end is None
        if use_cache:
            cached = self._historical_candles_cache.get(cache_key)
            if cached is not None and (time.monotonic() - cached[0]) < self._historical_candles_ttl:
                hist = cached[1]

        if hist is None:
            try:
                hist = await provider(timeframe, count, start, end)
                if use_cache and hist.items:
                    self._historical_candles_cache[cache_key] = (time.monotonic(), hist)
            except Exception as exc:
                logger.warning(
                    "Historical candles backfill failed for %s (using live bars): %s",
                    timeframe,
                    exc,
                )
                return live

        if not hist.items:
            return live

        merged: dict[int, TradingCandle] = {bar.time: bar for bar in hist.items}
        for bar in live.items:
            existing = merged.get(bar.time)
            if existing is None:
                merged[bar.time] = bar
            else:
                hi_existing = parse_decimal(existing.high, name="high")
                hi_live = parse_decimal(bar.high, name="high")
                lo_existing = parse_decimal(existing.low, name="low")
                lo_live = parse_decimal(bar.low, name="low")
                merged_vol = bar.volume or existing.volume
                if existing.volume is not None and bar.volume is not None:
                    try:
                        vol_existing = parse_decimal(existing.volume, name="volume")
                        vol_live = parse_decimal(bar.volume, name="volume")
                        merged_vol = existing.volume if vol_existing >= vol_live else bar.volume
                    except ValueError:
                        merged_vol = bar.volume or existing.volume
                merged[bar.time] = TradingCandle(
                    time=bar.time,
                    open=existing.open,
                    high=bar.high if hi_live > hi_existing else existing.high,
                    low=bar.low if lo_live < lo_existing else existing.low,
                    close=bar.close,
                    volume=merged_vol,
                )

        ordered = [merged[ts] for ts in sorted(merged)]
        if use_cache and len(ordered) > count:
            ordered = ordered[-count:]

        return TradingCandlesResponse(
            instrument=hist.instrument or live.instrument,
            timeframe=timeframe,
            source=hist.source,
            items=ordered,
        )

    async def list_positions(self, quote: TickSnapshot | None) -> list[TradingPosition]:
        today = wib_date_str(utc_now())
        with self._store.connect() as conn:
            profile = dict(conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone())
            open_pos = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM demo_positions WHERE state = 'open' ORDER BY opened_at DESC"
                ).fetchall()
            ]
            realized_today = self._realized_pnl_today(conn, today)

        metrics = self._compute_metrics(profile, open_pos, quote, realized_today)
        rate = parse_decimal(profile["account_units_per_usd"])
        out: list[TradingPosition] = []
        for entry in metrics["positions"]:
            row = entry["row"]
            pq = entry.get("quote")
            digits = (
                pq.point_digits
                if pq is not None
                else get_instrument_profile(
                    str(row["instrument"] or self._active_instrument())
                ).point_digits
            )
            out.append(
                TradingPosition(
                    id=row["id"],
                    mode="real",
                    instrument=row["instrument"],
                    side=row["side"],
                    volume=row["volume"],
                    openPrice=row["open_price"],
                    currentPrice=fmt_price(entry["current_price"], digits),
                    stopLoss=row["stop_loss"],
                    takeProfit=row["take_profit"],
                    floatingPnl=fmt_money(entry["floating_pnl"] * rate),
                    commission=fmt_money(parse_decimal(row["commission"]) * rate),
                    swap=fmt_money(parse_decimal(row["swap"]) * rate),
                    usedMargin=fmt_money(entry["used_margin"] * rate),
                    sltpOrderId=row["sltp_order_id"],
                    comment=row["comment"],
                    openedAt=row["opened_at"],
                )
            )
        return out

    def _open_position_in_tx(
        self,
        conn: Any,
        *,
        req: TradingOpenPositionRequest,
        quote: TickSnapshot,
        expected_revision: int | None = None,
    ) -> tuple[str, str | None]:
        vol = parse_decimal(req.volume, name="volume")
        if vol <= ZERO:
            raise ValueError("volume must be positive")
        sl = parse_decimal(req.stop_loss, name="stopLoss") if req.stop_loss else None
        tp = parse_decimal(req.take_profit, name="takeProfit") if req.take_profit else None

        if req.instrument and normalize_instrument(req.instrument) != normalize_instrument(
            quote.instrument
        ):
            raise ValueError(
                f"Kuotasi {quote.instrument} tidak cocok dengan instrumen order {req.instrument}"
            )
        fill_price = quote.ask if req.side == "buy" else quote.bid
        now_iso = utc_now().isoformat()
        pos_id = f"sim-pos-{uuid.uuid4().hex[:12]}"
        sltp_order_id = f"sim-ord-{uuid.uuid4().hex[:12]}" if (sl or tp) else None
        deal_id = f"sim-deal-{uuid.uuid4().hex[:12]}"

        profile = dict(conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone())
        rev = int(profile["revision"]) if expected_revision is None else expected_revision
        open_pos = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM demo_positions WHERE state = 'open' ORDER BY opened_at"
            ).fetchall()
        ]
        today = wib_date_str(utc_now())
        metrics = self._compute_metrics(
            profile, open_pos, quote, self._realized_pnl_today(conn, today)
        )
        self._rollover_day_if_needed(conn, profile, metrics["equity"])

        quantum = _ledger_quantum(parse_decimal(profile["account_units_per_usd"]))
        new_inst = str(req.instrument or quote.instrument)

        # Exness post-trade hedged margin, netted per instrument (0% incremental when hedging)
        legs = [
            (
                str(p.get("instrument") or self._active_instrument()),
                str(p["side"]),
                parse_decimal(p["volume"]),
                parse_decimal(p["open_price"]),
            )
            for p in open_pos
        ]
        legs.append((new_inst, req.side, vol, fill_price))
        next_used_margin = self._used_margin(
            profile, legs, quantum, equity_usd=metrics["equity"]
        )
        required_margin = max(ZERO, next_used_margin - metrics["used_margin"])
        open_comm = _quant_money(vol * self._commission_side_for(profile, new_inst), quantum)

        if required_margin + open_comm > metrics["free_margin"]:
            raise ValueError(
                f"INSUFFICIENT_MARGIN: required={fmt_money(required_margin + open_comm)}, "
                f"free={fmt_money(metrics['free_margin'])}"
            )

        new_balance = parse_decimal(profile["balance"]) - open_comm
        self.bump_demo_balance_optimistic(
            conn, expected_revision=rev, new_balance=new_balance
        )

        sl_str = fmt_price(sl, quote.point_digits) if sl is not None else None
        tp_str = fmt_price(tp, quote.point_digits) if tp is not None else None
        fill_str = fmt_price(fill_price, quote.point_digits)

        conn.execute(
            """
            INSERT INTO demo_positions (
                id, instrument, side, volume, initial_volume, open_price,
                stop_loss, take_profit, sltp_order_id, commission, swap,
                state, comment, opened_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '0.00', 'open', ?, ?)
            """,
            (
                pos_id,
                req.instrument or quote.instrument,
                req.side,
                fmt_lot(vol),
                fmt_lot(vol),
                fill_str,
                sl_str,
                tp_str,
                sltp_order_id,
                fmt_ledger_money(open_comm),
                req.comment,
                now_iso,
            ),
        )

        if sltp_order_id is not None:
            conn.execute(
                """
                INSERT INTO demo_orders (
                    id, position_id, instrument, order_type, state, side, volume,
                    price, stop_loss, take_profit, comment, created_at, updated_at
                ) VALUES (?, ?, ?, 'sltp', 'placed', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sltp_order_id,
                    pos_id,
                    req.instrument or quote.instrument,
                    req.side,
                    fmt_lot(vol),
                    fill_str,
                    sl_str,
                    tp_str,
                    req.comment,
                    now_iso,
                    now_iso,
                ),
            )

        conn.execute(
            """
            INSERT INTO demo_deals (
                id, position_id, order_id, kind, instrument, side, volume,
                entry_price, exit_price, spread_points, spread_usd, commission, swap,
                net_pnl, balance_delta, reason, timestamp
            ) VALUES (?, ?, ?, 'open', ?, ?, ?, ?, NULL, ?, ?, ?, '0.00', ?, ?, ?, ?)
            """,
            (
                deal_id,
                pos_id,
                sltp_order_id,
                req.instrument or quote.instrument,
                req.side,
                fmt_lot(vol),
                fill_str,
                fmt_money(quote.spread_points),
                fmt_price(quote.spread_usd, quote.point_digits),
                fmt_ledger_money(open_comm),
                fmt_ledger_money(-open_comm),
                fmt_ledger_money(-open_comm),
                req.comment or "market_open",
                now_iso,
            ),
        )
        self._store._append_audit_in_tx(
            conn,
            "demo.position.opened",
            {
                "positionId": pos_id,
                "side": req.side,
                "volume": fmt_lot(vol),
                "fillPrice": fill_str,
                "stopLoss": sl_str,
                "takeProfit": tp_str,
                "commission": fmt_ledger_money(open_comm),
            },
        )
        return pos_id, sltp_order_id

    async def open_position(
        self,
        req: TradingOpenPositionRequest,
        quote: TickSnapshot,
        client_request_id: str,
        *,
        expected_revision: int | None = None,
        requested_price: str | None = None,
    ) -> TradingOperationAck:
        op_id = f"sim-op-{uuid.uuid4().hex[:12]}"
        new_inst = str(req.instrument or quote.instrument)
        if requested_price is not None and req.deviation_points is not None:
            prof_row = self.get_demo_profile_row()
            if (
                str(prof_row["account_type"]) == "pro"
                and is_requote_execution_symbol("pro", new_inst)
            ):
                fill_price = quote.ask if req.side == "buy" else quote.bid
                req_px = parse_decimal(requested_price, name="requested_price")
                if price_to_points(abs(fill_price - req_px), quote.point_digits) > (
                    req.deviation_points
                ):
                    return TradingOperationAck(
                        operationId=op_id,
                        clientRequestId=client_request_id,
                        status="rejected",
                        mode="real",
                        reasonCode="REQUOTE",
                        message="REQUOTE: harga berubah melebihi deviation pada akun Pro",
                    )
        with self._store.transaction() as conn:
            pos_id, sltp_order_id = self._open_position_in_tx(
                conn, req=req, quote=quote, expected_revision=expected_revision
            )
        return TradingOperationAck(
            operationId=op_id,
            clientRequestId=client_request_id,
            status="confirmed",
            mode="real",
            positionId=pos_id,
            orderId=sltp_order_id,
        )

    def _close_position_in_tx(
        self,
        conn: Any,
        *,
        pos: dict[str, Any],
        close_vol: Decimal,
        exit_price: Decimal,
        point_digits: int,
        spread_points: Decimal,
        kind: str,
        reason: str,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        profile = dict(conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone())
        rev = int(profile["revision"]) if expected_revision is None else expected_revision
        pos_inst = str(pos.get("instrument") or self._store.get_instrument())
        pos_profile = get_instrument_profile(pos_inst)
        active_inst = self._store.get_instrument()
        if normalize_instrument(pos_inst) != normalize_instrument(active_inst):
            contract_size = pos_profile.effective_contract_size(str(profile["account_type"]))
        else:
            contract_size = parse_decimal(profile["contract_size"])
        quantum = _ledger_quantum(parse_decimal(profile["account_units_per_usd"]))
        cur_vol = parse_decimal(pos["volume"])
        if close_vol <= ZERO or close_vol > cur_vol:
            raise ValueError(f"Invalid close volume {close_vol} for open volume {cur_vol}")
        if close_vol < cur_vol:
            min_lot = pos_profile.volume_min
            step_lot = pos_profile.volume_step
            rem_check = cur_vol - close_vol
            if (
                close_vol < min_lot
                or (close_vol % step_lot) != ZERO
                or rem_check < min_lot
                or (rem_check % step_lot) != ZERO
            ):
                raise ValueError(
                    f"Partial close volume ({close_vol}) must be >= {min_lot} lot in "
                    f"{step_lot} increments and leave >= {min_lot} lot remaining (open={cur_vol})"
                )

        open_p = parse_decimal(pos["open_price"])
        if pos["side"] == "buy":
            gross_pnl = _quant_money(close_vol * (exit_price - open_p) * contract_size, quantum)
        else:
            gross_pnl = _quant_money(close_vol * (open_p - exit_price) * contract_size, quantum)

        close_comm = _quant_money(
            close_vol * self._commission_side_for(profile, pos_inst), quantum
        )
        net_delta = _quant_money(gross_pnl - close_comm, quantum)
        new_balance = parse_decimal(profile["balance"]) + net_delta

        self.bump_demo_balance_optimistic(
            conn, expected_revision=rev, new_balance=new_balance
        )

        now_iso = utc_now().isoformat()
        remaining = (cur_vol - close_vol).quantize(Decimal("0.01"))
        orig_swap = parse_decimal(pos["swap"])
        orig_comm = parse_decimal(pos["commission"])
        if remaining == ZERO:
            deal_swap = orig_swap
            conn.execute(
                "UPDATE demo_positions SET volume = '0.00', state = 'closed', closed_at = ? "
                "WHERE id = ?",
                (now_iso, pos["id"]),
            )
            if pos["sltp_order_id"]:
                conn.execute(
                    "UPDATE demo_orders SET state = ?, updated_at = ? WHERE id = ?",
                    (
                        "filled" if kind in ("sl", "tp") else "cancelled",
                        now_iso,
                        pos["sltp_order_id"],
                    ),
                )
        else:
            ratio = close_vol / cur_vol
            deal_swap = _quant_money(orig_swap * ratio, quantum)
            rem_swap = _quant_money(orig_swap - deal_swap, quantum)
            rem_comm = orig_comm - _quant_money(orig_comm * ratio, quantum)
            conn.execute(
                "UPDATE demo_positions SET volume = ?, swap = ?, commission = ? WHERE id = ?",
                (
                    fmt_lot(remaining),
                    fmt_ledger_money(rem_swap),
                    fmt_ledger_money(rem_comm),
                    pos["id"],
                ),
            )
            if pos["sltp_order_id"]:
                conn.execute(
                    "UPDATE demo_orders SET volume = ?, updated_at = ? WHERE id = ?",
                    (fmt_lot(remaining), now_iso, pos["sltp_order_id"]),
                )

        deal_id = f"sim-deal-{uuid.uuid4().hex[:12]}"
        exit_str = fmt_price(exit_price, point_digits)
        conn.execute(
            """
            INSERT INTO demo_deals (
                id, position_id, order_id, kind, instrument, side, volume,
                entry_price, exit_price, spread_points, spread_usd, commission, swap,
                net_pnl, balance_delta, reason, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                deal_id,
                pos["id"],
                pos["sltp_order_id"],
                kind,
                pos["instrument"],
                pos["side"],
                fmt_lot(close_vol),
                pos["open_price"],
                exit_str,
                fmt_money(spread_points),
                fmt_price(spread_points.scaleb(-point_digits), point_digits),
                fmt_ledger_money(close_comm),
                fmt_ledger_money(deal_swap),
                fmt_ledger_money(net_delta),
                fmt_ledger_money(net_delta),
                reason,
                now_iso,
            ),
        )
        self._store._append_audit_in_tx(
            conn,
            f"demo.position.{kind}",
            {
                "positionId": pos["id"],
                "volume": fmt_lot(close_vol),
                "exitPrice": exit_str,
                "grossPnl": fmt_ledger_money(gross_pnl),
                "commission": fmt_ledger_money(close_comm),
                "netDelta": fmt_ledger_money(net_delta),
                "reason": reason,
            },
        )
        return {
            "deal_id": deal_id,
            "net_delta": net_delta,
            "remaining": remaining,
            "new_balance": new_balance,
        }

    async def close_position(
        self,
        position_id: str,
        volume: Decimal | None,
        quote: TickSnapshot | None,
        client_request_id: str,
        *,
        expected_revision: int | None = None,
        kind: str = "close",
        reason: str = "manual_close",
    ) -> TradingOperationAck:
        if quote is None:
            raise ValueError("Live quote is required to close the position")
        op_id = f"sim-op-{uuid.uuid4().hex[:12]}"
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM demo_positions WHERE id = ? AND state = 'open'",
                (position_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Open demo position not found: {position_id}")
            pos = dict(row)
            pos_quote = self._quote_for(str(pos["instrument"]), quote)
            if pos_quote is None:
                raise ValueError(
                    f"Kuotasi live {normalize_instrument(str(pos['instrument']))} tidak "
                    f"tersedia untuk menutup posisi {position_id} (kuotasi yang diberikan "
                    f"milik {quote.instrument})."
                )
            close_vol = parse_decimal(pos["volume"]) if volume is None else volume
            exit_price = pos_quote.bid if pos["side"] == "buy" else pos_quote.ask
            self._close_position_in_tx(
                conn,
                pos=pos,
                close_vol=close_vol,
                exit_price=exit_price,
                point_digits=pos_quote.point_digits,
                spread_points=pos_quote.spread_points,
                kind=kind,
                reason=reason,
                expected_revision=expected_revision,
            )
        return TradingOperationAck(
            operationId=op_id,
            clientRequestId=client_request_id,
            status="confirmed",
            mode="real",
            positionId=position_id,
        )

    @staticmethod
    def _order_from_row(r: db.Row) -> TradingOrder:
        return TradingOrder(
            id=r["id"],
            mode="real",
            positionId=r["position_id"],
            instrument=r["instrument"],
            orderType=r["order_type"],
            state=r["state"],
            side=r["side"],
            volume=r["volume"],
            price=r["price"],
            stopLoss=r["stop_loss"],
            takeProfit=r["take_profit"],
            comment=r["comment"],
            createdAt=r["created_at"],
            updatedAt=r["updated_at"],
        )

    async def list_orders(self) -> list[TradingOrder]:
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM demo_orders WHERE state IN ('pending_new', 'placed') "
                "ORDER BY created_at DESC"
            ).fetchall()
        return [self._order_from_row(r) for r in rows]

    async def place_order(
        self,
        req: TradingPlaceOrderRequest,
        quote: TickSnapshot,
        client_request_id: str,
    ) -> TradingOperationAck:
        now_iso = utc_now().isoformat()
        order_id = f"sim-ord-{uuid.uuid4().hex[:12]}"
        op_id = f"sim-op-{uuid.uuid4().hex[:12]}"

        with self._store.transaction() as conn:
            if req.order_type == "sltp":
                if not req.position_id:
                    raise ValueError("positionId is required for sltp order")
                pos = conn.execute(
                    "SELECT * FROM demo_positions WHERE id = ? AND state = 'open'",
                    (req.position_id,),
                ).fetchone()
                if pos is None:
                    raise KeyError(f"Open demo position not found: {req.position_id}")
                pos_inst = str(pos["instrument"] or quote.instrument)
                order_digits = (
                    quote.point_digits
                    if normalize_instrument(pos_inst) == normalize_instrument(quote.instrument)
                    else get_instrument_profile(pos_inst).point_digits
                )
                sl_str = (
                    fmt_price(parse_decimal(req.stop_loss, name="stopLoss"), order_digits)
                    if req.stop_loss is not None
                    else None
                )
                tp_str = (
                    fmt_price(parse_decimal(req.take_profit, name="takeProfit"), order_digits)
                    if req.take_profit is not None
                    else None
                )
                conn.execute(
                    "UPDATE demo_orders SET state = 'cancelled', updated_at = ? "
                    "WHERE position_id = ? AND order_type = 'sltp' "
                    "AND state IN ('pending_new', 'placed')",
                    (now_iso, pos["id"]),
                )
                conn.execute(
                    "INSERT INTO demo_orders (id, position_id, instrument, order_type, state, "
                    "side, volume, price, stop_loss, take_profit, comment, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'sltp', 'placed', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        order_id,
                        pos["id"],
                        pos["instrument"],
                        pos["side"],
                        pos["volume"],
                        pos["open_price"],
                        sl_str,
                        tp_str,
                        req.comment,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE demo_positions SET stop_loss = ?, take_profit = ?, sltp_order_id = ? "
                    "WHERE id = ?",
                    (sl_str, tp_str, order_id, pos["id"]),
                )
            else:
                if not req.side or not req.volume or not req.price:
                    raise ValueError("Pending limit/stop order requires side, volume, and price")
                vol = parse_decimal(req.volume, name="volume")
                price = parse_decimal(req.price, name="price")
                if vol <= ZERO or price <= ZERO:
                    raise ValueError("volume and price must be positive")
                ord_inst = str(req.instrument or quote.instrument)
                order_digits = (
                    quote.point_digits
                    if normalize_instrument(ord_inst) == normalize_instrument(quote.instrument)
                    else get_instrument_profile(ord_inst).point_digits
                )
                sl_str = (
                    fmt_price(parse_decimal(req.stop_loss, name="stopLoss"), order_digits)
                    if req.stop_loss is not None
                    else None
                )
                tp_str = (
                    fmt_price(parse_decimal(req.take_profit, name="takeProfit"), order_digits)
                    if req.take_profit is not None
                    else None
                )
                conn.execute(
                    "INSERT INTO demo_orders (id, position_id, instrument, order_type, state, "
                    "side, volume, price, stop_loss, take_profit, comment, created_at, updated_at) "
                    "VALUES (?, NULL, ?, ?, 'placed', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        order_id,
                        ord_inst,
                        req.order_type,
                        req.side,
                        fmt_lot(vol),
                        fmt_price(price, order_digits),
                        sl_str,
                        tp_str,
                        req.comment,
                        now_iso,
                        now_iso,
                    ),
                )
            self._store._append_audit_in_tx(
                conn,
                "demo.order.placed",
                {"orderId": order_id, "orderType": req.order_type, "positionId": req.position_id},
            )
        return TradingOperationAck(
            operationId=op_id,
            clientRequestId=client_request_id,
            status="confirmed",
            mode="real",
            positionId=req.position_id,
            orderId=order_id,
        )

    async def modify_order(
        self,
        order_id: str,
        req: TradingModifyOrderRequest,
        client_request_id: str,
    ) -> TradingOperationAck:
        now_iso = utc_now().isoformat()
        op_id = f"sim-op-{uuid.uuid4().hex[:12]}"
        fields_set = req.model_fields_set

        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM demo_orders WHERE id = ? AND state IN ('pending_new', 'placed')",
                (order_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Active demo order not found: {order_id}")
            order = dict(row)

            latest_tick = self._market_data.latest_tick
            order_inst = str(order.get("instrument") or self._active_instrument())
            digits = (
                latest_tick.point_digits
                if latest_tick is not None
                and normalize_instrument(latest_tick.instrument)
                == normalize_instrument(order_inst)
                else get_instrument_profile(
                    order.get("instrument") or self._active_instrument()
                ).point_digits
            )
            new_price = order["price"]
            new_sl = order["stop_loss"]
            new_tp = order["take_profit"]
            if "price" in fields_set:
                new_price = (
                    fmt_price(parse_decimal(req.price, name="price"), digits) if req.price else None
                )
            if "stop_loss" in fields_set:
                new_sl = (
                    fmt_price(parse_decimal(req.stop_loss, name="stopLoss"), digits)
                    if req.stop_loss is not None
                    else None
                )
            if "take_profit" in fields_set:
                new_tp = (
                    fmt_price(parse_decimal(req.take_profit, name="takeProfit"), digits)
                    if req.take_profit is not None
                    else None
                )

            conn.execute(
                "UPDATE demo_orders SET price = ?, stop_loss = ?, take_profit = ?, updated_at = ? "
                "WHERE id = ?",
                (new_price, new_sl, new_tp, now_iso, order_id),
            )
            if order["order_type"] == "sltp" and order["position_id"]:
                conn.execute(
                    "UPDATE demo_positions SET stop_loss = ?, take_profit = ? WHERE id = ?",
                    (new_sl, new_tp, order["position_id"]),
                )
            self._store._append_audit_in_tx(
                conn,
                "demo.order.modified",
                {"orderId": order_id, "price": new_price, "stopLoss": new_sl, "takeProfit": new_tp},
            )
        return TradingOperationAck(
            operationId=op_id,
            clientRequestId=client_request_id,
            status="confirmed",
            mode="real",
            orderId=order_id,
        )

    async def cancel_order(
        self,
        order_id: str,
        client_request_id: str,
    ) -> TradingOperationAck:
        now_iso = utc_now().isoformat()
        op_id = f"sim-op-{uuid.uuid4().hex[:12]}"
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM demo_orders WHERE id = ? AND state IN ('pending_new', 'placed')",
                (order_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Active demo order not found: {order_id}")
            order = dict(row)
            conn.execute(
                "UPDATE demo_orders SET state = 'cancelled', updated_at = ? WHERE id = ?",
                (now_iso, order_id),
            )
            if order["order_type"] == "sltp" and order["position_id"]:
                conn.execute(
                    "UPDATE demo_positions SET stop_loss = NULL, take_profit = NULL, "
                    "sltp_order_id = NULL WHERE id = ?",
                    (order["position_id"],),
                )
            self._store._append_audit_in_tx(conn, "demo.order.cancelled", {"orderId": order_id})
        return TradingOperationAck(
            operationId=op_id,
            clientRequestId=client_request_id,
            status="confirmed",
            mode="real",
            orderId=order_id,
        )

    async def list_history(
        self,
        limit: int = 50,
        cursor: str | None = None,
        kind: str = "all",
    ) -> TradingHistoryResponse:
        offset = int(cursor) if cursor and cursor.isdigit() else 0
        with self._store.connect() as conn:
            rate = parse_decimal(
                conn.execute(
                    "SELECT account_units_per_usd FROM demo_profile WHERE id = 1"
                ).fetchone()[0]
            )
            if kind and kind != "all":
                rows = conn.execute(
                    "SELECT * FROM demo_deals WHERE kind = ? ORDER BY rowid DESC LIMIT ? OFFSET ?",
                    (kind, limit + 1, offset),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM demo_deals ORDER BY rowid DESC LIMIT ? OFFSET ?",
                    (limit + 1, offset),
                ).fetchall()
        has_more = len(rows) > limit
        sliced = rows[:limit]
        items = [
            TradingHistoryItem(
                id=r["id"],
                mode="real",
                kind=r["kind"],
                positionId=r["position_id"],
                orderId=r["order_id"],
                instrument=r["instrument"],
                side=r["side"] if r["kind"] == "open" else opposite_side(r["side"]),
                volume=r["volume"],
                entryPrice=r["entry_price"],
                exitPrice=r["exit_price"],
                spreadPoints=r["spread_points"],
                spreadUsd=r["spread_usd"],
                commission=fmt_money(parse_decimal(r["commission"]) * rate),
                swap=fmt_money(parse_decimal(r["swap"]) * rate),
                netPnl=fmt_money(parse_decimal(r["net_pnl"]) * rate),
                reason=r["reason"],
                timestamp=r["timestamp"],
            )
            for r in sliced
        ]
        hints = self.history_hint_provider() if self.history_hint_provider is not None else None
        # Demo close deals already carry the position side.
        items = annotate_history(items, close_side_is_position_side=False, hints=hints)
        return TradingHistoryResponse(
            mode="real",
            items=items,
            nextCursor=str(offset + limit) if has_more else None,
        )

    # -- Live-Tick Engine: Pending Fills, SL/TP Triggers, & Stop-Out ---------

    async def on_tick(
        self,
        tick: TickSnapshot,
        *,
        validate_pending: Callable[[TradingOrder], str | None] | None = None,
    ) -> list[dict[str, Any]]:
        """Process one live Bid/Ask tick: trigger pending orders, SL/TP, and Stop-Out."""
        events: list[dict[str, Any]] = []
        tick_canon = normalize_instrument(tick.instrument)

        def _same_instrument(raw: Any) -> bool:
            # A tick only ever drives orders/positions of its own instrument: an XAUUSD bid must
            # never trigger a BTCUSD SL (multi-instrument Python bots share this book).
            return normalize_instrument(str(raw or self._active_instrument())) == tick_canon

        # 1. Atomically trigger eligible pending limit/stop orders inside a single transaction
        with self._store.transaction() as conn:
            pending_rows = conn.execute(
                "SELECT * FROM demo_orders WHERE state IN ('pending_new', 'placed') "
                "AND order_type IN ('limit', 'stop') ORDER BY created_at ASC"
            ).fetchall()
            for ord_row in pending_rows:
                ord_id = str(ord_row["id"])
                otype = str(ord_row["order_type"])
                side = str(ord_row["side"] or "")
                price_raw = ord_row["price"]
                if not price_raw or side not in ("buy", "sell"):
                    continue
                if not _same_instrument(ord_row["instrument"]):
                    continue
                if validate_pending is not None:
                    cancel_reason = validate_pending(self._order_from_row(ord_row))
                    if cancel_reason is not None:
                        now_iso = utc_now().isoformat()
                        conn.execute(
                            "UPDATE demo_orders SET state = 'cancelled', updated_at = ? "
                            "WHERE id = ? AND state IN ('pending_new', 'placed')",
                            (now_iso, ord_id),
                        )
                        self._store._append_audit_in_tx(
                            conn, "demo.order.cancelled",
                            {"orderId": ord_id, "reason": cancel_reason},
                        )
                        events.append(
                            {
                                "event": "pending_cancelled",
                                "orderId": ord_id,
                                "reason": cancel_reason,
                                "timestamp": now_iso,
                                "instrument": ord_row["instrument"],
                                "side": side,
                                "price": price_raw,
                            }
                        )
                        continue

                target = parse_decimal(price_raw)
                triggered = (
                    (otype == "limit" and side == "buy" and tick.ask <= target)
                    or (otype == "stop" and side == "buy" and tick.ask >= target)
                    or (otype == "limit" and side == "sell" and tick.bid >= target)
                    or (otype == "stop" and side == "sell" and tick.bid <= target)
                )
                if not triggered:
                    continue

                now_iso = utc_now().isoformat()
                raw_sl = ord_row["stop_loss"]
                fill_price = tick.ask if side == "buy" else tick.bid
                reject_reason: str | None = None
                if not raw_sl or parse_decimal(raw_sl) <= ZERO:
                    reject_reason = "STOP_LOSS_REQUIRED"
                else:
                    sl_dec = parse_decimal(raw_sl)
                    if (side == "buy" and tick.bid <= sl_dec) or (
                        side == "sell" and tick.ask >= sl_dec
                    ):
                        reject_reason = "INVALID_STOP_LOSS_ON_FILL"
                    else:
                        lim = self._store.get_risk_limits()
                        profile_row = dict(
                            conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone()
                        )
                        open_rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT * FROM demo_positions WHERE state = 'open' "
                                "ORDER BY opened_at"
                            ).fetchall()
                        ]
                        if len(open_rows) >= lim.max_open_positions:
                            reject_reason = (
                                f"MAX_OPEN_POSITIONS_REACHED:{len(open_rows)}>="
                                f"{lim.max_open_positions}"
                            )
                        else:
                            today = wib_date_str(utc_now())
                            metrics = self._compute_metrics(
                                profile_row,
                                open_rows,
                                tick,
                                self._realized_pnl_today(conn, today),
                            )
                            net_today = metrics["realized_today"] + metrics["floating_pnl"]
                            day_loss = -net_today if net_today < ZERO else ZERO
                            max_loss = parse_decimal(lim.max_daily_loss_usd)
                            if max_loss > ZERO and day_loss >= max_loss:
                                reject_reason = (
                                    f"DAILY_LOSS_LIMIT_REACHED:${day_loss:.2f}>=${max_loss:.2f}"
                                )
                            elif lim.max_risk_per_trade_usd:
                                max_trade_risk = parse_decimal(lim.max_risk_per_trade_usd)
                                ord_prof = get_instrument_profile(str(ord_row["instrument"]))
                                default_vol = fmt_lot(ord_prof.volume_min)
                                ord_vol = parse_decimal(str(ord_row["volume"] or default_vol))
                                contract_size = self._contract_size_for(
                                    profile_row, str(ord_row["instrument"])
                                )
                                fill_risk = abs(fill_price - sl_dec) * ord_vol * contract_size
                                if (
                                    max_trade_risk > ZERO
                                    and fill_risk > max_trade_risk + Decimal("0.0001")
                                ):
                                    reject_reason = (
                                        f"ENTRY_STOP_RISK_EXCEEDS_PER_TRADE_CAP:"
                                        f"${fill_risk:.2f}>${max_trade_risk:.2f}"
                                    )

                if reject_reason is not None:
                    conn.execute(
                        "UPDATE demo_orders SET state = 'rejected', updated_at = ? "
                        "WHERE id = ? AND state IN ('pending_new', 'placed')",
                        (now_iso, ord_id),
                    )
                    events.append(
                        {
                            "event": "pending_rejected",
                            "orderId": ord_id,
                            "reason": reject_reason,
                            "timestamp": now_iso,
                        }
                    )
                    continue

                ord_prof = get_instrument_profile(str(ord_row["instrument"]))
                ord_vol_str = str(ord_row["volume"] or fmt_lot(ord_prof.volume_min))
                try:
                    pos_id, _ = self._open_position_in_tx(
                        conn,
                        req=TradingOpenPositionRequest(
                            instrument=str(ord_row["instrument"]),
                            side=side,  # type: ignore[arg-type]
                            volume=ord_vol_str,
                            stopLoss=str(raw_sl),
                            takeProfit=ord_row["take_profit"],
                            comment=f"pending:{ord_id}",
                        ),
                        quote=tick,
                    )
                    conn.execute(
                        "UPDATE demo_orders SET state = 'filled', position_id = ?, updated_at = ? "
                        "WHERE id = ? AND state IN ('pending_new', 'placed')",
                        (pos_id, now_iso, ord_id),
                    )
                    events.append(
                        {
                            "event": "pending_filled",
                            "timestamp": now_iso,
                            "orderId": ord_id,
                            "positionId": pos_id,
                            "instrument": str(ord_row["instrument"]),
                            "side": side,
                            "volume": ord_vol_str,
                            "entryPrice": fmt_price(fill_price, tick.point_digits),
                            "stopLoss": str(raw_sl),
                            "takeProfit": str(ord_row["take_profit"])
                            if ord_row["take_profit"]
                            else None,
                        }
                    )
                except ValueError as exc:
                    conn.execute(
                        "UPDATE demo_orders SET state = 'rejected', updated_at = ? "
                        "WHERE id = ? AND state IN ('pending_new', 'placed')",
                        (now_iso, ord_id),
                    )
                    events.append(
                        {
                            "event": "pending_rejected",
                            "orderId": ord_id,
                            "reason": str(exc),
                            "timestamp": now_iso,
                        }
                    )

        # 2. Roll over UTC day baseline if needed, then trigger SL/TP and Stop-Out
        today = wib_date_str(utc_now())
        with self._store.transaction() as conn:
            profile_check = dict(conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone())
            open_pos = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM demo_positions WHERE state = 'open' ORDER BY opened_at"
                ).fetchall()
            ]
            if profile_check["day_start_date"] != today:
                roll_metrics = self._compute_metrics(
                    profile_check,
                    open_pos,
                    tick,
                    self._realized_pnl_today(conn, today),
                )
                self._rollover_day_if_needed(conn, profile_check, roll_metrics["equity"])

            for pos in open_pos:
                if not _same_instrument(pos["instrument"]):
                    continue
                sl = parse_decimal(pos["stop_loss"]) if pos["stop_loss"] else None
                tp = parse_decimal(pos["take_profit"]) if pos["take_profit"] else None
                side = str(pos["side"])
                check_price = tick.bid if side == "buy" else tick.ask

                hit_kind: str | None = None
                if side == "buy":
                    if sl is not None and check_price <= sl:
                        hit_kind = "sl"
                    elif tp is not None and check_price >= tp:
                        hit_kind = "tp"
                else:
                    if sl is not None and check_price >= sl:
                        hit_kind = "sl"
                    elif tp is not None and check_price <= tp:
                        hit_kind = "tp"

                if hit_kind is not None:
                    # Market fill at the crossing tick (see module docstring: gap slippage).
                    close_res = self._close_position_in_tx(
                        conn,
                        pos=pos,
                        close_vol=parse_decimal(pos["volume"]),
                        exit_price=check_price,
                        point_digits=tick.point_digits,
                        spread_points=tick.spread_points,
                        kind=hit_kind,
                        reason=f"{hit_kind}_triggered",
                    )
                    events.append(
                        {
                            "event": f"{hit_kind}_triggered",
                            "positionId": pos["id"],
                            "instrument": str(pos["instrument"]),
                            "side": side,
                            "volume": str(pos["volume"]),
                            "entryPrice": str(pos["open_price"]),
                            "exitPrice": fmt_price(check_price, tick.point_digits),
                            "commission": str(pos["commission"]),
                            "swap": str(pos["swap"]),
                            "netPnl": fmt_money(close_res["net_delta"]),
                            "tradeNetPnl": fmt_ledger_money(
                                close_res["net_delta"]
                                - parse_decimal(pos["commission"])
                                + parse_decimal(pos["swap"])
                            ),
                            "balance": fmt_money(close_res["new_balance"]),
                        }
                    )

            # 3. Stop-Out enforcement (liquidate worst loss first while <= stop_out_level_pct
            # or while equity <= 0 on a 100% hedged book where margin_level is None)
            stop_out_triggered = False
            last_instrument = self._market_data.instrument
            while True:
                profile = dict(conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone())
                remaining_pos = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM demo_positions WHERE state = 'open' ORDER BY opened_at"
                    ).fetchall()
                ]
                if not remaining_pos:
                    self._margin_call_active = False
                    break
                metrics = self._compute_metrics(profile, remaining_pos, tick, ZERO)
                stop_out_level = parse_decimal(profile["stop_out_level_pct"])
                margin_call_level = parse_decimal(profile["margin_call_level_pct"])
                margin_level = metrics["margin_level"]
                equity = metrics["equity"]
                if (
                    margin_level is not None
                    and stop_out_level < margin_level <= margin_call_level
                ):
                    if not self._margin_call_active:
                        self._margin_call_active = True
                        events.append(
                            {
                                "event": "margin_call",
                                "marginLevelPct": fmt_money(margin_level),
                                "marginCallLevelPct": profile["margin_call_level_pct"],
                                "equity": fmt_money(equity),
                            }
                        )
                elif margin_level is None or margin_level > margin_call_level:
                    self._margin_call_active = False
                if not (
                    (margin_level is not None and margin_level <= stop_out_level)
                    or (margin_level is None and equity <= ZERO)
                ):
                    break

                stop_out_triggered = True
                # Liquidate the position with the largest unrealized loss first
                worst = min(metrics["positions"], key=lambda x: x["floating_pnl"])
                pos = worst["row"]
                last_instrument = str(pos["instrument"])
                # Each position liquidates at its own instrument's quote (the one it was valued
                # at); without a quote it is valued and closed at its open price.
                exit_price = worst["current_price"]
                worst_q = worst.get("quote")
                so_digits = (
                    worst_q.point_digits
                    if worst_q is not None
                    else get_instrument_profile(last_instrument).point_digits
                )
                so_spread = worst_q.spread_points if worst_q is not None else ZERO
                margin_level_str = fmt_money(margin_level) if margin_level is not None else None
                so_reason = (
                    f"stop_out_margin_level_{margin_level_str}pct"
                    if margin_level_str is not None
                    else f"stop_out_hedged_equity_{fmt_money(equity)}"
                )
                close_res = self._close_position_in_tx(
                    conn,
                    pos=pos,
                    close_vol=parse_decimal(pos["volume"]),
                    exit_price=exit_price,
                    point_digits=so_digits,
                    spread_points=so_spread,
                    kind="stop_out",
                    reason=so_reason,
                )
                events.append(
                    {
                        "event": "stop_out",
                        "positionId": pos["id"],
                        "instrument": str(pos["instrument"]),
                        "side": str(pos["side"]),
                        "volume": str(pos["volume"]),
                        "entryPrice": str(pos["open_price"]),
                        "exitPrice": fmt_price(exit_price, so_digits),
                        "netPnl": fmt_money(close_res["net_delta"]),
                        "tradeNetPnl": fmt_ledger_money(
                            close_res["net_delta"]
                            - parse_decimal(pos["commission"])
                            + parse_decimal(pos["swap"])
                        ),
                        "balance": fmt_money(close_res["new_balance"]),
                        "marginLevelPct": margin_level_str,
                    }
                )

            # Negative Balance Protection (NBP): clamp balance to $0.00 after Stop-Out liquidation
            if stop_out_triggered:
                post_prof = dict(conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone())
                post_bal = parse_decimal(post_prof["balance"])
                rem_after = conn.execute(
                    "SELECT 1 FROM demo_positions WHERE state = 'open' LIMIT 1"
                ).fetchone()
                if rem_after is None and post_bal < ZERO:
                    nbp_delta = _quant_money(-post_bal)
                    self.bump_demo_balance_optimistic(
                        conn,
                        expected_revision=int(post_prof["revision"]),
                        new_balance=ZERO,
                    )
                    now_iso = utc_now().isoformat()
                    conn.execute(
                        """
                        INSERT INTO demo_deals (
                            id, position_id, order_id, kind, instrument, side, volume,
                            entry_price, exit_price, spread_points, spread_usd, commission, swap,
                            net_pnl, balance_delta, reason, timestamp
                        ) VALUES (
                            ?, NULL, NULL, 'balance', ?, NULL, '0.00',
                            NULL, NULL, NULL, NULL, '0.00', '0.00', ?, ?, ?, ?
                        )
                        """,
                        (
                            f"sim-nbp-{uuid.uuid4().hex[:12]}",
                            last_instrument,
                            fmt_money(nbp_delta),
                            fmt_money(nbp_delta),
                            "negative_balance_protection",
                            now_iso,
                        ),
                    )
                    self._store._append_audit_in_tx(
                        conn,
                        "demo.balance.nbp_applied",
                        {
                            "negativeBalance": fmt_money(post_bal),
                            "compensation": fmt_money(nbp_delta),
                        },
                    )
                    for ev in events:
                        if (
                            ev.get("event") == "stop_out"
                            and parse_decimal(str(ev["balance"])) < ZERO
                        ):
                            ev["balance"] = "0.00"

        return events

    def apply_daily_swap(self, *, triple_swap_day: bool = False) -> Decimal:
        """Apply daily overnight swap to open positions unless swap_free=True."""
        multiplier = Decimal("3") if triple_swap_day else Decimal("1")
        total_swap = ZERO
        now_iso = utc_now().isoformat()

        with self._store.transaction() as conn:
            profile = dict(conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone())
            if bool(profile["swap_free"]):
                return ZERO
            open_pos = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM demo_positions WHERE state = 'open' ORDER BY opened_at"
                ).fetchall()
            ]
            if not open_pos:
                return ZERO

            quantum = _ledger_quantum(parse_decimal(profile["account_units_per_usd"]))
            balance = parse_decimal(profile["balance"])
            rev = int(profile["revision"])

            for pos in open_pos:
                vol = parse_decimal(pos["volume"])
                swap_long, swap_short = self._swap_rates_for(profile, str(pos["instrument"]))
                rate = swap_long if pos["side"] == "buy" else swap_short
                fee = _quant_money(vol * rate * multiplier, quantum)
                total_swap += fee
                new_pos_swap = parse_decimal(pos["swap"]) + fee
                conn.execute(
                    "UPDATE demo_positions SET swap = ? WHERE id = ?",
                    (fmt_ledger_money(new_pos_swap), pos["id"]),
                )
                conn.execute(
                    """
                    INSERT INTO demo_deals (
                        id, position_id, order_id, kind, instrument, side, volume,
                        entry_price, exit_price, spread_points, commission, swap,
                        net_pnl, balance_delta, reason, timestamp
                    ) VALUES (
                        ?, ?, NULL, 'swap_fee', ?, ?, ?, NULL, NULL, NULL, '0.00', ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        f"sim-swap-{uuid.uuid4().hex[:12]}",
                        pos["id"],
                        pos["instrument"],
                        pos["side"],
                        pos["volume"],
                        fmt_ledger_money(fee),
                        fmt_ledger_money(fee),
                        fmt_ledger_money(fee),
                        "triple_swap" if triple_swap_day else "daily_swap",
                        now_iso,
                    ),
                )

            self.bump_demo_balance_optimistic(
                conn, expected_revision=rev, new_balance=balance + total_swap
            )
            self._store._append_audit_in_tx(
                conn,
                "demo.swap.applied",
                {"totalSwap": fmt_ledger_money(total_swap), "tripleSwapDay": triple_swap_day},
            )
        return total_swap

    # -- the rest of the Exness adapter the runtime reads -------------------------------------

    @property
    def rest(self) -> Any:
        return self._rest

    @property
    def account_type(self) -> str:
        return self.get_profile().account_type

    @property
    def account_rate(self) -> Decimal | None:
        return parse_decimal(self.get_profile().account_units_per_usd)

    def _account_currency(self) -> str:
        return str(self.get_profile().currency)

    def invalidate_cache(self) -> None:
        """Nothing is cached: every read goes to SQLite."""

    def clear_caches(self) -> None:
        self.clear_candles_cache()

    def apply_ws_event(self, event: dict[str, Any]) -> None:
        """The simulated broker sends no WebSocket events."""

    async def _get_snapshot_cached(self, *, force_refresh: bool = False) -> dict[str, Any]:
        account = await self.get_account(self._market_data.latest_tick)
        self._snapshot_cache = {"account_state": {"balance": account.balance}}
        return self._snapshot_cache


class SimRest:
    """The part of ``ExnessRestClient`` the runtime reads directly."""

    access_point = "sim"
    account_id = ""

    def __init__(self, sim: DemoSimulatorAdapter) -> None:
        self._sim = sim
        self._instrument_spec: InstrumentSpec | None = None

    @property
    def _account_settings(self) -> dict[str, Any]:
        return {"currency": self._sim._account_currency()}

    @property
    def instrument_spec(self) -> InstrumentSpec:
        sim = self._sim
        canon = normalize_instrument(sim._market_data.instrument)
        spec = self._instrument_spec
        if spec is not None and normalize_instrument(spec.instrument) == canon:
            return spec
        return dataclass_replace(
            sim_spec(canon, sim.account_type),
            contract_size=parse_decimal(sim.get_profile().contract_size),
        )

    async def resolve_instrument(self, canonical: str) -> str:
        return canonical

    async def get_instrument_conditions(self, symbol: str) -> InstrumentSpec:
        self._instrument_spec = sim_spec(symbol, self._sim.account_type)
        return self._instrument_spec

    async def get_candles(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"candles": []}

    async def aclose(self) -> None:
        return None


def sim_spec(instrument: str, account_type: str = "standard") -> InstrumentSpec:
    prof = get_instrument_profile(instrument)
    return InstrumentSpec(
        instrument=prof.symbol,
        point_digits=prof.point_digits,
        contract_size=prof.effective_contract_size(account_type),
        volume_min=prof.volume_min,
        volume_max=prof.volume_max,
        volume_step=prof.volume_step,
    )


class SimRuntime(TradingRuntime):
    """The engine with the simulated broker attached as its Exness account."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.demo = DemoSimulatorAdapter(self.store, self.market_data)
        self.demo.sync_instrument(self.active_instrument)
        self.demo.quote_lookup = self.quote_for_instrument
        self.demo.history_hint_provider = self.history_close_hints
        # Tests publish a whole price path within milliseconds: no broker rate limits here.
        self.autopilot.desk.ratchet_cooldown_seconds = 0.0
        if self.real is None:
            self.real = self.demo  # type: ignore[assignment]
            for canon in SUPPORTED_INSTRUMENTS:
                self._symbol_map[canon] = canon
                self._symbol_specs[canon] = sim_spec(canon)

    async def _on_tick(self, tick: TickSnapshot) -> None:
        if self.real is self.demo:
            self.autopilot._last_pending_reap_at = 0.0
        if self.real is self.demo and await self.demo.on_tick(tick):
            self._last_real_position_poll_at = 0.0  # a broker would push this over WebSocket
        await super()._on_tick(tick)

    async def ingest_instrument_quote(
        self, tick: TickSnapshot, *, streamed: bool = False
    ) -> list[dict[str, Any]]:
        """Returns what the broker did on this tick, so a test can look at it."""
        await super().ingest_instrument_quote(tick, streamed=streamed)
        events: list[dict[str, Any]] = []
        if self.real is self.demo and not self._is_active_instrument(tick.instrument):
            events = await self.demo.on_tick(tick)
            if events:
                await self._poll_real_positions_for_closes(tick, force_refresh=True)
        return events

    async def set_instrument(self, instrument: str) -> Any:
        status = await super().set_instrument(instrument)
        self.demo.sync_instrument(self.active_instrument)
        return status


def sim_app(settings: Settings, **kwargs: Any) -> FastAPI:
    """``create_app`` with the simulated broker attached."""
    app = create_app(settings, **kwargs)
    app.state.runtime = SimRuntime(settings)
    return app
