"""Strategy layers, runtime variables, gold market-only rule, aggregate lot cap and receipts."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.bot.autopilot_context import build_prompts, extract_cycle_decision_meta
from app.config import Settings
from app.domain import InstrumentSpec, TickSnapshot
from app.instruments import is_gold_variant, pending_orders_allowed
from app.ledger.store import TradingStore
from app.risk.guard import HardRiskGuard, RiskEvaluationInput
from app.risk.halt import DualKillSwitch
from app.schemas.trading import (
    TradingAccount,
    TradingAutopilotConfig,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
)
from app.strategies.assembly import PLACEHOLDER_RE, strip_pending_instructions
from app.strategies.runtime_vars import (
    build_runtime_vars,
    fallback_roundtrip_commission_usd,
    resolve_profile_key,
)
from app.strategies.store import StrategyStore, StrategyVersionConflict
from tests.pg import db_url
from tests.sim_broker import sim_app


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=tmp_path,
        database_url=db_url(tmp_path),
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="http://mock-hermes.local/v1",
        hermes_api_key="test-key",
        hermes_model="hermes-agent",
    )


def _tick(bid: str, spread: str = "0.20", instrument: str = "XAUUSD", digits: int = 2):
    now = datetime.now(UTC)
    b = Decimal(bid)
    return TickSnapshot(
        instrument=instrument,
        bid=b,
        ask=b + Decimal(spread),
        point_digits=digits,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


def _account() -> TradingAccount:
    return TradingAccount(
        mode="real",
        accountType="standard",
        currency="USD",
        leverage=500,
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


# -- runtime variables ---------------------------------------------------------


def test_gold_variant_detection() -> None:
    for sym in ("XAUUSD", "XAUUSDc", "XAUUSDm", "xauusdr", "XAUUSDz", "XAUUSD.", "XAUUSD_m"):
        assert is_gold_variant(sym), sym
    for sym in ("BTCUSD", "BTCUSDm", "EURUSD", "XAGUSD", ""):
        assert not is_gold_variant(sym), sym
    assert pending_orders_allowed("BTCUSDm", True)
    assert not pending_orders_allowed("XAUUSDm", True)
    assert not pending_orders_allowed("BTCUSD", False)


def test_runtime_vars_derive_xau_defaults_from_limits(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path / "t.db"))
    limits = store.get_risk_limits(instrument="XAUUSD")
    rv = build_runtime_vars(
        instrument="XAUUSD",
        limits=limits,
        broker_symbol="XAUUSDm",
        account_type="unknown",
        currency="USD",
        live_spread=Decimal("0.20"),
    )
    vals = rv.template_values()
    assert rv.profile_key == "standard"  # m suffix
    assert vals["maxSpreadPrice"] == "0.35"
    assert vals["minRoomToTarget"] == "3.50"
    assert vals["maxChasePrice"] == "0.60"
    assert vals["allowPendingOrders"] == "false"
    assert vals["minLot"] == "0.01" and vals["lotStep"] == "0.01"
    assert vals["tickSize"] == "0.01" and vals["digits"] == "2"
    assert rv.is_gold and rv.commission_source == "fallback"
    assert vals["riskLimitsVersion"] == limits.risk_limits_version


def test_runtime_vars_commission_live_wins_over_fallback(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path / "t.db"))
    limits = store.get_risk_limits(instrument="XAUUSD")
    assert fallback_roundtrip_commission_usd("raw_spread", "XAUUSDr") == Decimal("7.0")
    assert fallback_roundtrip_commission_usd("zero", "XAUUSDz") == Decimal("11.0")
    assert fallback_roundtrip_commission_usd("zero", "UNKNOWN") == Decimal("0.1")
    fb = build_runtime_vars(instrument="XAUUSD", limits=limits, broker_symbol="XAUUSDz")
    assert fb.profile_key == "zero"
    assert fb.template_values()["roundTripCommission"] == "11.00"
    live = build_runtime_vars(
        instrument="XAUUSD",
        limits=limits,
        broker_symbol="XAUUSDz",
        live_commission_roundtrip_usd=Decimal("10.00"),
    )
    assert live.template_values()["roundTripCommission"] == "10.00"
    assert live.commission_source == "live"
    cent = build_runtime_vars(
        instrument="XAUUSD", limits=limits, broker_symbol="XAUUSDc", currency="USC"
    )
    assert cent.profile_key == "standard_cent"
    assert cent.contract_size == Decimal("1")
    assert resolve_profile_key("pro", "XAUUSDm") == "pro"


def test_strip_pending_instructions_keeps_prohibitions() -> None:
    md = (
        "- Gold: dilarang pending dan limit order.\n"
        "- Crypto cent: pending hanya jika `{{allowPendingOrders}}` = true.\n"
        "| `{{allowPendingOrders}}` | true atau false |\n"
        "- SL wajib.\n"
    )
    out = strip_pending_instructions(md)
    assert "dilarang pending" in out
    assert "Crypto cent" not in out
    assert "true atau false" in out
    assert "SL wajib" in out


# -- guard: gold rule + aggregate lot cap ---------------------------------------


def test_guard_rejects_pending_for_gold_and_disabled_instruments(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path / "t.db"))
    guard = HardRiskGuard(store, DualKillSwitch(tmp_path / "HALT", store))
    gold_lim = store.get_risk_limits(instrument="XAUUSD").model_copy(
        update={"allow_pending_orders": True}
    )
    for source in ("manual", "autopilot"):
        d = guard.evaluate(
            RiskEvaluationInput(
                instrument="XAUUSDm",
                side="buy",
                volume="0.01",
                stop_loss="3590.00",
                entry_price="3595.00",
                source=source,
                order_type="limit",
            ),
            account=_account(),
            quote=_tick("3600.00"),
            limits=gold_lim,
        )
        assert not d.allowed
        msg = next(r for r in d.reasons if r.startswith("PENDING_NOT_ALLOWED:"))
        assert "gold" in msg and "market order" in msg

    btc_spec = InstrumentSpec(instrument="BTCUSD", contract_size=Decimal("1"))
    btc_quote = _tick("95000.00", "10.00", instrument="BTCUSD")
    btc_lim = store.get_risk_limits(instrument="BTCUSD")
    req = RiskEvaluationInput(
        instrument="BTCUSD",
        side="buy",
        volume="0.01",
        stop_loss="94000.00",
        entry_price="94500.00",
        source="manual",
        order_type="limit",
    )
    off = guard.evaluate(
        req, account=_account(), quote=btc_quote, limits=btc_lim, instrument_spec=btc_spec
    )
    assert any(r.startswith("PENDING_NOT_ALLOWED:") for r in off.reasons)
    on = guard.evaluate(
        req,
        account=_account(),
        quote=btc_quote,
        limits=btc_lim.model_copy(update={"allow_pending_orders": True}),
        instrument_spec=btc_spec,
    )
    assert not any(r.startswith("PENDING_NOT_ALLOWED") for r in on.reasons)


def test_store_never_persists_pending_permission_for_gold(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path / "t.db"))
    saved = store.update_risk_limits(
        store.get_risk_limits().model_copy(update={"allow_pending_orders": True})
    )
    assert saved.allow_pending_orders is False
    assert saved.instruments["XAUUSD"].allow_pending_orders is False


@pytest.mark.asyncio
async def test_total_lot_cap_blocks_second_order_and_receipt_has_limits_version(
    tmp_path: Path,
) -> None:
    rt = sim_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"max_open_positions": 3, "max_daily_loss_usd": "20.00"}
        )
    )
    limits = rt.store.get_risk_limits()
    assert limits.max_total_lots == "0.01"  # defaults to maxLotPerTrade
    await rt.market_data.publish_tick(_tick("3500.00"))

    req = TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3497.00")
    first, ack = await rt.open_position_guarded(req, source="manual")
    assert first.allowed and ack is not None
    assert ack.risk_limits_version == limits.risk_limits_version
    receipts = [
        r for r in rt.store.list_audit_records() if r.event_type == "trading.execution_receipt"
    ]
    assert receipts and receipts[-1].payload["riskLimitsVersion"] == ack.risk_limits_version
    assert receipts[-1].payload["limitsSnapshot"]["maxTotalLots"] == "0.01"

    second, ack2 = await rt.open_position_guarded(req, source="ai_agent")
    assert ack2 is None
    assert any(r.startswith("TOTAL_LOT_LIMIT_EXCEEDED:0.02>0.01") for r in second.reasons)

    raised = rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_total_lots": "0.02"})
    )
    assert raised.revision > limits.revision
    assert raised.risk_limits_version != limits.risk_limits_version
    third, ack3 = await rt.open_position_guarded(req, source="manual")
    assert third.allowed and ack3 is not None
    assert ack3.risk_limits_version == raised.risk_limits_version


def test_pending_actions_record_limits_version(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path / "t.db"))
    lim = store.get_risk_limits()
    store.record_pending_action(
        client_request_id="cid-1",
        mode="real",
        action_type="open_position",
        instrument="XAUUSD",
        side="buy",
        volume="0.01",
        risk_limits_version=lim.risk_limits_version,
        risk_limits_snapshot={"maxLotPerTrade": "0.01"},
    )
    row = store.list_unresolved_pending_actions("real")[0]
    assert row["risk_limits_version"] == lim.risk_limits_version
    assert json.loads(row["risk_limits_snapshot"]) == {"maxLotPerTrade": "0.01"}


@pytest.mark.asyncio
async def test_api_rejects_manual_gold_limit_order(tmp_path: Path) -> None:
    rt = sim_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    await rt.market_data.publish_tick(_tick("3500.00"))
    decision, ack = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit", side="buy", volume="0.01", price="3499.00", stopLoss="3496.00"
        ),
        source="manual",
    )
    assert ack is None
    assert any(r.startswith("PENDING_NOT_ALLOWED:") for r in decision.reasons)


# -- strategy store + API -------------------------------------------------------


def test_seed_is_idempotent_and_never_overwrites_user_rows(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path / "t.db"))
    strategies = StrategyStore(store)
    general = strategies.get_active("general")
    assert general is not None and general.version == 1 and general.source == "seed"
    assert strategies.seed_from_files() == []
    user = strategies.save("general", None, "# Mine\nIsi.", expected_version=1)
    assert user.version == 2 and user.source == "user" and user.title == "Mine"
    StrategyStore(store)  # restart: re-seed must not touch the user version
    assert strategies.get_active("general").version == 2  # type: ignore[union-attr]
    with pytest.raises(StrategyVersionConflict):
        strategies.save("general", None, "x", expected_version=1)


def test_strategy_endpoints_contracts(tmp_path: Path) -> None:
    with TestClient(sim_app(_settings(tmp_path), auto_connect_exness=False)) as client:
        listing = client.get("/v1/trading/strategies").json()
        assert listing["general"]["scope"] == "general"
        assert listing["general"]["profileKey"] is None
        assert set(listing["profiles"]) == {
            "standard_cent",
            "standard",
            "pro",
            "raw_spread",
            "zero",
        }
        assert listing["proposals"] == []
        pro_v = listing["profiles"]["pro"]["version"]
        gen_v = listing["general"]["version"]

        upd = client.put(
            "/v1/trading/strategies/general",
            json={
                "markdown": "# General Baru\nMax spread {{maxSpreadPrice}}.",
                "expectedVersion": gen_v,
            },
        )
        assert upd.status_code == 200 and upd.json()["version"] == gen_v + 1
        stale = client.put(
            "/v1/trading/strategies/general",
            json={"markdown": "# Lagi", "expectedVersion": gen_v},
        )
        assert stale.status_code == 409
        after = client.get("/v1/trading/strategies").json()
        assert after["profiles"]["pro"]["version"] == pro_v  # profile untouched

        prof = client.put(
            "/v1/trading/strategies/profiles/standard",
            json={
                "markdown": "# Std\nPakai {{symbol}}.",
                "expectedVersion": after["profiles"]["standard"]["version"],
            },
        )
        assert prof.status_code == 200 and prof.json()["profileKey"] == "standard"
        assert client.get("/v1/trading/strategies").json()["general"]["version"] == gen_v + 1
        assert client.put(
            "/v1/trading/strategies/profiles/nope", json={"markdown": "x", "expectedVersion": 1}
        ).status_code == 404

        prop = client.post(
            "/v1/trading/strategies/proposals",
            json={
                "scope": "profile",
                "profileKey": "zero",
                "markdown": "# Z\nBaru",
                "rationale": "uji",
            },
        )
        assert prop.status_code == 201 and prop.json()["status"] == "pending"
        acc = client.post(f"/v1/trading/strategies/proposals/{prop.json()['id']}/accept")
        assert acc.status_code == 200
        assert acc.json()["document"]["source"] == "mcp_proposal"
        again = client.post(f"/v1/trading/strategies/proposals/{prop.json()['id']}/reject")
        assert again.status_code == 409

        imp = client.post(
            "/v1/trading/strategies/import",
            json={"scope": "profile", "profileKey": "pro", "markdown": "# Pro VPS\nIsi"},
        )
        assert imp.status_code == 201 and imp.json()["source"] == "user"

        preview = client.get("/v1/trading/strategies/preview?profileKey=standard").json()
        names = [s["name"] for s in preview["sections"]]
        assert names == [
            "General Strategy",
            "Active Account Profile Strategy",
            "Live Broker Spec & Hard Risk Guard Variables",
            "Active 24h Session Playbook",
        ]
        assert all(s["chars"] > 0 for s in preview["sections"])
        assert "Max spread 0.35." in preview["compiledPrompt"]
        assert "Pakai XAUUSD." in preview["compiledPrompt"]
        assert preview["variables"]["allowPendingOrders"] is False
        assert preview["unresolvedPlaceholders"] == []
        bad = client.get("/v1/trading/strategies/preview?profileKey=bogus")
        assert bad.status_code == 422


def test_seed_preview_for_gold_strips_pending_permissions(tmp_path: Path) -> None:
    with TestClient(sim_app(_settings(tmp_path), auto_connect_exness=False)) as client:
        body = client.get("/v1/trading/strategies/preview?profileKey=standard_cent").json()
        text = body["compiledPrompt"]
        assert "Crypto cent: pending hanya jika" not in text
        assert "dilarang pending dan limit order" in text
        assert body["unresolvedPlaceholders"] == []
        assert PLACEHOLDER_RE.search(text) is None


# -- prompt + decision JSON -----------------------------------------------------


def test_build_prompts_embeds_strategy_layers_and_decision_fields() -> None:
    cfg = TradingAutopilotConfig()
    belt = {
        "maxLotPerOrder": "0.01",
        "maxOpenPositions": 1,
        "maxDailyLossUsd": "5.00",
        "dailyLossSoFarUsd": "0.00",
        "committedOpenAndPendingRiskUsd": "0.00",
        "dailyLossRemainingUsd": "5.00",
        "maxEntryDriftUsd": "0.60",
        "allowPendingOrders": True,
    }
    sys_prompt, _ = build_prompts(
        {"instrument": "XAUUSD", "safetyBelt": belt},
        cfg,
        strategy_prompt="=== [1. General Strategy] ===\nAturan owner.",
    )
    assert "Aturan owner." in sys_prompt
    assert "Opsi A" not in sys_prompt
    assert "Hybrid Timed Pullback Limit" not in sys_prompt  # gold stays market-only
    assert '"detectedGame"' in sys_prompt and '"invalidationLevel"' in sys_prompt
    assert "spreadPrice <= $0.35" in sys_prompt
    assert "minRoomToTarget >= $3.50" in sys_prompt

    btc_sys, _ = build_prompts(
        {"instrument": "BTCUSD", "safetyBelt": {**belt, "maxEntryDriftUsd": "60.00"}}, cfg
    )
    assert "Hybrid Timed Pullback Limit" in btc_sys
    assert "Live Broker Spec & Hard Risk Guard Variables" in btc_sys


def test_decision_meta_is_tolerant() -> None:
    full = extract_cycle_decision_meta(
        '{"analysis":"x","actions":[],"detectedGame":"range fade",'
        '"chosenTactic":"market setelah sweep","invalidationLevel":"3590.5",'
        '"evidence":["a","b"]}'
    )
    assert full["missing"] == [] and full["invalidationLevel"] == 3590.5
    partial = extract_cycle_decision_meta('{"analysis":"x","actions":[]}')
    assert partial["missing"] == ["detectedGame", "chosenTactic", "invalidationLevel"]
    assert extract_cycle_decision_meta("bukan json")["detectedGame"] is None
