"""Unit tests for Hard Risk Guard, Dual Kill Switch, SQLite WAL, Hash-Chained Audit & Reconciler."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain import TickSnapshot, compute_true_breakeven
from app.ledger.audit import LedgerCorruptionError, compute_record_hash
from app.ledger.reconciler import DeltaKind, reconcile_broker_state, reconcile_demo_ledger
from app.ledger.store import TradingStore
from app.main import create_app
from app.risk.guard import (
    HardRiskGuard,
    RiskEvaluationInput,
    compute_remaining_daily_risk_budget_usd,
)
from app.risk.halt import DualKillSwitch
from app.schemas.trading import TradingAccount, TradingRiskLimits


def _fresh_tick(
    bid: str = "2650.00",
    ask: str = "2650.20",
    *,
    age_seconds: float = 0.0,
) -> TickSnapshot:
    now = datetime.now(UTC) - timedelta(seconds=age_seconds)
    return TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


def _account(
    *,
    balance: str = "1000.00",
    free_margin: str = "1000.00",
    open_positions: int = 0,
    daily_dd: str = "0.00",
    daily_profit: str = "0.00",
    leverage: int = 500,
) -> TradingAccount:
    return TradingAccount(
        mode="demo_sim",
        accountType="standard",
        currency="USD",
        leverage=leverage,
        balance=balance,
        equity=balance,
        usedMargin="0.00",
        freeMargin=free_margin,
        marginLevelPct=None,
        floatingPnl="0.00",
        realizedPnlToday="0.00",
        dailyDrawdownPct=daily_dd,
        dailyProfitPct=daily_profit,
        marginCallLevelPct="60.00",
        stopOutLevelPct="0.00",
        openPositionsCount=open_positions,
        revision=0,
        updatedAt=datetime.now(UTC),
    )


def test_sqlite_wal_mode_and_hash_chain_tamper_detection(tmp_path: Path) -> None:
    store = TradingStore(tmp_path / "trading.db", audit_jsonl_path=tmp_path / "audit.jsonl")
    assert store.get_journal_mode() == "wal"

    r1 = store.append_audit("test.event.1", {"amount": "100.00"})
    r2 = store.append_audit("test.event.2", {"amount": "200.00"})
    r3 = store.append_audit("test.event.3", {"amount": "300.00"})
    assert r1.seq == 1 and r2.seq == 2 and r3.seq == 3
    assert store.verify_audit_chain().valid is True
    assert (tmp_path / "audit.jsonl").is_file()

    # Scenario A: direct edit of row 2 payload is detected as record_hash_mismatch
    with store.transaction() as conn:
        conn.execute(
            "UPDATE audit_ledger SET payload_json = ? WHERE seq = 2",
            ('{"amount":"999999.00"}',),
        )
    res_a = store.verify_audit_chain()
    assert res_a.valid is False
    assert res_a.broken_seq == 2
    assert "record_hash_mismatch" in (res_a.reason or "")

    # Refuses to extend a corrupted chain
    with pytest.raises(LedgerCorruptionError):
        store.append_audit("test.event.4", {"x": 1})

    # Scenario B: attacker recomputes row 2's own hash -> STILL caught at row 3 via prev_hash!
    with store.transaction() as conn:
        row2 = conn.execute("SELECT * FROM audit_ledger WHERE seq = 2").fetchone()
        forged_hash = compute_record_hash(
            seq=2,
            prev_record_hash=row2["prev_record_hash"],
            event_type=row2["event_type"],
            timestamp=row2["timestamp"],
            payload={"amount": "999999.00"},
        )
        conn.execute("UPDATE audit_ledger SET record_hash = ? WHERE seq = 2", (forged_hash,))
    res_b = store.verify_audit_chain()
    assert res_b.valid is False
    assert res_b.broken_seq == 3
    assert "prev_hash_mismatch" in (res_b.reason or "")


def test_independent_reconciler_catches_balance_tampering_and_broker_ambiguity(
    tmp_path: Path,
) -> None:
    store = TradingStore(tmp_path / "trading.db")
    assert reconcile_demo_ledger(store).ok is True

    # Tamper stored balance directly in SQLite without a matching deal
    with store.transaction() as conn:
        conn.execute("UPDATE demo_profile SET balance = '5000.00' WHERE id = 1")
    report = reconcile_demo_ledger(store)
    assert report.ok is False
    assert any("balance_mismatch" in d for d in report.discrepancies)

    # Broker startup reconciliation: unresolved mid-order + unknown fill -> MUST halt
    broker_rep = reconcile_broker_state(
        unresolved_actions=[{"client_request_id": "cid-lost", "operation_id": "op-99"}],
        recorded_position_ids={"pos-1"},
        recorded_order_ids={"ord-orphan"},
        broker_snapshot={
            "positions": [{"position_id": "pos-1"}, {"position_id": "pos-unknown"}],
            "orders": [],
        },
    )
    assert broker_rep.should_halt is True
    kinds = {d.kind for d in broker_rep.deltas}
    assert DeltaKind.MID_ORDER_AMBIGUOUS in kinds
    assert DeltaKind.UNKNOWN_FILL in kinds
    assert DeltaKind.ORPHAN_ORDER in kinds


def test_hard_risk_guard_blocks_all_violation_scenarios_fail_closed(tmp_path: Path) -> None:
    store = TradingStore(tmp_path / "trading.db")
    ks = DualKillSwitch(tmp_path / "HALT", store)
    guard = HardRiskGuard(store, ks)

    limits = TradingRiskLimits(
        requireStopLoss=True,
        maxLotPerTrade="0.10",
        maxOpenPositions=2,
        maxDailyLossUsd="2.00",
        maxQuoteAgeMs=5000,
    )

    valid_req = RiskEvaluationInput(
        instrument="XAUUSD", side="buy", volume="0.05", stop_loss="2645.00", take_profit="2660.00"
    )
    ok = guard.evaluate(valid_req, account=_account(), quote=_fresh_tick(), limits=limits)
    assert ok.allowed is True
    assert ok.reasons == []

    # 1. Missing quote -> DENY
    d = guard.evaluate(valid_req, account=_account(), quote=None, limits=limits)
    assert not d.allowed and "MISSING_QUOTE" in d.reasons

    # 2. Stale quote (age 10s > 5s) -> DENY
    d = guard.evaluate(
        valid_req, account=_account(), quote=_fresh_tick(age_seconds=10), limits=limits
    )
    assert not d.allowed and any(r.startswith("STALE_QUOTE") for r in d.reasons)

    # 3. Missing Stop Loss -> DENY
    d = guard.evaluate(
        RiskEvaluationInput(instrument="XAUUSD", side="buy", volume="0.05", stop_loss=None),
        account=_account(),
        quote=_fresh_tick(),
        limits=limits,
    )
    assert not d.allowed and "STOP_LOSS_REQUIRED" in d.reasons

    # 4. Stop Loss on wrong side -> DENY (tight SL on the valid side is allowed — AI decides)
    d = guard.evaluate(
        RiskEvaluationInput(instrument="XAUUSD", side="buy", volume="0.05", stop_loss="2651.00"),
        account=_account(),
        quote=_fresh_tick(),
        limits=limits,
    )
    assert not d.allowed and any("buy_sl_must_be_below_entry" in r for r in d.reasons)

    # 5. Lot limit exceeded -> DENY
    d = guard.evaluate(
        RiskEvaluationInput(instrument="XAUUSD", side="buy", volume="0.25", stop_loss="2645.00"),
        account=_account(),
        quote=_fresh_tick(),
        limits=limits,
    )
    assert not d.allowed and any(r.startswith("LOT_LIMIT_EXCEEDED") for r in d.reasons)

    # 6. Max open positions reached -> DENY
    d = guard.evaluate(
        valid_req, account=_account(open_positions=2), quote=_fresh_tick(), limits=limits
    )
    assert not d.allowed and any(r.startswith("MAX_OPEN_POSITIONS_REACHED") for r in d.reasons)

    # 7. Daily USD loss cap reached -> DENY new entry
    acct_loss = _account().model_copy(
        update={"realized_pnl_today": "-2.10", "floating_pnl": "0.00"}
    )
    d = guard.evaluate(valid_req, account=acct_loss, quote=_fresh_tick(), limits=limits)
    assert not d.allowed and any(r.startswith("DAILY_LOSS_LIMIT_REACHED") for r in d.reasons)

    # 8. Insufficient free margin -> DENY
    d = guard.evaluate(
        valid_req, account=_account(free_margin="5.00"), quote=_fresh_tick(), limits=limits
    )
    assert not d.allowed and any(r.startswith("INSUFFICIENT_FREE_MARGIN") for r in d.reasons)

    # 9. Dual Kill Switch: corrupt/manual HALT sentinel file alone blocks orders (fail-closed)
    (tmp_path / "HALT").write_text("corrupt-not-json", encoding="utf-8")
    d = guard.evaluate(valid_req, account=_account(), quote=_fresh_tick(), limits=limits)
    assert not d.allowed and any(r.startswith("HALT_ACTIVE") for r in d.reasons)
    ks.clear()
    assert ks.is_halted() is False


def test_api_end_to_end_guarded_open_and_kill_switch_flattens_positions(tmp_path: Path) -> None:
    cfg = Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)})
    app = create_app(cfg, auto_connect_exness=False)
    rt = app.state.runtime

    with TestClient(app) as client:
        # Publish a fresh live tick directly into MarketDataGateway
        import asyncio

        asyncio.run(rt.market_data.publish_tick(_fresh_tick("2650.00", "2650.20")))

        # Blocked by Hard Risk Guard when lot exceeds default 0.01
        blocked = client.post(
            "/v1/trading/positions",
            json={"side": "buy", "volume": "0.05", "stopLoss": "2645.00"},
        )
        assert blocked.status_code == 422
        assert blocked.json()["code"] == "risk_guard_blocked"

        # Valid order accepted & confirmed in Demo Simulator ($20 micro-account default 0.01 lot)
        opened = client.post(
            "/v1/trading/positions",
            json={"side": "buy", "volume": "0.01", "stopLoss": "2648.50", "takeProfit": "2653.50"},
        )
        assert opened.status_code == 202
        assert opened.json()["status"] == "confirmed"
        assert len(client.get("/v1/trading/positions").json()["items"]) == 1

        # Trigger Kill Switch -> writes /data/HALT, sets bot OFF, closes all positions & SLTP orders
        ks_resp = client.post("/v1/trading/kill-switch", json={"reason": "emergency_test"})
        assert ks_resp.status_code == 200
        ks_body = ks_resp.json()
        assert ks_body["autopilotState"] == "OFF"
        assert ks_body["haltActive"] is True
        assert ks_body["closedPositions"] == 1
        assert (tmp_path / "HALT").exists()
        assert len(client.get("/v1/trading/positions").json()["items"]) == 0
        assert rt.store.verify_audit_chain().valid is True


def test_micro_20_defaults_and_idempotent_upgrade_migration(tmp_path: Path) -> None:
    """Verify $20 defaults (0.01 lot, max 2 pos, $2 daily loss) and user customizability."""
    fresh = TradingStore(tmp_path / "fresh.db")
    prof = fresh.get_demo_profile()
    assert prof.initial_balance == "20.00"
    assert prof.account_type == "standard"
    assert prof.leverage == 2000
    assert prof.swap_free is True

    lim = fresh.get_risk_limits()
    assert lim.max_lot_per_trade == "0.01"
    assert lim.max_open_positions == 2
    assert lim.max_daily_loss_usd == "2.00"
    assert lim.max_quote_age_ms == 5000

    # Owner can adjust lot, max positions & daily USD loss cap when capital grows.
    updated = fresh.update_risk_limits(
        lim.model_copy(
            update={
                "max_lot_per_trade": "0.05",
                "max_open_positions": 4,
                "max_daily_loss_usd": "10.00",
            }
        )
    )
    assert updated.max_lot_per_trade == "0.05"
    assert updated.max_open_positions == 4
    assert updated.max_daily_loss_usd == "10.00"

    reloaded = TradingStore(tmp_path / "fresh.db").get_risk_limits()
    assert reloaded.max_lot_per_trade == "0.05"
    assert reloaded.max_open_positions == 4
    assert reloaded.max_daily_loss_usd == "10.00"


def test_compute_true_breakeven_standard_vs_commission_accounts() -> None:
    # Standard ($0 commission): does NOT double-count spread_usd or add phantom $7/lot commission.
    # Covers swap_drag + lot-scaled slippage buffer (vol * 15.00 = $0.15 on 0.01 lot).
    be_std, buf_std = compute_true_breakeven(
        side="buy",
        open_price=Decimal("3650.20"),
        volume=Decimal("0.01"),
        spread_usd=Decimal("0.35"),
        commission_usd=Decimal("0.00"),
        account_type="standard",
    )
    assert buf_std == Decimal("0.15")
    assert be_std == Decimal("3650.35")

    # Standard 0.10 lot scales slippage buffer to $1.50 ($0.15 price offset) + swap drag.
    be_swap, buf_swap = compute_true_breakeven(
        side="sell",
        open_price=Decimal("3650.00"),
        volume=Decimal("0.10"),
        spread_usd=Decimal("0.30"),
        commission_usd=Decimal("0.00"),
        swap_usd=Decimal("-0.50"),
        account_type="standard",
    )
    assert buf_swap == Decimal("2.00")  # 0.50 swap + 1.50 slippage
    assert be_swap == Decimal("3649.80")

    # Raw Spread / Zero or non-zero commission: max(abs(comm)*2, vol*7.00) + swap + vol*15.00
    be_raw, buf_raw = compute_true_breakeven(
        side="buy",
        open_price=Decimal("3650.00"),
        volume=Decimal("0.01"),
        spread_usd=Decimal("0.10"),
        commission_usd=Decimal("0.00"),
        account_type="raw_spread",
    )
    assert buf_raw == Decimal("0.22")  # 0.07 comm + 0.15 slippage
    assert be_raw == Decimal("3650.22")

    be_comm, buf_comm = compute_true_breakeven(
        side="buy",
        open_price=Decimal("3650.00"),
        volume=Decimal("0.05"),
        spread_usd=Decimal("0.20"),
        commission_usd=Decimal("-0.18"),
        account_type="standard",
    )
    assert buf_comm == Decimal("1.11")  # max(0.36, 0.35) + 0.75 slippage
    assert be_comm == Decimal("3650.23")


def test_guard_bid_ask_sl_validation_min_floor_le_spread_margin_and_deals_index(
    tmp_path: Path,
) -> None:
    store = TradingStore(tmp_path / "trading.db")
    ks = DualKillSwitch(tmp_path / "HALT", store)
    guard = HardRiskGuard(store, ks)
    limits = TradingRiskLimits(
        requireStopLoss=True,
        maxLotPerTrade="0.10",
        maxOpenPositions=2,
        maxDailyLossUsd="10.00",
        maxQuoteAgeMs=5000,
    )

    # Verify idx_demo_deals_timestamp exists in SQLite
    with store.connect() as conn:
        idx = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_demo_deals_timestamp'"
        ).fetchone()
        assert idx is not None

    q = _fresh_tick(bid="2650.00", ask="2650.20")

    # 1. Market BUY SL == Bid or between Bid & Ask must fail for BOTH manual & ai_agent
    for src in ("manual", "ai_agent"):
        for bad_sl in ("2650.00", "2650.10"):
            d_buy = guard.evaluate(
                RiskEvaluationInput(
                    instrument="XAUUSD", side="buy", volume="0.01", stop_loss=bad_sl, source=src
                ),
                account=_account(),
                quote=q,
                limits=limits,
            )
            assert not d_buy.allowed
            assert any("buy_sl_must_be_below_bid" in r for r in d_buy.reasons)

        # Market SELL SL == Ask or between Bid & Ask must fail for BOTH manual & ai_agent
        for bad_sl in ("2650.20", "2650.10"):
            d_sell = guard.evaluate(
                RiskEvaluationInput(
                    instrument="XAUUSD", side="sell", volume="0.01", stop_loss=bad_sl, source=src
                ),
                account=_account(),
                quote=q,
                limits=limits,
            )
            assert not d_sell.allowed
            assert any("sell_sl_must_be_above_ask" in r for r in d_sell.reasons)

    # 2. stop_distance == min_sl_floor ($0.20) on AI order must be blocked via <=
    zero_spread = _fresh_tick(bid="2650.00", ask="2650.00")
    d_eq = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stop_loss="2649.80",
            source="ai_agent",
        ),
        account=_account(),
        quote=zero_spread,
        limits=limits,
    )
    assert not d_eq.allowed
    assert any("STOP_LOSS_TOO_CLOSE_TO_ENTRY" in r for r in d_eq.reasons)

    # 3. Immediate spread cost included in free margin check:
    # 0.10 lot @ 2650.20, 1:500 -> req_margin=$53.004, immediate_spread=0.10*0.20*100=$2.00
    # Free margin $54.00 > $53.004, yet $53.004 + $2.00 = $55.004 > $54.00 -> MUST DENY!
    d_margin = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD",
            side="buy",
            volume="0.10",
            stop_loss="2645.00",
            source="manual",
        ),
        account=_account(balance="54.00", free_margin="54.00", leverage=500),
        quote=q,
        limits=limits,
    )
    assert not d_margin.allowed
    assert any(r.startswith("INSUFFICIENT_FREE_MARGIN") for r in d_margin.reasons)


def test_hard_risk_guard_enforces_fibonacci_rr_for_ai_entries_only(tmp_path: Path) -> None:
    store = TradingStore(tmp_path / "trading.db")
    ks = DualKillSwitch(tmp_path / "HALT", store)
    guard = HardRiskGuard(store, ks)
    limits = TradingRiskLimits(
        requireStopLoss=True,
        maxLotPerTrade="0.10",
        maxOpenPositions=2,
        maxDailyLossUsd="10.00",
        maxQuoteAgeMs=5000,
    )
    q = _fresh_tick(bid="2650.00", ask="2650.20")

    # 1. AI sources with < 1.618 R:R MUST be blocked (risk=$2.00, reward=$2.80 -> rr=1.40 < 1.618)
    for src in ("ai_agent", "autopilot", "bot"):
        d_low = guard.evaluate(
            RiskEvaluationInput(
                instrument="XAUUSD",
                side="buy",
                volume="0.01",
                stop_loss="2648.20",
                take_profit="2653.00",
                source=src,
            ),
            account=_account(),
            quote=q,
            limits=limits,
        )
        assert not d_low.allowed
        assert any("INSUFFICIENT_RISK_REWARD_RATIO:rr=1.40<1.618" in r for r in d_low.reasons)

    # 2. SELL pending limit with < 1.618 R:R on explicit entry MUST also be blocked
    d_sell_lim = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD",
            side="sell",
            volume="0.01",
            entry_price="2652.00",
            order_type="limit",
            stop_loss="2654.00",
            take_profit="2649.00",  # reward=3.00, risk=2.00 -> rr=1.50 < 1.618
            source="autopilot",
        ),
        account=_account(),
        quote=q,
        limits=limits,
    )
    assert not d_sell_lim.allowed
    assert any("INSUFFICIENT_RISK_REWARD_RATIO:rr=1.50<1.618" in r for r in d_sell_lim.reasons)

    # 3. Exact >= 1.618 R:R passes (risk=$2.00, reward=$3.24 -> rr=1.62 >= 1.618)
    d_ok = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stop_loss="2648.20",
            take_profit="2653.44",
            source="ai_agent",
        ),
        account=_account(),
        quote=q,
        limits=limits,
    )
    assert d_ok.allowed and d_ok.reasons == []

    # 4. Omitting TP on AI entry is still allowed (runner entry)
    d_no_tp = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stop_loss="2648.20",
            take_profit=None,
            source="autopilot",
        ),
        account=_account(),
        quote=q,
        limits=limits,
    )
    assert d_no_tp.allowed

    # 5. Manual entry with < 1.618 R:R is NOT blocked
    d_manual = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stop_loss="2648.20",
            take_profit="2651.20",  # rr=0.50
            source="manual",
        ),
        account=_account(),
        quote=q,
        limits=limits,
    )
    assert d_manual.allowed and d_manual.reasons == []


def test_guard_uses_converted_idr_daily_loss_and_margin(tmp_path: Path) -> None:
    store = TradingStore(tmp_path / "trading.db")
    guard = HardRiskGuard(store, DualKillSwitch(tmp_path / "HALT", store))
    req = RiskEvaluationInput(instrument="XAUUSD", side="buy", volume="0.01", stop_loss="2640.00")
    quote = _fresh_tick()
    account = _account(free_margin="16000.00").model_copy(
        update={
            "currency": "IDR",
            "account_units_per_usd": "16000",
            "realized_pnl_today": "-32800.00",
        }
    )
    decision = guard.evaluate(req, account=account, quote=quote)
    assert any(reason.startswith("DAILY_LOSS_LIMIT_REACHED:$2.05") for reason in decision.reasons)
    assert any(reason.startswith("INSUFFICIENT_FREE_MARGIN") for reason in decision.reasons)

    missing_rate = account.model_copy(update={"account_units_per_usd": None})
    missing_rate_decision = guard.evaluate(req, account=missing_rate, quote=quote)
    assert "ACCOUNT_CURRENCY_CONVERSION_UNAVAILABLE:IDR" in missing_rate_decision.reasons


def test_remaining_daily_budget_converts_account_currency_to_usd() -> None:
    account = _account().model_copy(
        update={
            "currency": "IDR",
            "account_units_per_usd": "16000",
            "realized_pnl_today": "-16000",
            "floating_pnl": "8000",
        }
    )
    assert compute_remaining_daily_risk_budget_usd(
        account, Decimal("3"), contract_size=Decimal("100")
    ) == (Decimal("0"), Decimal("2.50"))
