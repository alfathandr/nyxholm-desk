"""Unit tests for single-active multi-instrument support (XAUUSD, BTCUSD, ETHUSD, EURUSD)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.router import router as trading_router
from app.config import Settings
from app.domain import InstrumentSpec, TickSnapshot, compute_true_breakeven
from app.exness.client import ExnessRealAdapter, ExnessRestClient
from app.exness.errors import ExnessError
from app.instruments import (
    SUPPORTED_INSTRUMENTS,
    broker_symbol_variants,
    get_instrument_profile,
    is_supported_instrument,
    normalize_instrument,
)
from app.ledger.store import TradingStore
from app.risk.guard import HardRiskGuard, RiskEvaluationInput
from app.risk.halt import DualKillSwitch
from app.runtime import TradingRuntime
from app.schemas.trading import (
    TradingAccount,
    TradingCandle,
    TradingCandlesResponse,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
    TradingQuote,
    _infer_point_digits,
)
from tests.pg import db_url
from tests.sim_broker import SimRuntime


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        log_level="INFO",
        http_host="127.0.0.1",
        http_port=8091,
        data_dir=tmp_path,
        database_url=db_url(tmp_path),
        instrument="XAUUSD",
        exness_discovery_base_url="https://api.example.com",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="",
    )


def _make_app(tmp_path: Path) -> tuple[TestClient, TradingRuntime]:
    rt = SimRuntime(_settings(tmp_path))
    app = FastAPI()
    app.state.runtime = rt
    app.include_router(trading_router)
    return TestClient(app), rt


def _tick(instrument: str, bid: str, ask: str, *, digits: int) -> TickSnapshot:
    now = datetime.now(UTC)
    return TickSnapshot(
        instrument=instrument,
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=digits,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


def test_instruments_normalization_and_profiles() -> None:
    assert SUPPORTED_INSTRUMENTS[:4] == ("XAUUSD", "BTCUSD", "ETHUSD", "EURUSD")

    assert normalize_instrument("XAUUSDm") == "XAUUSD"
    assert normalize_instrument("btc/usd") == "BTCUSD"
    assert normalize_instrument("ETHUSD_r") == "ETHUSD"
    assert normalize_instrument("EURUSDc") == "EURUSD"
    assert normalize_instrument("  eur/usd  ") == "EURUSD"
    assert normalize_instrument(None) == "XAUUSD"

    assert is_supported_instrument("XAUUSD")
    assert is_supported_instrument("BTCUSDm")
    assert is_supported_instrument("ETH/USD")
    assert is_supported_instrument("eurusd")
    assert not is_supported_instrument("DOGEUSD")
    assert not is_supported_instrument("")
    assert not is_supported_instrument(None)

    xau = get_instrument_profile("XAUUSD")
    btc = get_instrument_profile("BTCUSD")
    eth = get_instrument_profile("ETHUSD")
    eur = get_instrument_profile("EURUSD")

    assert xau.point_digits == 2 and xau.contract_size == Decimal("100")
    assert xau.effective_contract_size("standard_cent") == Decimal("1")
    assert xau.commission_per_lot_side("raw_spread") == Decimal("3.5")
    assert xau.commission_per_lot_side("zero") == Decimal("5.5")
    assert btc.point_digits == 2 and btc.contract_size == Decimal("1")
    assert btc.effective_contract_size("standard_cent") == Decimal("0.01")
    assert btc.commission_per_lot_side("raw_spread") == Decimal("2")
    assert btc.commission_per_lot_side("zero") == Decimal("4.375")
    assert eth.point_digits == 2 and eth.contract_size == Decimal("1")
    assert eth.effective_contract_size("standard_cent") == Decimal("0.01")
    assert eth.volume_min == Decimal("0.10")
    assert eth.commission_per_lot_side("raw_spread") == Decimal("0.25")
    assert eth.commission_per_lot_side("zero") == Decimal("0.5")
    assert eur.point_digits == 5 and eur.contract_size == Decimal("100000")
    assert eur.effective_contract_size("standard_cent") == Decimal("1000")
    assert eur.commission_per_lot_side("raw_spread") == Decimal("3.5")
    assert eur.commission_per_lot_side("zero") == Decimal("0.05")
    assert eur.format_quote_amount(Decimal("1.08512")) == "1.08512"
    assert btc.format_quote_amount(Decimal("92500.5")) == "$92500.50"

    variants = broker_symbol_variants("BTCUSD")
    assert "BTCUSD" in variants
    assert "BTCUSDM" in variants
    assert "BTCUSDC" in variants


def test_compute_true_breakeven_multi_instrument_and_backward_compat() -> None:
    # Backward-compatible default (XAUUSD)
    be_default, buf_default = compute_true_breakeven(
        side="buy",
        open_price=Decimal("3000.00"),
        volume=Decimal("0.01"),
    )
    be_xau, buf_xau = compute_true_breakeven(
        side="buy",
        open_price=Decimal("3000.00"),
        volume=Decimal("0.01"),
        instrument="XAUUSD",
    )
    assert be_default == be_xau == Decimal("3000.15")
    assert buf_default == buf_xau

    # EURUSD 5-digit precision & 100,000 contract size
    be_eur, _ = compute_true_breakeven(
        side="buy",
        open_price=Decimal("1.08500"),
        volume=Decimal("0.01"),
        instrument="EURUSD",
    )
    assert be_eur == Decimal("1.08515")

    # BTCUSD with 15.00 adverse allowance & contract size 1
    be_btc, _ = compute_true_breakeven(
        side="sell",
        open_price=Decimal("90000.00"),
        volume=Decimal("0.01"),
        instrument="BTCUSD",
    )
    assert be_btc == Decimal("89985.00")


def test_eurusd_five_digit_quote_spread_and_infer_digits() -> None:
    assert _infer_point_digits({"bid": "3000.12", "ask": "3000.32"}) == 2
    assert _infer_point_digits({"bid": "3000.125", "ask": "3000.325"}) == 3
    assert _infer_point_digits({"bid": "1.0851", "ask": "1.0853"}) == 4
    assert _infer_point_digits({"bid": "1.08512", "ask": "1.08524"}) == 5

    now = datetime.now(UTC)
    q_from_usd = TradingQuote(
        instrument="EURUSD",
        bid="1.08512",
        ask="1.08524",
        spreadUsd="0.00012",
        sourceTimestamp=now,
        observedAt=now,
        ageMs=0,
        isStale=False,
    )
    assert q_from_usd.spread_points == "12.00"

    q_from_pts = TradingQuote(
        instrument="EURUSD",
        bid="1.08512",
        ask="1.08524",
        spreadPoints="12.00",
        sourceTimestamp=now,
        observedAt=now,
        ageMs=0,
        isStale=False,
    )
    assert q_from_pts.spread_usd == "0.00012"


def test_put_instrument_switches_persists_adapts_and_keeps_open_exposure(
    tmp_path: Path,
) -> None:
    client, rt = _make_app(tmp_path)

    # Initial status reports XAUUSD and supportedInstruments
    r0 = client.get("/v1/trading/status")
    assert r0.status_code == 200
    body0 = r0.json()
    assert body0["instrument"] == "XAUUSD"
    assert body0["supportedInstruments"] == list(SUPPORTED_INSTRUMENTS)

    # Unsupported instrument -> 400
    r_bad = client.put("/v1/trading/instrument", json={"instrument": "DOGEUSD"})
    assert r_bad.status_code == 400

    # Switch XAUUSD -> BTCUSD -> EURUSD -> ETHUSD
    for target in ("BTCUSD", "EURUSD", "ETHUSD"):
        r = client.put("/v1/trading/instrument", json={"instrument": target})
        assert r.status_code == 200
        status = r.json()
        assert status["instrument"] == target
        assert status["quote"] is None

        # Persisted in SQLite app_state
        assert rt.store.get_instrument() == target

        # Demo profile contract_size and swaps auto-adapted
        prof = get_instrument_profile(target)
        demo_prof = rt.demo.get_profile()
        assert demo_prof.contract_size == str(prof.contract_size)

        # Risk limits auto-adapted
        limits = rt.store.get_risk_limits()
        assert limits.max_spread_usd == prof.format_price(prof.default_max_spread)
        assert limits.max_entry_drift_usd == prof.format_price(prof.default_max_entry_drift)

    # Reload a fresh TradingRuntime from the same SQLite DB -> keeps ETHUSD
    reloaded = SimRuntime(_settings(tmp_path))
    assert reloaded.active_instrument == "ETHUSD"
    assert reloaded.market_data.instrument == "ETHUSD"

    # Switch to EURUSD and publish a 5-digit tick
    r_eur = client.put("/v1/trading/instrument", json={"instrument": "EURUSD"})
    assert r_eur.status_code == 200
    import asyncio

    asyncio.run(rt.market_data.publish_tick(_tick("EURUSD", "1.08510", "1.08520", digits=5)))
    assert rt.market_data.latest_tick is not None

    # Open a position without specifying instrument -> defaults to active EURUSD
    decision, ack = asyncio.run(
        rt.open_position_guarded(
            TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="1.08400"),
            source="manual",
        )
    )
    assert decision.allowed and ack is not None
    positions = asyncio.run(rt.demo.list_positions(rt.market_data.latest_tick))
    assert len(positions) == 1
    assert positions[0].instrument == "EURUSD"

    # The chart may move on while a position is open; the position stays as it is
    r_open = client.put("/v1/trading/instrument", json={"instrument": "BTCUSD"})
    assert (r_open.status_code, r_open.json()["instrument"]) == (200, "BTCUSD")
    assert client.put("/v1/trading/instrument", json={"instrument": "EURUSD"}).status_code == 200
    asyncio.run(rt.market_data.publish_tick(_tick("EURUSD", "1.08510", "1.08520", digits=5)))
    kept = asyncio.run(rt.demo.list_positions(rt.market_data.latest_tick))
    assert [(p.id, p.instrument) for p in kept] == [(positions[0].id, "EURUSD")]

    asyncio.run(
        rt.close_position_guarded(
            positions[0].id,
            quote=rt.market_data.latest_tick,
            source="manual",
        )
    )

    # Owner enables pending orders for EURUSD (non-gold); a pending order survives a switch too
    rt.store.update_risk_limits(
        rt.store.get_risk_limits(instrument="EURUSD").model_copy(
            update={"allow_pending_orders": True}
        ),
        instrument="EURUSD",
    )
    ord_decision, ord_ack = asyncio.run(
        rt.place_order_guarded(
            TradingPlaceOrderRequest(
                orderType="limit",
                side="buy",
                volume="0.01",
                price="1.08300",
                stopLoss="1.08150",
            ),
            source="manual",
        )
    )
    assert ord_decision.allowed and ord_ack is not None
    assert client.put("/v1/trading/instrument", json={"instrument": "XAUUSD"}).status_code == 200
    assert ord_ack.order_id in [o.id for o in asyncio.run(rt.demo.list_orders())]
    assert client.put("/v1/trading/instrument", json={"instrument": "EURUSD"}).status_code == 200

    # Switching to an instrument without a price clears MarketDataGateway
    asyncio.run(rt.cancel_order_guarded(ord_ack.order_id, source="manual"))
    r_ok = client.put("/v1/trading/instrument", json={"instrument": "XAUUSD"})
    assert r_ok.status_code == 200
    assert r_ok.json()["instrument"] == "XAUUSD"
    assert rt.market_data.latest_tick is None


@pytest.mark.asyncio
async def test_exness_resolve_instrument_account_type_and_clear_caches() -> None:
    pk = Ed25519PrivateKey.generate()
    available = ["EURUSDm", "XAUUSDm", "BTCUSDm", "ETHUSDm", "USDJPYm"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/instruments"):
            return httpx.Response(200, json={"instruments": available})
        return httpx.Response(404, json={"code": 4000, "error_message": "NOT_FOUND"})

    client = ExnessRestClient(
        discovery_base_url="https://api.example.com",
        api_key="test-key",
        private_key=pk,
        account_id="123456",
        transport=httpx.MockTransport(handler),
    )
    client.access_point = "https://ap.example.com"

    try:
        assert await client.resolve_instrument("BTCUSD") == "BTCUSDm"
        assert await client.resolve_instrument("ETHUSD") == "ETHUSDm"
        assert await client.resolve_instrument("EURUSD") == "EURUSDm"
        assert await client.resolve_instrument("XAUUSD") == "XAUUSDm"

        # Account type suffix detection works for non-gold symbols
        adapter = ExnessRealAdapter(client)
        client._instrument_spec = InstrumentSpec(instrument="BTCUSDm", point_digits=2)
        assert adapter._account_type("USD") == "standard"
        client._instrument_spec = InstrumentSpec(instrument="EURUSDr", point_digits=5)
        assert adapter._account_type("USD") == "raw_spread"
        client._instrument_spec = InstrumentSpec(instrument="ETHUSDz", point_digits=2)
        assert adapter._account_type("USD") == "zero"

        # clear_caches clears both candles and history caches
        adapter._candles_cache[("M5", 100)] = (
            1.0,
            1.0,
            TradingCandlesResponse(
                instrument="BTCUSDm",
                timeframe="M5",
                source="exness_rest",
                items=[
                    TradingCandle(
                        time=1700000000,
                        open="90000.00",
                        high="90100.00",
                        low="89900.00",
                        close="90050.00",
                    )
                ],
            ),
        )
        adapter._history_cache[(50, "all")] = (1.0, None)  # type: ignore[assignment]
        adapter.clear_caches()
        assert adapter._candles_cache == {}
        assert adapter._history_cache == {}

        # Missing instrument raises ExnessError
        available.remove("ETHUSDm")
        with pytest.raises(ExnessError, match="ETH/USD"):
            await client.resolve_instrument("ETHUSD")
    finally:
        await client.aclose()


def test_risk_guard_uses_instrument_profile_min_sl_floor(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path / "guard.db"))
    ks = DualKillSwitch(tmp_path / "HALT", store)
    guard = HardRiskGuard(store, ks)

    account = TradingAccount(
        mode="real",
        accountType="standard",
        currency="USD",
        accountUnitsPerUsd="1",
        contractSize="1",
        leverage=200,
        balance="1000.00",
        equity="1000.00",
        usedMargin="0.00",
        freeMargin="1000.00",
        marginLevelPct=None,
        floatingPnl="0.00",
        realizedPnlToday="0.00",
        dailyDrawdownPct="0.00",
        dailyProfitPct="0.00",
        marginCallLevelPct="60.00",
        stopOutLevelPct="0.00",
        openPositionsCount=0,
        revision=0,
        updatedAt=datetime.now(UTC),
    )

    # BTCUSD has min_sl_floor = 25.00; a $10 stop distance must be blocked for AI
    btc_quote = _tick("BTCUSD", "90000.00", "90005.00", digits=2)
    btc_spec = InstrumentSpec(
        instrument="BTCUSD",
        point_digits=2,
        contract_size=Decimal("1"),
    )
    decision = guard.evaluate(
        RiskEvaluationInput(
            instrument="BTCUSD",
            side="buy",
            volume="0.01",
            stop_loss="89995.00",  # 10.00 away from ask 90005.00 <= 25.00 floor
            source="ai_agent",
        ),
        account=account,
        quote=btc_quote,
        instrument_spec=btc_spec,
        record_audit=False,
    )
    assert not decision.allowed
    assert any("STOP_LOSS_TOO_CLOSE_TO_ENTRY" in r for r in decision.reasons)


@pytest.mark.asyncio
async def test_per_instrument_risk_limits_isolation_and_switch_persistence(
    tmp_path: Path,
) -> None:
    rt = SimRuntime(_settings(tmp_path))

    xau_limits = rt.store.get_risk_limits()
    assert xau_limits.active_instrument == "XAUUSD"
    assert Decimal(xau_limits.max_spread_price or "0") == Decimal("0.35")
    assert xau_limits.allow_pending_orders is False

    rt.store.update_risk_limits(
        xau_limits.model_copy(
            update={"max_spread_price": "0.40", "max_daily_loss_usd": "6.00"}
        )
    )

    await rt.set_instrument("BTCUSD")
    btc_limits = rt.store.get_risk_limits()
    assert btc_limits.active_instrument == "BTCUSD"
    assert Decimal(btc_limits.max_spread_price or "0") == Decimal("25.00")
    assert Decimal(btc_limits.max_entry_drift_price or "0") == Decimal("60.00")
    assert btc_limits.max_daily_loss_usd == "6.00"
    assert btc_limits.allow_pending_orders is False

    rt.store.update_risk_limits(
        btc_limits.model_copy(
            update={"max_spread_price": "18.00", "max_lot_per_trade": "0.02"}
        )
    )

    await rt.set_instrument("EURUSD")
    eur_limits = rt.store.get_risk_limits()
    assert eur_limits.active_instrument == "EURUSD"
    assert Decimal(eur_limits.max_spread_price or "0") == Decimal("0.00025")

    await rt.set_instrument("BTCUSD")
    btc_again = rt.store.get_risk_limits()
    assert Decimal(btc_again.max_spread_price or "0") == Decimal("18.00")
    assert btc_again.max_lot_per_trade == "0.02"

    await rt.set_instrument("XAUUSD")
    xau_again = rt.store.get_risk_limits()
    assert Decimal(xau_again.max_spread_price or "0") == Decimal("0.40")


def test_dual_spread_guard_btcusd_live_and_eurusd_and_spread_cost(
    tmp_path: Path,
) -> None:
    store = TradingStore(db_url(tmp_path / "spread_guard.sqlite"))
    ks = DualKillSwitch(tmp_path / "HALT_spread", store)
    guard = HardRiskGuard(store, ks)

    account = TradingAccount(
        mode="real",
        accountType="standard",
        currency="USD",
        accountUnitsPerUsd="1",
        contractSize="1",
        leverage=400,
        balance="1000.00",
        equity="1000.00",
        usedMargin="0.00",
        freeMargin="1000.00",
        marginLevelPct=None,
        floatingPnl="0.00",
        realizedPnlToday="0.00",
        dailyDrawdownPct="0.00",
        dailyProfitPct="0.00",
        marginCallLevelPct="60.00",
        stopOutLevelPct="0.00",
        openPositionsCount=0,
        revision=0,
        updatedAt=datetime.now(UTC),
    )

    # Live Exness BTCUSD snapshot: Bid 46574.05, Ask 46580.45 -> spreadPrice=6.40,
    # cost at 0.01 lot = $0.064 USD (well within maxSpreadPrice=25.00 & cost=0.25)
    btc_tick = _tick("BTCUSD", "46574.05", "46580.45", digits=2)
    btc_schema = btc_tick.to_schema(contract_size=Decimal("1"), ref_lot=Decimal("0.01"))
    assert btc_schema.spread_price == "6.40"
    assert btc_schema.spread_cost_usd == "0.064"
    assert btc_schema.spread_cost_lot == "0.01"

    btc_limits = store.get_risk_limits("BTCUSD")
    btc_spec = InstrumentSpec(instrument="BTCUSD", point_digits=2, contract_size=Decimal("1"))
    ok = guard.evaluate(
        RiskEvaluationInput(
            instrument="BTCUSD",
            side="buy",
            volume="0.01",
            stop_loss="46430.00",
            source="ai_agent",
        ),
        account=account,
        quote=btc_tick,
        instrument_spec=btc_spec,
        limits=btc_limits,
        record_audit=False,
    )
    assert ok.allowed, ok.reasons

    # Tight spread-cost cap blocks even when spreadPrice <= maxSpreadPrice
    tight_cost = btc_limits.model_copy(
        update={"max_spread_price": "30.00", "max_spread_cost_usd": "0.05"}
    )
    blocked_cost = guard.evaluate(
        RiskEvaluationInput(
            instrument="BTCUSD",
            side="buy",
            volume="0.01",
            stop_loss="46430.00",
            source="ai_agent",
        ),
        account=account,
        quote=btc_tick,
        instrument_spec=btc_spec,
        limits=tight_cost,
        record_audit=False,
    )
    assert not blocked_cost.allowed
    assert any("SPREAD_COST_TOO_HIGH" in r for r in blocked_cost.reasons)

    # EURUSD 5-decimal guard blocks 3.0 pips spread (0.00030 > 0.00025)
    eur_tick = _tick("EURUSD", "1.08500", "1.08530", digits=5)
    eur_spec = InstrumentSpec(
        instrument="EURUSD", point_digits=5, contract_size=Decimal("100000")
    )
    blocked_eur = guard.evaluate(
        RiskEvaluationInput(
            instrument="EURUSD",
            side="buy",
            volume="0.01",
            stop_loss="1.08350",
            source="ai_agent",
        ),
        account=account.model_copy(update={"contract_size": "100000"}),
        quote=eur_tick,
        instrument_spec=eur_spec,
        limits=store.get_risk_limits("EURUSD"),
        record_audit=False,
    )
    assert not blocked_eur.allowed
    assert any("SPREAD_TOO_WIDE" in r for r in blocked_eur.reasons)


@pytest.mark.asyncio
async def test_ethusd_min_lot_enforcement_and_partial_close(tmp_path: Path) -> None:
    client, rt = _make_app(tmp_path)
    await rt.set_instrument("ETHUSD")
    await rt.market_data.publish_tick(_tick("ETHUSD", "2500.00", "2502.00", digits=2))

    # 0.01 lot must be rejected because Exness Standard ETHUSD min lot is 0.10
    d_small, ack_small = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            side="buy", volume="0.01", stopLoss="2485.00", takeProfit="2530.00"
        ),
        source="manual",
    )
    assert not d_small.allowed and ack_small is None
    assert any("VOLUME_TOO_SMALL" in r for r in d_small.reasons)

    # Opening 0.10 lot succeeds; partial close of 0.05 (leaving 0.05 < 0.10) returns 422
    d_ok, ack_ok = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            side="buy", volume="0.10", stopLoss="2485.00", takeProfit="2530.00"
        ),
        source="manual",
    )
    assert d_ok.allowed and ack_ok is not None and ack_ok.position_id is not None

    resp = client.delete(f"/v1/trading/positions/{ack_ok.position_id}?volume=0.05")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_allow_pending_orders_gate_and_market_hours(tmp_path: Path) -> None:
    from app.instruments import evaluate_market_hours

    rt = SimRuntime(_settings(tmp_path))
    await rt.market_data.publish_tick(_tick("XAUUSD", "3601.00", "3601.20", digits=2))

    # Gold is market-only for the AI, even when the owner tries to enable allowPendingOrders on
    # XAUUSD. The user's own limit order passes.
    limits = rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"allow_pending_orders": True})
    )
    assert limits.allow_pending_orders is False
    for source in ("autopilot", "manual"):
        decision, ack = await rt.place_order_guarded(
            TradingPlaceOrderRequest(
                orderType="limit",
                side="buy",
                volume="0.01",
                price="3600.00",
                stopLoss="3598.00",
                takeProfit="3604.00",
            ),
            source=source,
        )
        if source == "manual":
            assert decision.allowed and ack is not None, decision.reasons
            continue
        assert not decision.allowed and ack is None
        assert any(r.startswith("PENDING_NOT_ALLOWED:") for r in decision.reasons)

    # Exness market hours evaluation across asset classes
    # 1) XAUUSD NY daily rollover break (Mon 17:30 NY = 21:30 UTC in June EDT)
    xau_break = evaluate_market_hours("XAUUSD", datetime(2026, 6, 15, 21, 30, tzinfo=UTC))
    assert not xau_break.is_open and xau_break.status == "closed_daily_break"

    # 2) EURUSD weekend close (Sat 12:00 UTC)
    eur_wknd = evaluate_market_hours("EURUSD", datetime(2026, 6, 13, 12, 0, tzinfo=UTC))
    assert not eur_wknd.is_open and eur_wknd.status == "closed_weekend"

    # 3) BTCUSD 24/7 with weekend maintenance caution (Sat 06:00 UTC in June DST)
    btc_maint = evaluate_market_hours("BTCUSD", datetime(2026, 6, 13, 6, 0, tzinfo=UTC))
    assert btc_maint.is_open and btc_maint.status == "maintenance_caution"

    # 4) HardRiskGuard enforces market hours in real mode when closed
    store = TradingStore(db_url(tmp_path / "mkt_hours.sqlite"))
    guard = HardRiskGuard(store, DualKillSwitch(tmp_path / "HALT_mkt", store))
    real_acct = TradingAccount(
        mode="real",
        accountType="standard",
        currency="USD",
        accountUnitsPerUsd="1",
        contractSize="100",
        leverage=2000,
        balance="100.00",
        equity="100.00",
        usedMargin="0.00",
        freeMargin="100.00",
        marginLevelPct=None,
        floatingPnl="0.00",
        realizedPnlToday="0.00",
        dailyDrawdownPct="0.00",
        dailyProfitPct="0.00",
        marginCallLevelPct="60.00",
        stopOutLevelPct="0.00",
        openPositionsCount=0,
        revision=0,
        updatedAt=datetime.now(UTC),
    )
    closed_decision = guard.evaluate(
        RiskEvaluationInput(
            instrument="EURUSD",
            side="buy",
            volume="0.01",
            stop_loss="1.08350",
            source="ai_agent",
        ),
        account=real_acct,
        quote=_tick("EURUSD", "1.08500", "1.08510", digits=5),
        instrument_spec=InstrumentSpec(
            instrument="EURUSD", point_digits=5, contract_size=Decimal("100000")
        ),
        limits=store.get_risk_limits("EURUSD"),
        now=datetime(2026, 6, 13, 12, 0, tzinfo=UTC),
        enforce_market_hours=True,
        record_audit=False,
    )
    assert not closed_decision.allowed
    assert any("MARKET_CLOSED" in r for r in closed_decision.reasons)
