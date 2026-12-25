"""Period-start baseline (desk_baselines) and the trading performance summary.

Portfolio growth is trading PnL (realized + floating) divided by the period start balance, so
deposits and withdrawals never show up as growth. The baseline is persisted per account and
season (season_id defaults to 1; the Reset Season flow will insert season 2, 3, ...).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.domain import fmt_money, parse_decimal, utc_now
from app.ledger.pairing import CLOSE_KINDS

if TYPE_CHECKING:
    from app.ledger.store import TradingStore
    from app.schemas.trading import TradingAccount, TradingHistoryItem

ZERO = Decimal(0)
HUNDRED = Decimal(100)
DEFAULT_SEASON_ID = 1
DEMO_ACCOUNT_KEY = "demo_sim"

SCHEMA = """
CREATE TABLE IF NOT EXISTS desk_baselines (
    account_key TEXT NOT NULL,
    season_id INTEGER NOT NULL DEFAULT 1,
    baseline_balance TEXT NOT NULL,
    baseline_timestamp TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'reconstructed',
    created_at TEXT NOT NULL,
    PRIMARY KEY (account_key, season_id)
);
"""

# History kinds that move the balance because of trading (fees included). "balance" deals are
# deposits/withdrawals/credit and never count as trading PnL.
TRADING_KINDS: frozenset[str] = frozenset(CLOSE_KINDS | {"open", "swap_fee", "commission"})


@dataclass(frozen=True)
class Baseline:
    account_key: str
    season_id: int
    balance: Decimal
    timestamp: datetime
    source: str


def ensure_schema(store: TradingStore) -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def get_baseline(
    store: TradingStore, account_key: str, season_id: int = DEFAULT_SEASON_ID
) -> Baseline | None:
    ensure_schema(store)
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM desk_baselines WHERE account_key = ? AND season_id = ?",
            (account_key, season_id),
        ).fetchone()
    if row is None:
        return None
    try:
        bal = parse_decimal(str(row["baseline_balance"]))
        ts = datetime.fromisoformat(str(row["baseline_timestamp"]).replace("Z", "+00:00"))
    except ValueError:
        return None
    if bal <= ZERO:
        return None
    return Baseline(account_key, season_id, bal, ts, str(row["source"]))


def save_baseline(
    store: TradingStore,
    *,
    account_key: str,
    balance: Decimal,
    timestamp: datetime,
    source: str,
    season_id: int = DEFAULT_SEASON_ID,
) -> Baseline:
    """Insert (or replace a non-positive) baseline row. An existing valid row is kept."""
    if balance <= ZERO:
        raise ValueError("Baseline balance must be positive")
    ensure_schema(store)
    with store.transaction() as conn:
        conn.execute(
            """
            INSERT INTO desk_baselines (
                account_key, season_id, baseline_balance, baseline_timestamp, source, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_key, season_id) DO UPDATE SET
                baseline_balance = excluded.baseline_balance,
                baseline_timestamp = excluded.baseline_timestamp,
                source = excluded.source
            WHERE CAST(desk_baselines.baseline_balance AS REAL) <= 0
            """,
            (
                account_key,
                season_id,
                fmt_money(balance),
                timestamp.isoformat(),
                source,
                utc_now().isoformat(),
            ),
        )
    saved = get_baseline(store, account_key, season_id)
    assert saved is not None
    return saved


def clear_baselines_in_tx(conn: sqlite3.Connection, account_key: str) -> None:
    """Drop every season baseline of `account_key` inside the caller's transaction."""
    conn.execute(SCHEMA)
    conn.execute("DELETE FROM desk_baselines WHERE account_key = ?", (account_key,))


def _money(raw: Any) -> Decimal:
    try:
        return parse_decimal(str(raw)) if raw not in (None, "") else ZERO
    except ValueError:
        return ZERO


def reconstruct_start_balance(
    current_balance: Decimal, deals: Sequence[TradingHistoryItem]
) -> tuple[Decimal, datetime | None]:
    """Earliest known positive balance: current balance minus every later balance change.

    Walks forward from the first deal when the pre-history balance is not positive (the first
    deals are the initial deposit), so the result is never 0.
    """
    ordered = sorted(deals, key=lambda d: d.timestamp)
    total = sum((_money(d.net_pnl) for d in ordered), ZERO)
    running = current_balance - total
    if running > ZERO:
        return running, (ordered[0].timestamp if ordered else None)
    for deal in ordered:
        running += _money(deal.net_pnl)
        if running > ZERO:
            return running, deal.timestamp
    return current_balance, None


def ensure_baseline(
    store: TradingStore,
    *,
    account_key: str,
    current_balance: Decimal,
    deals: Sequence[TradingHistoryItem],
    known_initial_balance: Decimal | None = None,
    season_id: int = DEFAULT_SEASON_ID,
) -> Baseline:
    existing = get_baseline(store, account_key, season_id)
    if existing is not None:
        return existing
    if known_initial_balance is not None and known_initial_balance > ZERO:
        first_ts = min((d.timestamp for d in deals), default=None)
        return save_baseline(
            store,
            account_key=account_key,
            season_id=season_id,
            balance=known_initial_balance,
            timestamp=first_ts or utc_now(),
            source="initial_balance",
        )
    bal, ts = reconstruct_start_balance(current_balance, deals)
    if bal <= ZERO:
        raise ValueError("No positive balance is known for this account")
    return save_baseline(
        store,
        account_key=account_key,
        season_id=season_id,
        balance=bal,
        timestamp=ts or utc_now(),
        source="reconstructed" if ts is not None else "current_balance",
    )


def build_performance_summary(
    *,
    account: TradingAccount,
    deals: Sequence[TradingHistoryItem],
    baseline: Baseline,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute the period summary since `baseline.timestamp` in account currency."""
    now = now or utc_now()
    balance = _money(account.balance)
    equity = _money(account.equity)
    floating = _money(account.floating_pnl)

    period = sorted(
        (d for d in deals if d.timestamp >= baseline.timestamp), key=lambda d: d.timestamp
    )
    deposits = ZERO
    withdrawals = ZERO
    realized = ZERO
    commission = ZERO
    swap = ZERO
    for d in period:
        net = _money(d.net_pnl)
        if d.kind == "balance":
            if net > ZERO:
                deposits += net
            else:
                withdrawals += -net
            continue
        if d.kind not in TRADING_KINDS:
            continue
        realized += net
        commission += _money(d.commission)
        swap += _money(d.swap)

    # Balance path rebuilt backwards from the live balance so the last point always matches.
    total_delta = sum((_money(d.net_pnl) for d in period), ZERO)
    running_balance = balance - total_delta
    cum_trading = ZERO
    equity_curve: list[dict[str, Any]] = [
        {
            "timestamp": baseline.timestamp.isoformat(),
            "balance": fmt_money(running_balance),
            "equity": fmt_money(running_balance),
        }
    ]
    pnl_series: list[dict[str, Any]] = [
        {"timestamp": baseline.timestamp.isoformat(), "cumulativeNetPnl": "0.00"}
    ]
    # Drawdown runs on trading equity (baseline + cumulative trading PnL), so a withdrawal
    # is never counted as a drawdown and a deposit never hides one.
    peak = baseline.balance
    max_dd = ZERO
    max_dd_pct = ZERO

    def _track(value: Decimal) -> None:
        nonlocal peak, max_dd, max_dd_pct
        if value > peak:
            peak = value
        dd = peak - value
        if dd > max_dd:
            max_dd = dd
        if peak > ZERO:
            pct = dd / peak * HUNDRED
            if pct > max_dd_pct:
                max_dd_pct = pct

    for d in period:
        net = _money(d.net_pnl)
        running_balance += net
        ts = d.timestamp.isoformat()
        equity_curve.append(
            {
                "timestamp": ts,
                "balance": fmt_money(running_balance),
                "equity": fmt_money(running_balance),
            }
        )
        if d.kind in TRADING_KINDS:
            cum_trading += net
            pnl_series.append({"timestamp": ts, "cumulativeNetPnl": fmt_money(cum_trading)})
            _track(baseline.balance + cum_trading)
    equity_curve.append(
        {
            "timestamp": now.isoformat(),
            "balance": fmt_money(balance),
            "equity": fmt_money(equity),
            "isLive": True,
        }
    )
    pnl_series.append(
        {
            "timestamp": now.isoformat(),
            "cumulativeNetPnl": fmt_money(cum_trading + floating),
            "isLive": True,
        }
    )
    _track(baseline.balance + cum_trading + floating)

    trading_pnl = realized + floating
    growth_pct = trading_pnl / baseline.balance * HUNDRED if baseline.balance > ZERO else ZERO
    return {
        "mode": account.mode,
        "currency": account.currency,
        "seasonId": baseline.season_id,
        "periodStartBalance": fmt_money(baseline.balance),
        "periodStartAt": baseline.timestamp.isoformat(),
        "baselineSource": baseline.source,
        "currentBalance": fmt_money(balance),
        "equity": fmt_money(equity),
        "deposits": fmt_money(deposits),
        "withdrawals": fmt_money(withdrawals),
        "realizedPnl": fmt_money(realized),
        "floatingPnl": fmt_money(floating),
        "commission": fmt_money(commission),
        "swap": fmt_money(swap),
        "tradingPnl": fmt_money(trading_pnl),
        "portfolioGrowthPct": fmt_money(growth_pct),
        "trueMaxDrawdownPct": fmt_money(max_dd_pct),
        "trueMaxDrawdown": fmt_money(max_dd),
        "equityCurve": equity_curve,
        "cumulativeNetPnl": pnl_series,
        "updatedAt": now.isoformat(),
    }
