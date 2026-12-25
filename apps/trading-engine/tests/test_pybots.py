"""Python bots: ownership, risk guard, strategies, config hot reload, persistence, shadow flow."""

from __future__ import annotations

import math
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.ledger.origins import ORIGIN_PYTHON_BOT, PositionOriginRegistry
from app.main import create_app
from app.pybots import indicators as ind
from app.pybots.config import (
    ConfigError,
    config_schema,
    default_config,
    effective_config,
    validate_config,
)
from app.pybots.execution import OwnershipViolation, client_order_id
from app.pybots.indicators import Bar
from app.pybots.market import Quote
from app.pybots.orchestrator import LifecycleError
from app.pybots.regime import RegimeSnapshot
from app.pybots.strategies import (
    EntrySignal,
    Skip,
    StrategyContext,
    htf_direction,
    hyper_scalper_entry,
    hyper_scalper_manage,
    management_manage,
    mm_hunter_entry,
    trend_runner_manage,
    trend_runner_pyramid,
)
from app.runtime import TradingRuntime
from app.schemas.trading import TradingPlaceOrderRequest
from app.timeutil import wib_date_str
from tests.test_execution_and_momentum_hardening import _settings, _tick

# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------


def _rt(tmp_path: Path) -> TradingRuntime:
    rt = TradingRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={
                "max_daily_loss_usd": "10.00",
                "max_open_positions": 5,
                "max_total_positions": 5,
                "max_risk_positions": 5,
                "max_total_lots": "1.00",
            }
        )
    )
    return rt


def _flat_bars(
    n: int, price: float, tf_sec: int, *, wiggle: float = 0.5, end: int | None = None
) -> list[Bar]:
    end = end or int(time.time()) // tf_sec * tf_sec - tf_sec
    out = []
    for i in range(n):
        t = end - (n - 1 - i) * tf_sec
        c = price + wiggle * math.sin(i * 0.9)
        o = price + wiggle * math.sin((i - 1) * 0.9)
        out.append(Bar(t, o, max(o, c) + 0.2, min(o, c) - 0.2, c, 100))
    return out


def _ctx(
    bot: str,
    regime: RegimeSnapshot,
    positions: list[dict[str, Any]] | None = None,
    *,
    tick_mids: list[float] | None = None,
    overrides: dict[str, Any] | None = None,
) -> StrategyContext:
    raw = default_config(bot)
    if overrides:
        raw["strategy"].update(overrides.get("strategy", {}))
        raw["filters"].update(overrides.get("filters", {}))
        raw["management"].update(overrides.get("management", {}))
    cfg = validate_config(bot, raw)
    eff = effective_config(cfg, regime.instrument, None)
    return StrategyContext(
        instrument=regime.instrument,
        cfg=eff,
        regime=regime,
        now_ts=time.time(),
        positions=positions or [],
        tick_mids=tick_mids or [],
    )


def _regime(**kw: Any) -> RegimeSnapshot:
    base: dict[str, Any] = dict(
        instrument="BTCUSD",
        at=time.time(),
        stale=False,
        marketOpen=True,
        liveFeed=True,
        quoteAgeMs=100,
        bid=100.0,
        ask=100.1,
        spreadPrice=0.1,
    )
    base.update(kw)
    return RegimeSnapshot(**base)


# ---------------------------------------------------------------------------------------------
# indicators
# ---------------------------------------------------------------------------------------------


def test_ratchet_never_moves_backwards() -> None:
    assert ind.ratchet_sl("buy", 100.0, 99.0) == 100.0
    assert ind.ratchet_sl("buy", 100.0, 101.0) == 101.0
    assert ind.ratchet_sl("sell", 100.0, 101.0) == 100.0
    assert ind.ratchet_sl("sell", 100.0, 99.0) == 99.0
    assert ind.ratchet_sl("buy", 100.0, None) == 100.0


def test_variance_ratio_separates_trend_from_mean_reversion() -> None:
    trend = [100 + i * 0.5 + 0.1 * math.sin(i) for i in range(150)]
    revert = [100 + (1 if i % 2 else -1) * 0.5 for i in range(150)]
    assert ind.variance_ratio(trend, 4) > 1.1
    assert ind.variance_ratio(revert, 4) < 0.9


def test_adx_and_tick_imbalance() -> None:
    bars = [Bar(i * 60, 100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(60)]
    assert ind.adx(bars) > 40
    imb, n = ind.signed_tick_imbalance([1, 2, 3, 4, 3])
    assert n == 5 and imb == pytest.approx((3 - 1) / 5)


# ---------------------------------------------------------------------------------------------
# strategies
# ---------------------------------------------------------------------------------------------


def _mm_bars(sweep: float, close_back: bool) -> list[Bar]:
    bars = _flat_bars(40, 100.0, 300, wiggle=0.8)
    hi, _lo = ind.swing_levels(bars + [bars[-1]], 24)
    last_t = bars[-1].t + 300
    top = hi + sweep
    close = hi - 0.3 if close_back else hi + sweep * 0.9
    bars.append(Bar(last_t, hi - 0.2, top, hi - 0.5, close, 100))
    return bars


def test_mm_hunter_valid_sweep_gives_sell() -> None:
    m5 = _mm_bars(sweep=0.5, close_back=True)
    atr5 = ind.atr(m5)
    rg = _regime(
        adxM15=18.0,
        vrM5=0.85,
        atrM5=atr5,
        vwap=99.0,
        vwapZM5=2.0,
        bars={"M5": m5},
        bid=m5[-1].c,
        ask=m5[-1].c + 0.05,
        spreadPrice=0.05,
    )
    sig = mm_hunter_entry(_ctx("mm_hunter", rg, overrides={"strategy": {"minSweepAtr": 0.05}}))
    assert isinstance(sig, EntrySignal), sig
    assert sig.side == "sell" and sig.stop_loss > m5[-1].h and sig.take_profit < sig.entry


def test_mm_hunter_rejects_breakout_and_hostile_regime() -> None:
    m5 = _mm_bars(sweep=6.0, close_back=False)
    rg = _regime(adxM15=18.0, vrM5=0.85, atrM5=ind.atr(m5), vwap=99.0, bars={"M5": m5})
    out = mm_hunter_entry(_ctx("mm_hunter", rg))
    assert isinstance(out, Skip) and out.reason == "NO_SETUP"
    rg2 = _regime(adxM15=40.0, vrM5=0.85, atrM5=1.0, bars={"M5": m5})
    out2 = mm_hunter_entry(_ctx("mm_hunter", rg2))
    assert isinstance(out2, Skip) and out2.reason == "BLOCKED_HOSTILE_REGIME"


def _scalper_regime(spread: float) -> RegimeSnapshot:
    m5 = [
        Bar(i * 300, 100 + i * 0.2, 100.3 + i * 0.2, 99.9 + i * 0.2, 100.2 + i * 0.2)
        for i in range(40)
    ]
    px = m5[-1].c
    m1 = _flat_bars(30, px, 60, wiggle=0.05)
    last = m1[-1]
    m1[-1] = Bar(last.t, px - 0.25, px + 0.02, px - 0.27, px, 10)
    return _regime(
        atrM1=ind.atr(m1), bars={"M5": m5, "M1": m1}, bid=px, ask=px + spread, spreadPrice=spread
    )


def test_hyper_scalper_spread_gate_blocks() -> None:
    mids = [100 + i * 0.01 for i in range(20)]
    rg = _scalper_regime(spread=5.0)
    out = hyper_scalper_entry(
        _ctx(
            "hyper_scalper",
            rg,
            tick_mids=mids,
            overrides={"strategy": {"maxRangeExpansionAtr": 20}},
        )
    )
    assert isinstance(out, Skip) and out.reason == "BLOCKED_SPREAD_RATIO", out


def test_hyper_scalper_time_stops_and_be_plus() -> None:
    rg = _regime(bid=100.0, ask=100.1, spreadPrice=0.1)
    old = (datetime.now(UTC) - timedelta(seconds=130)).isoformat()
    pos = {
        "side": "buy",
        "open_price": 100.0,
        "initial_sl": 99.0,
        "stop_loss": 99.0,
        "take_profit": 102.0,
        "opened_at": old,
        "sl_state": "initial",
    }
    acts = hyper_scalper_manage(_ctx("hyper_scalper", rg), pos)
    assert acts and acts[0].kind == "close" and acts[0].event_type == "TIME_STOP_EXIT"
    young = {**pos, "opened_at": datetime.now(UTC).isoformat()}
    rg2 = _regime(bid=101.4, ask=101.5, spreadPrice=0.1)
    acts2 = hyper_scalper_manage(_ctx("hyper_scalper", rg2), young)
    assert acts2 and acts2[0].kind == "modify_sl" and acts2[0].new_sl > 100.0
    ancient = {**pos, "opened_at": (datetime.now(UTC) - timedelta(seconds=400)).isoformat()}
    acts3 = hyper_scalper_manage(_ctx("hyper_scalper", rg2), ancient)
    assert acts3[0].kind == "close"


def test_trend_runner_pyramid_blocked_until_layer1_risk_free() -> None:
    m5 = _flat_bars(20, 110, 300)
    rg = _regime(bid=110.0, ask=110.1, spreadPrice=0.1, atrM5=0.5, atrM15=1.0, bars={"M5": m5})
    layer1 = {
        "id": "r1",
        "position_id": "p1",
        "side": "buy",
        "open_price": 100.0,
        "initial_sl": 98.0,
        "stop_loss": 98.0,
        "pyramid_layer": 1,
        "pyramid_group_id": "r1",
        "initial_volume": 0.02,
        "volume": 0.02,
    }
    out = trend_runner_pyramid(_ctx("trend_runner", rg, [layer1]))
    assert isinstance(out, Skip) and "SL+" in out.detail
    # layer-1 at SL+ but no pullback/continuation yet: still no pyramid
    out2 = trend_runner_pyramid(_ctx("trend_runner", rg, [{**layer1, "stop_loss": 101.0}]))
    assert isinstance(out2, Skip) and "pyramid" in out2.detail


def test_trend_runner_partial_then_ratchet() -> None:
    rg = _regime(
        bid=103.0,
        ask=103.1,
        spreadPrice=0.1,
        atrM15=1.0,
        bars={"M15": _flat_bars(40, 103, 900, wiggle=0.3)},
    )
    pos = {
        "side": "buy",
        "open_price": 100.0,
        "initial_sl": 98.0,
        "stop_loss": 98.0,
        "volume": 0.05,
        "partial_done": 0,
        "sl_state": "initial",
    }
    acts = trend_runner_manage(_ctx("trend_runner", rg), pos)
    kinds = [a.kind for a in acts]
    assert kinds == ["partial_close", "modify_sl"]
    assert acts[1].new_sl > 100.0
    # after partial: trailing candidate can only raise the SL
    later = {**pos, "partial_done": 1, "sl_state": "be_plus", "stop_loss": 100.2}
    acts2 = trend_runner_manage(_ctx("trend_runner", rg), later)
    for a in acts2:
        assert a.new_sl is None or a.new_sl > later["stop_loss"]


# ---------------------------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------------------------


def test_config_rejects_unsafe_values() -> None:
    raw = default_config("hyper_scalper")
    raw["risk"]["requireSL"] = False
    with pytest.raises(ConfigError):
        validate_config("hyper_scalper", raw)
    raw2 = default_config("hyper_scalper")
    raw2["filters"]["allowPendingOrders"] = True
    with pytest.raises(ConfigError):
        validate_config("hyper_scalper", raw2)
    raw3 = default_config("mm_hunter")
    raw3["instrumentOverrides"] = {"XAUUSD": {"unknownKnob": 1}}
    with pytest.raises(ConfigError):
        validate_config("mm_hunter", raw3)


def test_overrides_resolve_per_instrument_and_profile() -> None:
    cfg = validate_config("hyper_scalper", default_config("hyper_scalper"))
    assert effective_config(cfg, "XAUUSD", None).filters.minTpToSpreadMultiplier == 4.0
    assert effective_config(cfg, "ETHUSD", None).filters.minTpToSpreadMultiplier == 3.5
    assert effective_config(cfg, "ETHUSD", "standard_cent").filters.minTpToSpreadMultiplier == 4.5


# ---------------------------------------------------------------------------------------------
# ownership + guard (demo_sim through the real runtime path)
# ---------------------------------------------------------------------------------------------


def _signal(entry: float, side: str = "buy", bar_ts: int = 1) -> EntrySignal:
    d = 1 if side == "buy" else -1
    return EntrySignal(side, entry, entry - d * 2.0, entry + d * 4.0, "test", bar_ts)


async def _open_demo(rt: TradingRuntime, bot: str, bar_ts: int = 1) -> dict[str, Any]:
    await rt.market_data.publish_tick(_tick("3650.000"))
    quote = await rt.pybots.hub.quote("XAUUSD")
    assert quote is not None
    res = await rt.pybots.bridge.open(
        bot_id=bot,
        instrument="XAUUSD",
        signal=_signal(quote.ask, bar_ts=bar_ts),
        volume=0.01,
        mode="demo_sim",
        quote=quote,
        contract_size=100.0,
        config_revision=1,
        regime={},
    )
    assert res.ok, res.message
    [row] = [r for r in rt.pybots.store.open_positions(bot_id=bot) if r["id"] == res.row_id]
    return row


@pytest.mark.asyncio
async def test_bot_position_is_owned_and_isolated(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    row = await _open_demo(rt, "mm_hunter")
    pid = row["position_id"]
    assert rt.origins.get_origin(pid) == ORIGIN_PYTHON_BOT
    assert rt.pybots.bridge.owner_of("demo_sim", pid) == "mm_hunter"
    quote = await rt.pybots.hub.quote("XAUUSD")
    # another Python bot may not touch it
    with pytest.raises(OwnershipViolation):
        await rt.pybots.bridge.close("trend_runner", row, quote=quote, reason="x")
    with pytest.raises(OwnershipViolation):
        await rt.pybots.bridge.modify_sl("hyper_scalper", row, 3649.0, "x")
    # AI Autopilot may not touch it, even with the manual ratchet permission flipped on
    rt.origins.set_manual_ratchet_allowed(pid, True)
    ack = await rt.close_position_guarded(pid, quote=rt.market_data.latest_tick, source="autopilot")
    assert ack.status == "rejected"
    assert rt.pybots.store.open_positions(bot_id="mm_hunter")
    # the owner can manage it
    res = await rt.pybots.bridge.modify_sl("mm_hunter", row, 3649.0, "tighten")
    assert res.ok, res.message


@pytest.mark.asyncio
async def test_bot_cannot_touch_autopilot_or_manual_positions(tmp_path: Path) -> None:
    from app.schemas.trading import TradingOpenPositionRequest

    rt = _rt(tmp_path)
    await rt.market_data.publish_tick(_tick("3650.000"))
    for source in ("autopilot", "manual"):
        decision, ack = await rt.open_position_guarded(
            TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3648.000"),
            source=source,
        )
        assert decision.allowed and ack and ack.position_id, decision.reasons
        pid = ack.position_id
        owner = "ai_autopilot" if source == "autopilot" else "manual"
        assert rt.pybots.bridge.owner_of("demo_sim", pid) == owner
        with pytest.raises(OwnershipViolation):
            rt.pybots.bridge.assert_owner("mm_hunter", "demo_sim", pid, action="close_position")
        # and the runtime itself refuses a python_bot source on a non-PYTHON_BOT position
        close = await rt.close_position_guarded(
            pid, quote=rt.market_data.latest_tick, source="python_bot"
        )
        assert close.status == "rejected" and "OWNERSHIP_VIOLATION" in (close.message or "")
    audits = rt.pybots.store.audit_rows(bot_id="mm_hunter", event_type="OWNERSHIP_VIOLATION")
    assert len(audits) == 2


@pytest.mark.asyncio
async def test_xauusd_pending_order_rejected_for_python_bot(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    await rt.market_data.publish_tick(_tick("3650.000"))
    decision, ack = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            instrument="XAUUSD",
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3648.000",
            stopLoss="3646.000",
        ),
        source="python_bot",
    )
    assert not decision.allowed and ack is None
    assert any("PENDING" in r.upper() for r in decision.reasons)


@pytest.mark.asyncio
async def test_duplicate_client_order_id_is_refused(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    await _open_demo(rt, "hyper_scalper", bar_ts=42)
    quote = await rt.pybots.hub.quote("XAUUSD")
    res = await rt.pybots.bridge.open(
        bot_id="hyper_scalper",
        instrument="XAUUSD",
        signal=_signal(quote.ask, bar_ts=42),
        volume=0.01,
        mode="demo_sim",
        quote=quote,
        contract_size=100.0,
        config_revision=1,
        regime={},
    )
    assert not res.ok and res.status == "DUPLICATE"
    assert (
        client_order_id("hyper_scalper", "XAUUSD", 42, "buy", 1) == "hyper_scalper:XAUUSD:42:buy:1"
    )
    assert len(await rt.demo.list_positions(rt.market_data.latest_tick)) == 1


# ---------------------------------------------------------------------------------------------
# shadow flow, lifecycle, persistence, kill switch
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shadow_position_hits_tp_and_feeds_telemetry(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    await rt.market_data.publish_tick(_tick("3650.000"))
    eng = rt.pybots
    quote = await eng.hub.quote("XAUUSD")
    res = await eng.bridge.open(
        bot_id="trend_runner",
        instrument="XAUUSD",
        signal=_signal(quote.ask),
        volume=0.01,
        mode="shadow",
        quote=quote,
        contract_size=100.0,
        config_revision=1,
        regime={"x": 1},
    )
    assert res.ok and res.position_id.startswith("shadow-")
    assert len(await rt.demo.list_positions(rt.market_data.latest_tick)) == 0  # nothing sent
    await rt.market_data.publish_tick(_tick("3655.000"))
    q2 = await eng.hub.quote("XAUUSD")
    [row] = eng.store.open_positions(bot_id="trend_runner")
    assert eng._shadow_hit("trend_runner", row, q2)  # noqa: SLF001
    tel = eng.telemetry("trend_runner", "shadow", "24h")
    total = tel["items"][0]
    assert total["totalTrades"] == 1 and total["netPnlUsd"] > 0
    act = eng.chart_activity("XAUUSD")
    kinds = {m["kind"] for m in act["markers"]}
    assert {"entry", "exit"} <= kinds and all(m["shadow"] for m in act["markers"])


@pytest.mark.asyncio
async def test_streak_cooldown_and_reset(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    await rt.market_data.publish_tick(_tick("3650.000"))
    for i in range(3):
        quote = await eng.hub.quote("XAUUSD")
        res = await eng.bridge.open(
            bot_id="hyper_scalper",
            instrument="XAUUSD",
            signal=_signal(quote.ask, bar_ts=100 + i),
            volume=0.01,
            mode="shadow",
            quote=quote,
            contract_size=100.0,
            config_revision=1,
            regime={},
        )
        [row] = [
            r for r in eng.store.open_positions(bot_id="hyper_scalper") if r["id"] == res.row_id
        ]
        net = eng.bridge.mark_closed(row, float(row["stop_loss"]), "SL")
        eng._after_close("hyper_scalper", row, net, "SL", already_marked=True)  # noqa: SLF001
    st = eng.store.get_state("hyper_scalper")
    assert st["cooldown_until"] is not None
    eng.start_bot("hyper_scalper", "shadow", confirm_live=False, by="test")
    assert eng.summary("hyper_scalper")["status"] == "COOLDOWN"
    out = await eng.run_once("hyper_scalper", "XAUUSD")
    assert out["results"][0]["skipReason"] == "BLOCKED_COOLDOWN"
    eng.reset_cooldown("hyper_scalper", by="test", reason="ok")
    assert eng.summary("hyper_scalper")["status"] in ("SCANNING", "IN_POSITION")


def test_lifecycle_persists_and_kill_switch_stops(tmp_path: Path) -> None:
    from app.pybots.orchestrator import LifecycleError

    rt = _rt(tmp_path)
    eng = rt.pybots
    assert all(not i["enabled"] and i["executionMode"] == "shadow" for i in eng.overview()["items"])
    with pytest.raises(LifecycleError) as ei:
        eng.start_bot("mm_hunter", "live", confirm_live=False, by="t")
    assert ei.value.code == "live_confirmation_required"
    eng.start_bot("mm_hunter", "demo_sim", confirm_live=False, by="t")
    eng.start_bot("trend_runner", "shadow", confirm_live=False, by="t")
    eng.pause_bot("trend_runner", by="t")
    # "restart": a fresh runtime on the same data dir keeps the persisted state
    rt2 = TradingRuntime(_settings(tmp_path))
    s2 = {i["botId"]: i for i in rt2.pybots.overview()["items"]}
    assert s2["mm_hunter"]["enabled"] and s2["mm_hunter"]["executionMode"] == "demo_sim"
    assert s2["trend_runner"]["status"] == "PAUSED"
    assert not s2["hyper_scalper"]["enabled"]
    rt2.pybots.on_kill_switch("test")
    assert not any(i["enabled"] for i in rt2.pybots.overview()["items"])


def test_origin_table_migrates_old_check(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    db = rt.store.db_path
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE position_origins")
        conn.execute(
            "CREATE TABLE position_origins (account_key TEXT NOT NULL, position_id TEXT NOT NULL, "
            "origin TEXT NOT NULL CHECK (origin IN "
            "('AI_AUTOPILOT','MANUAL','EXTERNAL_MCP','EXTERNAL')), "
            "client_order_id TEXT, comment_tag TEXT, manual_ratchet_allowed INTEGER NOT NULL "
            "DEFAULT 0, "
            "created_at TEXT NOT NULL, PRIMARY KEY (account_key, position_id))"
        )
        conn.execute("INSERT INTO position_origins VALUES ('k','p1','MANUAL',NULL,NULL,0,'t')")
    reg = PositionOriginRegistry(rt.store, lambda: "k")
    reg.register("p2", ORIGIN_PYTHON_BOT, client_order_id="abc")
    assert reg.get_origin("p1") == "MANUAL" and reg.get_origin("p2") == ORIGIN_PYTHON_BOT


# ---------------------------------------------------------------------------------------------
# REST control plane (hot reload, revisions, rollback, 422)
# ---------------------------------------------------------------------------------------------


def test_rest_config_hot_reload_and_rollback(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        r = client.get("/v1/trading/python-bots")
        assert r.status_code == 200 and len(r.json()["items"]) == 3
        d = client.get("/v1/trading/python-bots/mm_hunter").json()
        assert d["configRevision"] == 1 and "strategy.maxAdx" in d["configSchema"]
        r = client.put(
            "/v1/trading/python-bots/mm_hunter/config",
            json={
                "updatedBy": "hermes",
                "reason": "ketatkan ADX",
                "config": {"strategy": {"maxAdx": 20}},
            },
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["configRevision"] == 2
        assert body["diff"] == [{"path": "strategy.maxAdx", "from": 26.0, "to": 20}]
        rt = app.state.runtime
        assert rt.pybots.config("mm_hunter")[0].strategy["maxAdx"] == 20  # hot, no restart
        bad = client.put(
            "/v1/trading/python-bots/mm_hunter/config",
            json={
                "updatedBy": "hermes",
                "reason": "x",
                "config": {"risk": {"maxDailyLossUsd": 999}},
            },
        )
        assert bad.status_code == 422 and bad.json()["code"] == "invalid_config"
        bad2 = client.put(
            "/v1/trading/python-bots/mm_hunter/config",
            json={"updatedBy": "hermes", "reason": "x", "config": {"risk": {"requireSL": False}}},
        )
        assert bad2.status_code == 422
        hist = client.get("/v1/trading/python-bots/mm_hunter/config/history").json()["items"]
        assert [h["revision"] for h in hist] == [2, 1]
        rb = client.post(
            "/v1/trading/python-bots/mm_hunter/config/rollback",
            json={"revision": 1, "updatedBy": "hermes", "reason": "kembali"},
        )
        assert rb.status_code == 200 and rb.json()["configRevision"] == 3
        assert rt.pybots.config("mm_hunter")[0].strategy["maxAdx"] == 26.0
        st = client.post(
            "/v1/trading/python-bots/hyper_scalper/start", json={"executionMode": "live"}
        )
        assert st.status_code == 409
        st = client.post(
            "/v1/trading/python-bots/hyper_scalper/start", json={"executionMode": "shadow"}
        )
        assert st.status_code == 200 and st.json()["enabled"]
        ro = client.post(
            "/v1/trading/python-bots/hyper_scalper/run-once", json={"instrument": "XAUUSD"}
        )
        assert ro.status_code == 200 and ro.json()["results"][0]["decision"] in ("skip", "signal")
        pa = client.post("/v1/trading/python-bots/pause-all", json={"reason": "test"})
        assert pa.json()["paused"] == ["mm_hunter", "hyper_scalper", "trend_runner"]
        au = client.get("/v1/trading/python-bots/audit", params={"botId": "mm_hunter"}).json()
        assert any(a["eventType"] == "CONFIG_CHANGED" for a in au["items"])
        tel = client.get("/v1/trading/python-bots/telemetry", params={"window": "7d"})
        assert tel.status_code == 200
        assert client.get("/v1/trading/python-bots/nope").status_code == 404
        co = client.put(
            "/v1/trading/python-bots/coordination",
            json={"oppositeDirectionPolicy": "allow_different_bot", "updatedBy": "hermes"},
        )
        assert (
            co.status_code == 200 and co.json()["oppositeDirectionPolicy"] == "allow_different_bot"
        )
        ca = client.get("/v1/trading/python-bots/chart-activity", params={"instrument": "XAUUSD"})
        assert ca.status_code == 200 and ca.json()["instrument"] == "XAUUSD"
        pos = client.get("/v1/trading/positions")
        assert pos.status_code == 200


def test_quote_dataclass_basics() -> None:
    q = Quote("XAUUSD", 100.0, 100.2, time.time() - 1, 2, live=True)
    assert q.spread == pytest.approx(0.2) and q.age_ms() >= 900


@pytest.mark.asyncio
async def test_concurrent_submits_never_double_order(tmp_path: Path) -> None:
    import asyncio

    rt = _rt(tmp_path)
    await rt.market_data.publish_tick(_tick("3650.000"))
    eng = rt.pybots
    quote = await eng.hub.quote("XAUUSD")

    async def submit() -> Any:
        async with eng.bridge.lock("mm_hunter", "XAUUSD"):
            return await eng.bridge.open(
                bot_id="mm_hunter",
                instrument="XAUUSD",
                signal=_signal(quote.ask, bar_ts=7),
                volume=0.01,
                mode="demo_sim",
                quote=quote,
                contract_size=100.0,
                config_revision=1,
                regime={},
            )

    results = await asyncio.gather(*(submit() for _ in range(5)))
    assert sum(1 for r in results if r.ok) == 1
    assert sum(1 for r in results if r.status == "DUPLICATE") == 4
    assert len(await rt.demo.list_positions(rt.market_data.latest_tick)) == 1


@pytest.mark.asyncio
async def test_three_bots_cycle_concurrently_in_shadow_and_demo(tmp_path: Path) -> None:
    import asyncio

    rt = _rt(tmp_path)
    eng = rt.pybots
    eng.start_bot("mm_hunter", "shadow", confirm_live=False, by="t")
    eng.start_bot("hyper_scalper", "demo_sim", confirm_live=False, by="t")
    eng.start_bot("trend_runner", "demo_sim", confirm_live=False, by="t")
    # an autopilot position that must stay untouched
    from app.schemas.trading import TradingOpenPositionRequest

    await rt.market_data.publish_tick(_tick("3650.000"))
    _, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3648.000"),
        source="autopilot",
    )
    assert ack and ack.position_id
    for i in range(5):
        await rt.market_data.publish_tick(_tick(f"{3650 + i * 0.1:.3f}"))
        await asyncio.gather(
            *(eng.cycle(b) for b in ("mm_hunter", "hyper_scalper", "trend_runner"))
        )
    errors = eng.store.audit_rows(event_type="ERROR")
    assert errors == []
    positions = await rt.demo.list_positions(rt.market_data.latest_tick)
    ap = next(p for p in positions if p.id == ack.position_id)
    assert ap.stop_loss == "3648.000"
    for item in eng.overview()["items"]:
        assert item["status"] in ("SCANNING", "IN_POSITION")
        assert item["lastCycleAt"]
    # demo_sim bots may execute on non-active instruments, but only with a quote source of
    # that instrument (none here: no Exness account and no ingested quote)
    out = await eng.run_once("hyper_scalper", "BTCUSD")
    assert out["results"][0]["skipReason"] == "BLOCKED_NO_DATA"


@pytest.mark.asyncio
async def test_sizing_warning_levels_for_min_lot_risk(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    cfg, _ = eng.config("mm_hunter")
    cs = eng._contract_size("XAUUSD")  # noqa: SLF001
    per_unit = 0.01 * cs

    [w] = [x for x in eng.summary("mm_hunter")["sizingWarnings"] if x["instrument"] == "XAUUSD"]
    assert w["level"] == "ok" and w["atrM5"] is None
    assert w["maxSlDistance"] == pytest.approx(cfg.risk.riskPerTradeUsd / per_unit)

    # ATR M5 wider than the largest SL the budget allows at the minimum lot -> tight
    snap = RegimeSnapshot(instrument="XAUUSD", at=time.time())
    snap.atrM5 = w["maxSlDistance"] * 3
    eng.regime._cache["XAUUSD"] = (time.monotonic(), snap)  # noqa: SLF001
    [w] = [x for x in eng.sizing_warnings("mm_hunter", cfg) if x["instrument"] == "XAUUSD"]
    assert w["level"] == "tight"

    # a signal whose SL is too wide for the minimum lot -> dedicated skip code + blocked level
    sig = _signal(3650.0)  # SL distance 2.0
    eff = effective_config(cfg, "XAUUSD", None)
    vol, why = eng._size(eff, sig, cs, "XAUUSD")  # noqa: SLF001
    assert vol is None and why.startswith("lot minimum")
    eng.store.count_skip("mm_hunter", "XAUUSD", "BLOCKED_MIN_LOT_RISK", "shadow")
    [w] = [x for x in eng.sizing_warnings("mm_hunter", cfg) if x["instrument"] == "XAUUSD"]
    assert w["level"] == "blocked" and w["blockedSignals24h"] == 1

    # the user raises the budget above the last requirement -> no longer blocked
    eng._min_lot_block[("mm_hunter", "XAUUSD")] = {  # noqa: SLF001
        "requiredRiskUsd": 2.0 * per_unit,
        "slDistance": 2.0,
        "at": "x",
    }
    eng.update_config(
        "mm_hunter",
        {"risk": {"riskPerTradeUsd": 2.0 * per_unit, "maxDailyLossUsd": 2.0 * per_unit * 2}},
        updated_by="t",
        reason="naikkan risiko",
    )
    cfg, _ = eng.config("mm_hunter")
    [w] = [x for x in eng.sizing_warnings("mm_hunter", cfg) if x["instrument"] == "XAUUSD"]
    assert w["level"] != "blocked" and w["blockedSignals24h"] == 1


def _capture_notifications(rt: TradingRuntime) -> list[dict[str, Any]]:
    from dataclasses import replace

    sent: list[dict[str, Any]] = []
    notifier = rt.notifier
    notifier._settings = replace(notifier._settings, gateway_ai_bridge_url="http://bridge.test")  # noqa: SLF001

    async def fake_send(payload: dict[str, Any], *, dedupe_key: str | None = None) -> None:
        sent.append(payload)

    notifier._send = fake_send  # type: ignore[method-assign]  # noqa: SLF001
    return sent


@pytest.mark.asyncio
async def test_notifications_carry_bot_identity_for_open_ratchet_close(tmp_path: Path) -> None:
    import asyncio

    rt = _rt(tmp_path)
    sent = _capture_notifications(rt)
    row = await _open_demo(rt, "mm_hunter")
    pid = row["position_id"]
    await rt.market_data.publish_tick(_tick("3652.000"))
    res = await rt.pybots.bridge.modify_sl("mm_hunter", row, 3649.5, "BE+")
    assert res.ok, res.message
    quote = await rt.pybots.hub.quote("XAUUSD")
    [row] = [r for r in rt.pybots.store.open_positions(bot_id="mm_hunter") if r["id"] == row["id"]]
    res = await rt.pybots.bridge.close("mm_hunter", row, quote=quote, reason="time-decay")
    assert res.ok, res.message
    await asyncio.sleep(0)

    mine = [p for p in sent if p.get("positionId") == pid]
    events = {p["event"] for p in mine}
    assert {"position_opened", "sltp_modified", "position_closed"} <= events
    for p in mine:
        assert p["botId"] == "mm_hunter" and p["botName"] == "MM Hunter", p
        assert p["positionOrigin"] == "PYTHON_BOT"
    closed = next(p for p in mine if p["event"] == "position_closed")
    assert closed["closeTrigger"] == "bot_close" and closed["exitReason"] == "BOT_CLOSE"


@pytest.mark.asyncio
async def test_notifications_resolve_owner_outside_bot_calls(tmp_path: Path) -> None:
    import asyncio

    from app.schemas.trading import TradingOpenPositionRequest

    rt = _rt(tmp_path)
    row = await _open_demo(rt, "trend_runner")
    # e.g. a broker SL hit detected later: no bot call in progress, owner comes from the store
    fields = rt._notification_bot_fields(  # noqa: SLF001
        {"event": "position_closed", "positionId": row["position_id"], "source": "sl"}
    )
    assert fields["botId"] == "trend_runner" and fields["botName"] == "Trend Runner"
    assert fields["positionOrigin"] == "PYTHON_BOT" and "closeTrigger" not in fields

    sent = _capture_notifications(rt)
    _, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3648.000"),
        source="autopilot",
    )
    assert ack and ack.position_id
    await asyncio.sleep(0)
    ai = next(p for p in sent if p.get("positionId") == ack.position_id)
    assert ai["botId"] == "ai_autopilot" and ai["botName"] == "AI Autopilot"
    assert ai["positionOrigin"] == "AI_AUTOPILOT"

    _, ack2 = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3648.000"),
        source="manual",
    )
    assert ack2 and ack2.position_id
    await asyncio.sleep(0)
    man = next(p for p in sent if p.get("positionId") == ack2.position_id)
    assert "botId" not in man and man["positionOrigin"] == "MANUAL"


@pytest.mark.asyncio
async def test_bot_audit_events_reach_wa_pipeline_except_shadow(tmp_path: Path) -> None:
    import asyncio

    rt = _rt(tmp_path)
    sent = _capture_notifications(rt)
    await rt.market_data.publish_tick(_tick("3650.000"))
    eng = rt.pybots
    eng._notify(  # noqa: SLF001
        "hyper_scalper", "cooldown_bot_streak", mode="shadow", instrument="XAUUSD", reason="x"
    )
    assert sent == []
    eng._notify(  # noqa: SLF001
        "hyper_scalper",
        "cooldown_bot_streak",
        mode="demo_sim",
        instrument="XAUUSD",
        reason="3 rugi beruntun",
        recheck_at="2026-12-18T10:00:00+00:00",
        net=-1.5,
    )
    await asyncio.sleep(0)
    [p] = sent
    assert p["botId"] == "hyper_scalper" and p["botName"] == "Hyper Scalper"
    assert p["category"] == "audit_cooldown" and p["positionOrigin"] == "PYTHON_BOT"

    # ownership violation is audited and forwarded with the acting bot
    row = await _open_demo(rt, "mm_hunter")
    quote = await eng.hub.quote("XAUUSD")
    with pytest.raises(OwnershipViolation):
        await eng.bridge.close("trend_runner", row, quote=quote, reason="x")
    await asyncio.sleep(0)
    own = next(p for p in sent if p["event"] == "audit_bot_ownership")
    assert own["botId"] == "trend_runner" and own["botName"] == "Trend Runner"
    assert "MM Hunter" in own["reason"]


def _scalper_pos(**kw: Any) -> dict[str, Any]:
    pos: dict[str, Any] = {
        "side": "buy",
        "open_price": 100.0,
        "initial_sl": 99.0,
        "stop_loss": 99.0,
        "take_profit": 102.0,  # TP distance 2.0
        "opened_at": datetime.now(UTC).isoformat(),
        "sl_state": "initial",
        "best_price": None,
    }
    pos.update(kw)
    return pos


def test_scalper_armed_trailing_arms_at_ratio_and_locks_peak() -> None:
    # 0.60 TP: BE+ territory, trailing not armed yet
    acts = hyper_scalper_manage(
        _ctx("hyper_scalper", _regime(bid=101.2, ask=101.3, spreadPrice=0.1)), _scalper_pos()
    )
    assert acts and acts[0].sl_state == "be_plus"
    # 0.70 TP (>= 0.65): armed, SL locks 0.55 x peak 1.4 = entry + 0.77
    acts = hyper_scalper_manage(
        _ctx("hyper_scalper", _regime(bid=101.4, ask=101.5, spreadPrice=0.1)),
        _scalper_pos(best_price=101.4),
    )
    assert acts and acts[0].kind == "modify_sl" and acts[0].event_type == "SLTP_MODIFIED"
    assert acts[0].sl_state == "trailing" and acts[0].new_sl == pytest.approx(100.77)
    # sell side mirrors it
    sell = _scalper_pos(
        side="sell", initial_sl=101.0, stop_loss=101.0, take_profit=98.0, best_price=98.6
    )
    acts = hyper_scalper_manage(
        _ctx("hyper_scalper", _regime(bid=98.5, ask=98.6, spreadPrice=0.1)), sell
    )
    assert acts and acts[0].sl_state == "trailing" and acts[0].new_sl == pytest.approx(99.23)


def test_scalper_armed_trailing_never_moves_back_and_respects_step() -> None:
    armed = _scalper_pos(sl_state="trailing", stop_loss=100.77, best_price=101.4)
    # retrace below arm level: still armed, peak unchanged -> nothing (never backwards)
    rg = _regime(bid=100.9, ask=101.0, spreadPrice=0.1)
    assert hyper_scalper_manage(_ctx("hyper_scalper", rg), armed) == []
    # new peak 101.45: lock 100.7975 is only +0.0275 (< 0.5 x spread step) -> no modify spam
    rg = _regime(bid=101.45, ask=101.55, spreadPrice=0.1)
    assert hyper_scalper_manage(_ctx("hyper_scalper", rg), {**armed, "best_price": 101.45}) == []
    # new peak 101.8: lock 100.99 (+0.22) -> ratchet forward
    rg = _regime(bid=101.8, ask=101.9, spreadPrice=0.1)
    acts = hyper_scalper_manage(_ctx("hyper_scalper", rg), {**armed, "best_price": 101.8})
    assert acts and acts[0].new_sl == pytest.approx(100.99) and acts[0].new_sl > 100.77


def test_scalper_armed_trailing_respects_broker_stop_distance() -> None:
    rg = _regime(bid=101.8, ask=101.9, spreadPrice=0.1)
    ctx = _ctx("hyper_scalper", rg, overrides={"strategy": {"trailingLockRatio": 0.95}})
    ctx.min_stop_distance = 0.5  # broker stop level wider than the spread
    acts = hyper_scalper_manage(ctx, _scalper_pos(best_price=101.8))
    # lock would be 101.71, but the SL must stay >= 0.5 below the bid -> 101.30
    assert acts and acts[0].new_sl == pytest.approx(101.3)
    assert acts[0].new_sl <= rg.bid - ctx.min_stop_distance


def test_scalper_trailing_config_is_dynamic_and_validated() -> None:
    raw = default_config("hyper_scalper")
    assert raw["strategy"]["trailingArmTpRatio"] == 0.65
    assert raw["strategy"]["trailingLockRatio"] == 0.55
    raw["strategy"]["trailingLockRatio"] = 1.2
    with pytest.raises(ConfigError):
        validate_config("hyper_scalper", raw)
    schema = config_schema("hyper_scalper")
    assert "strategy.trailingArmTpRatio" in schema and "strategy.trailingLockRatio" in schema


@pytest.mark.asyncio
async def test_scalper_trailing_runs_in_fast_guard_and_audits(tmp_path: Path) -> None:
    import asyncio

    from app.pybots import orchestrator as orch

    rt = _rt(tmp_path)
    eng = rt.pybots
    eng.start_bot("hyper_scalper", "demo_sim", confirm_live=False, by="t")
    await rt.market_data.publish_tick(_tick("3650.000", "3650.200"))
    quote = await eng.hub.quote("XAUUSD")
    entry = quote.ask
    sig = EntrySignal("buy", entry, entry - 1.0, entry + 2.0, "test", 1)
    res = await eng.bridge.open(
        bot_id="hyper_scalper",
        instrument="XAUUSD",
        signal=sig,
        volume=0.01,
        mode="demo_sim",
        quote=quote,
        contract_size=100.0,
        config_revision=1,
        regime={},
    )
    assert res.ok, res.message
    # price runs to 0.80 TP: armed trailing must move the broker SL and audit it
    bid = entry + 1.6
    await rt.market_data.publish_tick(_tick(f"{bid:.3f}", f"{bid + 0.2:.3f}"))
    eng.regime._cache.clear()  # noqa: SLF001
    st = eng._state("hyper_scalper")  # noqa: SLF001
    await eng._manage("hyper_scalper", st)  # noqa: SLF001
    [row] = eng.store.open_positions(bot_id="hyper_scalper")
    assert row["sl_state"] == "trailing"
    lock = entry + 0.55 * 1.6
    assert row["stop_loss"] == pytest.approx(lock, abs=0.002)
    [pos] = [
        p
        for p in await rt.demo.list_positions(rt.market_data.latest_tick)
        if p.id == row["position_id"]
    ]
    assert float(pos.stop_loss) == pytest.approx(lock, abs=0.002)
    [audit] = eng.store.audit_rows(bot_id="hyper_scalper", event_type="SLTP_MODIFIED")
    assert "armed trailing" in audit["message"]

    # the loop sleeps 1s (fast guard) while the scalper holds a position
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        eng._running = False  # noqa: SLF001

    orch_sleep = orch.asyncio.sleep
    orch.asyncio.sleep = fake_sleep  # type: ignore[assignment]
    try:
        eng._running = True  # noqa: SLF001
        await eng._loop("hyper_scalper")  # noqa: SLF001
    finally:
        orch.asyncio.sleep = orch_sleep  # type: ignore[assignment]
        eng._running = False  # noqa: SLF001
    assert sleeps == [orch.SCALPER_FAST_GUARD_SECONDS] and orch.SCALPER_FAST_GUARD_SECONDS <= 2
    await asyncio.sleep(0)


# ---------------------------------------------------------------------------------------------
# halt harian per mode + reset-daily-state
# ---------------------------------------------------------------------------------------------


def _insert_loss(rt: TradingRuntime, bot: str, mode: str, pnl: float, *, n: int = 1) -> None:
    now = datetime.now(UTC).isoformat()
    for i in range(n):
        rt.pybots.store.insert_position(
            {
                "bot_id": bot,
                "mode": mode,
                "account_key": rt.pybots.bridge.account_key(mode),
                "position_id": f"loss-{mode}-{i}-{time.time_ns()}",
                "instrument": "XAUUSD",
                "side": "buy",
                "volume": 0.01,
                "initial_volume": 0.01,
                "open_price": 3650.0,
                "stop_loss": 3648.0,
                "take_profit": 3654.0,
                "initial_sl": 3648.0,
                "client_order_id": f"cid-{time.time_ns()}",
                "status": "closed",
                "closed_at": now,
                "close_price": 3648.0,
                "close_reason": "sl",
                "net_pnl_usd": pnl,
            }
        )


def _start(rt: TradingRuntime, bot: str, mode: str) -> None:
    rt.pybots.start_bot(bot, mode, confirm_live=mode == "live", by="test")


def test_demo_and_shadow_never_day_halt_by_default(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    for mode in ("demo_sim", "shadow"):
        _start(rt, "mm_hunter", mode)
        _insert_loss(rt, "mm_hunter", mode, -50.0, n=3)
        eng._refresh_day_halt("mm_hunter", eng._state("mm_hunter"))  # noqa: SLF001
        s = eng.summary("mm_hunter")
        assert s["dailyHalted"] is False and s["status"] != "DAY_HALTED"
        assert s["todayRealizedPnlUsd"] == -150.0
        assert eng._state("mm_hunter")["daily_halted_day"] is None  # noqa: SLF001
    schema = eng.config("mm_hunter")[0]
    assert schema.risk.enableDailyLossHalt is True
    assert schema.risk.dailyHaltAppliesToExecutionModes == ["live"]


def test_live_halts_and_needs_confirm_to_reset_or_downgrade(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    _start(rt, "mm_hunter", "live")
    _insert_loss(rt, "mm_hunter", "live", -2.0)
    eng._refresh_day_halt("mm_hunter", eng._state("mm_hunter"))  # noqa: SLF001
    s = eng.summary("mm_hunter")
    assert s["dailyHalted"] is True and s["status"] == "DAY_HALTED"
    with pytest.raises(LifecycleError) as ei:
        eng.reset_daily_state("mm_hunter", by="u", reason="x", confirm_live=False)
    assert ei.value.status == 409 and ei.value.code == "live_confirmation_required"
    assert eng.summary("mm_hunter")["dailyHalted"] is True
    # mematikan proteksi live tanpa confirmLive ditolak, dengan confirmLive diterima
    off = {"risk": {"enableDailyLossHalt": False}}
    with pytest.raises(LifecycleError) as ei:
        eng.update_config("mm_hunter", off, updated_by="u", reason="x")
    assert ei.value.code == "live_confirmation_required"
    with pytest.raises(LifecycleError):
        eng.update_config(
            "mm_hunter",
            {"risk": {"dailyHaltAppliesToExecutionModes": ["demo_sim"]}},
            updated_by="u",
            reason="x",
        )
    eng.update_config("mm_hunter", off, updated_by="u", reason="uji", confirm_live=True)
    assert eng.summary("mm_hunter")["dailyHalted"] is False  # halt tak berlaku lagi
    # start ke live mengaktifkan kembali proteksi secara otomatis
    _start(rt, "mm_hunter", "live")
    cfg = eng.config("mm_hunter")[0]
    assert cfg.risk.enableDailyLossHalt and "live" in cfg.risk.dailyHaltAppliesToExecutionModes
    assert eng.summary("mm_hunter")["dailyHalted"] is True


@pytest.mark.asyncio
async def test_reset_daily_state_clears_metadata_only_and_audits(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    _start(rt, "mm_hunter", "demo_sim")
    row = await _open_demo(rt, "mm_hunter")
    _insert_loss(rt, "mm_hunter", "demo_sim", -4.0, n=2)
    eng.store.update_state(
        "mm_hunter",
        daily_halted_day=wib_date_str(),
        consecutive_losses=3,
        cooldown_until=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    )
    balance = rt.demo.get_profile().model_dump()
    s = eng.reset_daily_state("mm_hunter", by="hermes", reason="uji reset", confirm_live=False)
    assert s["botId"] == "mm_hunter" and "configRevision" in s  # bentuk sama dengan summary
    assert s["todayRealizedPnlUsd"] == 0 and s["winRateToday"] is None
    assert s["consecutiveLosses"] == 0 and s["cooldownUntil"] is None
    assert s["dailyHalted"] is False
    assert s["todayTrades"] == 0  # hitungan hari ini mulai dari titik reset
    # posisi terbuka dan saldo tidak berubah
    still = [r for r in eng.store.open_positions(bot_id="mm_hunter") if r["id"] == row["id"]]
    assert len(still) == 1 and still[0]["stop_loss"] == row["stop_loss"]
    assert rt.demo.get_profile().model_dump() == balance
    [ev] = eng.store.audit_rows(bot_id="mm_hunter", event_type="manual_daily_reset")
    payload = ev["payload"]
    assert payload["updatedBy"] == "hermes" and payload["reason"] == "uji reset"
    assert payload["previous"]["consecutiveLosses"] == 3


def test_rest_reset_daily_state_and_cascade(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        base = "/v1/trading/python-bots/hyper_scalper"
        assert client.post(f"{base}/start", json={"executionMode": "demo_sim"}).status_code == 200
        rt = app.state.runtime
        rt.pybots.store.update_state("hyper_scalper", consecutive_losses=2)
        r = client.post(f"{base}/reset-daily-state", json={"updatedBy": "hermes"})
        assert r.status_code == 200  # reason opsional (bot non-live)
        r = client.post(f"{base}/reset-daily-state", json={"updatedBy": "hermes", "reason": "ok"})
        assert r.status_code == 200 and r.json()["consecutiveLosses"] == 0
        rows = client.get(
            "/v1/trading/python-bots/audit?botId=hyper_scalper&eventType=manual_daily_reset"
        ).json()
        assert len(rows["items"]) == 2
        # cascade: default false tidak menyentuh bot; true mereset bot demo_sim saja
        rt.pybots.store.update_state("hyper_scalper", consecutive_losses=2)
        assert client.post("/v1/trading/demo/reset").status_code == 200
        assert rt.pybots._state("hyper_scalper")["consecutive_losses"] == 2  # noqa: SLF001
        assert client.post("/v1/trading/demo/reset?cascadeBotDailyState=true").status_code == 200
        assert rt.pybots._state("hyper_scalper")["consecutive_losses"] == 0  # noqa: SLF001
        # live butuh confirmLive
        assert (
            client.post(
                "/v1/trading/python-bots/trend_runner/start", json={"executionMode": "live"}
            ).status_code
            == 409
        )
        client.post(
            "/v1/trading/python-bots/trend_runner/start",
            json={"executionMode": "live", "confirmLive": True},
        )
        t = "/v1/trading/python-bots/trend_runner"
        r = client.post(f"{t}/reset-daily-state", json={"reason": "x"})
        assert r.status_code == 409 and r.json()["code"] == "live_confirmation_required"
        r = client.post(f"{t}/reset-daily-state", json={"reason": "x", "confirmLive": True})
        assert r.status_code == 200
        d = client.get(f"{t}").json()["configSchema"]
        assert d["risk.dailyHaltAppliesToExecutionModes"]["type"] == "string[]"
        assert d["risk.enableDailyLossHalt"]["type"] == "boolean"


def test_rest_watch_chart_is_read_only_and_reports_no_feed(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        bars = _flat_bars(60, 65000.0, 300)
        rt.pybots.hub.seed_candles("BTCUSD", "M5", bars)
        r = client.get(
            "/v1/trading/python-bots/watch-chart?instrument=BTCUSD&timeframe=M5&count=50"
        )
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["available"] is True and len(d["bars"]) == 50 and d["instrument"] == "BTCUSD"
        assert {"time", "open", "high", "low", "close"} <= set(d["bars"][0])
        empty = client.get("/v1/trading/python-bots/watch-chart?instrument=ETHUSD&timeframe=M15")
        assert empty.status_code == 200
        assert empty.json()["available"] is False and empty.json()["reason"] == "no_feed"
        bad = client.get("/v1/trading/python-bots/watch-chart?instrument=FOO")
        assert bad.status_code == 422


# ---------------------------------------------------------------------------------------------
# generic position management (config.management)
# ---------------------------------------------------------------------------------------------


def _mg_ctx(mg: dict[str, Any], **rg: Any) -> StrategyContext:
    base: dict[str, Any] = dict(bid=101.2, ask=101.3, spreadPrice=0.1)
    base.update(rg)
    return _ctx("mm_hunter", _regime(**base), overrides={"management": mg})


def test_management_defaults_off_and_in_schema() -> None:
    from app.pybots.config import config_schema

    cfg = default_config("trend_runner")
    assert cfg["management"]["beEnabled"] is False
    assert cfg["management"]["trailEnabled"] is False
    assert cfg["management"]["partialEnabled"] is False
    schema = config_schema("mm_hunter")
    assert schema["management.trailMode"]["options"] == [
        "peak_lock",
        "atr_chandelier",
        "fixed_distance_r",
    ]
    assert schema["management.beEnabled"]["type"] == "boolean"
    # nothing configured -> no action even deep in profit
    assert management_manage(_mg_ctx({}), _scalper_pos()) == []


def test_management_break_even_trigger_units() -> None:
    mg = {"beEnabled": True, "beTriggerUnit": "r", "beTriggerValue": 1.0}
    # 1.2R profit (risk 1.0): BE+ = entry + spread + 0.5 x spread
    acts = management_manage(_mg_ctx(mg), _scalper_pos())
    assert acts and acts[0].sl_state == "be_plus"
    assert acts[0].new_sl == pytest.approx(100.15)
    # not yet 1R
    assert management_manage(_mg_ctx(mg, bid=100.8, ask=100.9), _scalper_pos()) == []
    # tp_ratio unit: 0.6 of a 2.0 TP distance = 1.2
    mg2 = {"beEnabled": True, "beTriggerUnit": "tp_ratio", "beTriggerValue": 0.7}
    assert management_manage(_mg_ctx(mg2), _scalper_pos()) == []
    mg3 = {"beEnabled": True, "beTriggerUnit": "tp_ratio", "beTriggerValue": 0.5}
    assert management_manage(_mg_ctx(mg3), _scalper_pos())
    # already BE+ -> does not repeat
    assert management_manage(_mg_ctx(mg), _scalper_pos(sl_state="be_plus")) == []


def test_management_trailing_modes_ratchet_and_never_below_entry() -> None:
    pk = {
        "trailEnabled": True,
        "trailMode": "peak_lock",
        "trailArmValue": 1.0,
        "trailLockRatio": 0.5,
    }
    acts = management_manage(_mg_ctx(pk, bid=102.0, ask=102.1), _scalper_pos(best_price=102.0))
    assert acts and acts[0].sl_state == "trailing"
    assert acts[0].new_sl == pytest.approx(101.0)  # 100 + 0.5 x peak 2.0
    # not armed below the trigger
    assert management_manage(_mg_ctx(pk, bid=100.5, ask=100.6), _scalper_pos()) == []
    # fixed distance 0.8R from price: 102.0 - 0.8 = 101.2
    fx = {"trailEnabled": True, "trailMode": "fixed_distance_r", "trailDistanceR": 0.8}
    acts = management_manage(_mg_ctx(fx, bid=102.0, ask=102.1), _scalper_pos(best_price=102.0))
    assert acts and acts[0].new_sl == pytest.approx(101.2)
    # candidate worse than entry is skipped (armed at 1R, distance 1.5R -> 100.5? still ok; use 3R)
    far = {"trailEnabled": True, "trailMode": "fixed_distance_r", "trailDistanceR": 3.0}
    assert management_manage(_mg_ctx(far, bid=102.0, ask=102.1), _scalper_pos()) == []
    # never backwards once armed
    armed = _scalper_pos(sl_state="trailing", stop_loss=101.5, best_price=102.0)
    assert management_manage(_mg_ctx(pk, bid=101.6, ask=101.7), armed) == []
    # sell side mirrors
    sell = _scalper_pos(side="sell", initial_sl=101.0, stop_loss=101.0, best_price=98.0)
    acts = management_manage(_mg_ctx(pk, bid=97.9, ask=98.0), sell)
    assert acts and acts[0].new_sl == pytest.approx(99.0)


def test_management_partial_close_then_be() -> None:
    mg = {"partialEnabled": True, "partialAtR": 1.0, "partialPct": 50, "partialMoveToBe": True}
    pos = _scalper_pos(volume=0.04)
    acts = management_manage(_mg_ctx(mg), pos)
    assert [a.kind for a in acts] == ["partial_close", "modify_sl"]
    assert acts[0].close_fraction == pytest.approx(0.5) and acts[0].mark_partial
    # volume too small to split: only marks done (no retry loop)
    tiny = management_manage(_mg_ctx(mg), _scalper_pos(volume=0.01))
    assert len(tiny) == 1 and tiny[0].new_sl is None and tiny[0].mark_partial
    # already partial -> nothing
    assert management_manage(_mg_ctx(mg), _scalper_pos(volume=0.04, partial_done=1)) == []


def test_management_overrides_route_and_validate() -> None:
    raw = default_config("hyper_scalper")
    raw["instrumentOverrides"] = {"XAUUSD": {"beEnabled": True, "beTriggerValue": 0.8}}
    cfg = validate_config("hyper_scalper", raw)
    eff = effective_config(cfg, "XAUUSD", None)
    assert eff.management.beEnabled is True and eff.management.beTriggerValue == 0.8
    assert effective_config(cfg, "BTCUSD", None).management.beEnabled is False
    raw["management"]["trailMode"] = "nope"
    with pytest.raises(ConfigError):
        validate_config("hyper_scalper", raw)


# ---------------------------------------------------------------------------------------------
# coordination (A1)
# ---------------------------------------------------------------------------------------------


async def _open_side(rt: TradingRuntime, bot: str, side: str, bar_ts: int) -> dict[str, Any]:
    await rt.market_data.publish_tick(_tick("3650.000"))
    quote = await rt.pybots.hub.quote("XAUUSD")
    assert quote is not None
    px = quote.ask if side == "buy" else quote.bid
    res = await rt.pybots.bridge.open(
        bot_id=bot,
        instrument="XAUUSD",
        signal=_signal(px, side, bar_ts),
        volume=0.01,
        mode="demo_sim",
        quote=quote,
        contract_size=100.0,
        config_revision=1,
        regime={},
    )
    assert res.ok, res.message
    return next(r for r in rt.pybots.store.open_positions(bot_id=bot) if r["id"] == res.row_id)


def test_coordination_schema_and_structured_422(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        co = client.get("/v1/trading/python-bots/coordination").json()
        sch = co["configSchema"]
        assert "allow_independent" in sch["oppositeDirectionPolicy"]["options"]
        assert sch["oppositeDirectionPolicy"]["type"] == "enum"
        assert co["revision"] == 1 and co["maxTotalOpenPositionsAllBots"] is None
        bad = client.put(
            "/v1/trading/python-bots/coordination", json={"oppositeDirectionPolicy": "allow"}
        )
        assert bad.status_code == 422
        err = bad.json()
        assert err["code"] == "invalid_config"
        item = err["errors"][0]
        assert item["path"] == "oppositeDirectionPolicy" and item["received"] == "allow"
        assert "allow_independent" in item["allowed"]
        # body-level schema error (wrong type) -> validation_error with path
        bad2 = client.put("/v1/trading/python-bots/coordination", json={"unknownField": 1})
        assert bad2.status_code == 422 and bad2.json()["code"] == "validation_error"
        assert bad2.json()["errors"][0]["path"] == "unknownField"
        # valid value -> 200 + new config, revision, diff
        ok = client.put(
            "/v1/trading/python-bots/coordination",
            json={
                "oppositeDirectionPolicy": "allow_independent",
                "maxTotalOpenPositionsAllBots": 3,
                "botPriority": ["trend_runner", "mm_hunter"],
                "perExecutionModeOverrides": {
                    "live": {"oppositeDirectionPolicy": "block_same_symbol"}
                },
                "updatedBy": "hermes",
                "reason": "uji",
            },
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["oppositeDirectionPolicy"] == "allow_independent" and body["revision"] == 2
        assert {d["path"] for d in body["diff"]} >= {
            "oppositeDirectionPolicy",
            "maxTotalOpenPositionsAllBots",
            "botPriority",
        }
        # dry run does not persist
        dry = client.put(
            "/v1/trading/python-bots/coordination?dryRun=true",
            json={"oppositeDirectionPolicy": "priority_wins"},
        ).json()
        assert dry["dryRun"] is True and dry["revision"] == 2
        assert (
            client.get("/v1/trading/python-bots/coordination").json()["oppositeDirectionPolicy"]
            == "allow_independent"
        )
        hist = client.get("/v1/trading/python-bots/coordination/history").json()["items"]
        assert [h["revision"] for h in hist] == [2, 1] and hist[0]["updatedBy"] == "hermes"
        rb = client.post(
            "/v1/trading/python-bots/coordination/rollback", json={"revision": 1, "reason": "x"}
        )
        assert rb.status_code == 200
        nf = client.post(
            "/v1/trading/python-bots/coordination/rollback", json={"revision": 99, "reason": "x"}
        )
        assert nf.status_code == 404


@pytest.mark.asyncio
async def test_three_bots_hold_opposite_positions_with_allow_independent(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    await rt.market_data.publish_tick(_tick("3650.000"))
    quote = await eng.hub.quote("XAUUSD")
    assert quote is not None
    mm = await _open_side(rt, "mm_hunter", "buy", 1)
    sell = _signal(quote.bid, "sell", 2)
    # default policy: opposite side of another bot is blocked, with the blocker in the payload
    blocked = await eng._conflict("hyper_scalper", "XAUUSD", "demo_sim", sell, 0.01, 100.0)  # noqa: SLF001
    assert blocked is not None and blocked.reason == "BLOCKED_CONFLICT_DIRECTION"
    assert blocked.payload and blocked.payload["blockingBotId"] == "mm_hunter"
    assert blocked.payload["blockingPositionId"] == str(mm["position_id"])
    eng.set_coordination(
        {"oppositeDirectionPolicy": "allow_independent", "maxCombinedInstrumentRiskUsd": 100},
        "test",
    )
    assert await eng._conflict("hyper_scalper", "XAUUSD", "demo_sim", sell, 0.01, 100.0) is None  # noqa: SLF001
    hs = await _open_side(rt, "hyper_scalper", "sell", 2)
    tr = await _open_side(rt, "trend_runner", "buy", 3)
    rows = eng.store.open_positions(instrument="XAUUSD", mode="demo_sim")
    assert {(r["bot_id"], r["side"]) for r in rows} == {
        ("mm_hunter", "buy"),
        ("hyper_scalper", "sell"),
        ("trend_runner", "buy"),
    }
    assert len({r["position_id"] for r in rows}) == 3
    assert hs["side"] == "sell" and tr["bot_id"] == "trend_runner"


@pytest.mark.asyncio
async def test_coordination_policies_total_cap_and_priority(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    await rt.market_data.publish_tick(_tick("3650.000"))
    quote = await eng.hub.quote("XAUUSD")
    assert quote is not None
    await _open_side(rt, "mm_hunter", "buy", 1)
    sell = _signal(quote.bid, "sell", 9)
    conflict = eng._conflict  # noqa: SLF001

    # allow_different_bot: another bot may go opposite, but the owner may not self-hedge
    eng.set_coordination({"oppositeDirectionPolicy": "allow_different_bot"}, "t")
    assert await conflict("hyper_scalper", "XAUUSD", "demo_sim", sell, 0.01, 100.0) is None
    own = await conflict("mm_hunter", "XAUUSD", "demo_sim", sell, 0.01, 100.0)
    assert own is not None and own.reason == "BLOCKED_CONFLICT_DIRECTION"

    # priority_wins: only higher-priority bots block
    eng.set_coordination(
        {"oppositeDirectionPolicy": "priority_wins", "botPriority": ["mm_hunter", "hyper_scalper"]},
        "t",
    )
    assert (
        await conflict("hyper_scalper", "XAUUSD", "demo_sim", sell, 0.01, 100.0)
    ).reason == "BLOCKED_CONFLICT_DIRECTION"
    eng.set_coordination({"botPriority": ["hyper_scalper", "mm_hunter"]}, "t")
    assert await conflict("hyper_scalper", "XAUUSD", "demo_sim", sell, 0.01, 100.0) is None

    # per-mode override: strict in live does not affect demo_sim
    eng.set_coordination(
        {
            "oppositeDirectionPolicy": "allow_independent",
            "perExecutionModeOverrides": {
                "demo_sim": {"oppositeDirectionPolicy": "block_same_symbol"}
            },
        },
        "t",
    )
    assert (
        await conflict("hyper_scalper", "XAUUSD", "demo_sim", sell, 0.01, 100.0)
    ).reason == "BLOCKED_CONFLICT_DIRECTION"
    assert await conflict("hyper_scalper", "XAUUSD", "shadow", sell, 0.01, 100.0) is None

    # total cap across bots
    eng.set_coordination(
        {
            "oppositeDirectionPolicy": "allow_independent",
            "maxTotalOpenPositionsAllBots": 1,
            "perExecutionModeOverrides": {"demo_sim": {"oppositeDirectionPolicy": None}},
        },
        "t",
    )
    cap = await conflict("hyper_scalper", "XAUUSD", "demo_sim", sell, 0.01, 100.0)
    assert cap is not None and cap.reason == "BLOCKED_TOTAL_POSITIONS"
    assert cap.payload and cap.payload["holders"][0]["botId"] == "mm_hunter"

    # combined risk uses its own skip reason with the contributing positions
    eng.set_coordination(
        {"maxTotalOpenPositionsAllBots": None, "maxCombinedInstrumentRiskUsd": 0.5}, "t"
    )
    buy = _signal(quote.ask, "buy", 10)
    risk = await conflict("hyper_scalper", "XAUUSD", "demo_sim", buy, 0.01, 100.0)
    assert risk is not None and risk.reason == "BLOCKED_COMBINED_RISK"
    assert risk.payload and risk.payload["positions"][0]["botId"] == "mm_hunter"


@pytest.mark.asyncio
async def test_live_loosening_needs_confirm_only_when_a_bot_is_live(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    out = eng.set_coordination({"oppositeDirectionPolicy": "allow_independent"}, "t")
    assert out["revision"] == 2  # no live bot: no friction
    eng.store.update_state("mm_hunter", execution_mode="live")
    with pytest.raises(LifecycleError) as ei:
        eng.set_coordination({"sameDirectionStackingPolicy": "unlimited"}, "t")
    assert ei.value.code == "live_confirmation_required"
    ok = eng.set_coordination(
        {"sameDirectionStackingPolicy": "unlimited"}, "t", reason="ok", confirm_live=True
    )
    assert ok["revision"] == 3
    # tightening never needs confirmation
    assert (
        eng.set_coordination({"oppositeDirectionPolicy": "block_same_symbol"}, "t")["revision"] == 4
    )


# ---------------------------------------------------------------------------------------------
# hyper_scalper M5/M1 alignment filter (A2)
# ---------------------------------------------------------------------------------------------

_HS_BASE = {
    "maxRangeExpansionAtr": 20,
    "minRangeExpansionAtr": 0.1,
    "minTickImbalance": 0.1,
}


def _hs_entry(
    strategy: dict[str, Any] | None = None, *, bearish_last_m5: bool = False
) -> EntrySignal | Skip:
    rg = _scalper_regime(spread=0.02)
    if bearish_last_m5:
        m5 = list(rg.bars["M5"])
        last = m5[-1]
        # keeps the EMA bias bullish but the last closed M5 candle points down
        m5[-1] = Bar(last.t, last.c + 0.25, last.c + 0.3, last.c - 0.1, last.c - 0.05)
        rg = _regime(
            atrM1=rg.atrM1,
            bars={"M5": m5, "M1": rg.bars["M1"]},
            bid=rg.bid,
            ask=rg.ask,
            spreadPrice=rg.spreadPrice,
        )
    mids = [rg.bid - 0.2 + i * 0.01 for i in range(20)]
    return hyper_scalper_entry(
        _ctx(
            "hyper_scalper",
            rg,
            tick_mids=mids,
            overrides={"strategy": {**_HS_BASE, **(strategy or {})}},
        )
    )


def test_htf_direction_methods_and_neutral_body() -> None:
    up = Bar(0, 100.0, 100.6, 99.9, 100.5)
    dn = Bar(300, 100.5, 100.6, 99.9, 100.0)
    doji = Bar(600, 100.0, 101.0, 99.0, 100.05)
    assert htf_direction([up], "last_closed_candle", 0.3, 3) == 1
    assert htf_direction([dn], "last_closed_candle", 0.3, 3) == -1
    assert htf_direction([doji], "last_closed_candle", 0.3, 3) == 0  # body too small
    assert htf_direction([], "last_closed_candle", 0.3, 3) == 0
    assert htf_direction([up, up, dn], "candle_body_majority", 0.3, 3) == 1
    assert htf_direction([up, dn], "candle_body_majority", 0.3, 2) == 0  # tie
    rising = [Bar(i * 300, 100 + i, 101 + i, 99 + i, 100.5 + i) for i in range(15)]
    assert htf_direction(rising, "ema_slope", 0.3, 3) == 1
    assert htf_direction(list(reversed(rising)), "ema_slope", 0.3, 3) == -1


def test_hs_alignment_default_off_keeps_old_behaviour() -> None:
    out = _hs_entry(bearish_last_m5=True)
    assert isinstance(out, EntrySignal) and "alignment" not in out.meta
    on_off = _hs_entry(
        {"requireHtfAlignment": True, "htfAlignmentMode": "off"}, bearish_last_m5=True
    )
    assert isinstance(on_off, EntrySignal) and "alignment" not in on_off.meta


def test_hs_alignment_strict_blocks_misaligned_and_logs_directions() -> None:
    cfg = {"requireHtfAlignment": True, "htfAlignmentMode": "strict"}
    ok = _hs_entry(cfg)
    assert isinstance(ok, EntrySignal)
    assert ok.meta["alignment"]["alignmentResult"] == "aligned"
    assert (
        ok.meta["alignment"]["m5Direction"] == "up" and ok.meta["alignment"]["m1Direction"] == "up"
    )
    bad = _hs_entry(cfg, bearish_last_m5=True)
    assert isinstance(bad, Skip) and bad.reason == "NO_HTF_ALIGNMENT"
    assert bad.payload and bad.payload["m5Direction"] == "down"
    assert bad.payload["m1Direction"] == "up" and bad.payload["alignmentResult"] == "not_aligned"


def test_hs_alignment_prefer_needs_counter_trend_conditions() -> None:
    cfg = {"requireHtfAlignment": True, "htfAlignmentMode": "prefer"}
    # default counter-trend range requirement (1.1 ATR) is not met (burst is 0.69 ATR)
    out = _hs_entry(cfg, bearish_last_m5=True)
    assert isinstance(out, Skip) and out.reason == "NO_HTF_ALIGNMENT"
    assert out.payload and out.payload["counterTrendFailed"]
    # relaxed substitute conditions: passes, smaller TP and risk
    relaxed = {
        **cfg,
        "counterTrendOverride": {
            "minTickImbalance": 0.5,
            "minRangeExpansionAtr": 0.3,
            "minBodyRatio": 0.5,
            "tpMultiplierScale": 0.5,
            "riskScale": 0.4,
        },
    }
    base = _hs_entry(_HS_BASE | {"requireHtfAlignment": False})
    got = _hs_entry(relaxed, bearish_last_m5=True)
    assert isinstance(base, EntrySignal) and isinstance(got, EntrySignal)
    assert got.risk_scale == 0.4 and got.meta["alignment"]["counterTrend"] is True
    assert got.meta["tpDistance"] == pytest.approx(base.meta["tpDistance"] * 0.5)
    # aligned entries are untouched by the override
    aligned = _hs_entry(relaxed)
    assert isinstance(aligned, EntrySignal) and aligned.risk_scale == 1.0


def test_hs_alignment_method_changes_the_verdict() -> None:
    # last M5 candle points down, but EMA slope is up: ema_slope aligns, last candle does not
    strict = {"requireHtfAlignment": True, "htfAlignmentMode": "strict"}
    last = _hs_entry(strict | {"htfDirectionMethod": "last_closed_candle"}, bearish_last_m5=True)
    slope = _hs_entry(strict | {"htfDirectionMethod": "ema_slope"}, bearish_last_m5=True)
    assert isinstance(last, Skip) and isinstance(slope, EntrySignal)
    assert slope.meta["alignment"]["htfMethod"] == "ema_slope"
    # an unknown timeframe or mode is a clear 422 error
    raw = default_config("hyper_scalper")
    raw["strategy"]["htfAlignmentMode"] = "maybe"
    with pytest.raises(ConfigError) as ei:
        validate_config("hyper_scalper", raw)
    assert ei.value.items[0]["path"] == "strategy.htfAlignmentMode"
    assert ei.value.items[0]["allowed"] == ["strict", "prefer", "off"]


@pytest.mark.asyncio
async def test_reset_daily_state_all_and_runtime_state_fields(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    for bot in ("mm_hunter", "hyper_scalper"):
        eng.store.update_state(
            bot, daily_halted_day=wib_date_str(), consecutive_losses=3, cooldown_until="2999-01-01"
        )
    d = eng.detail("mm_hunter")["runtimeState"]
    assert d["dailyHalted"] is True and d["consecutiveLosses"] == 3
    assert d["dailyHaltedDay"] == wib_date_str() and d["dailyResetAt"] is None
    out = eng.reset_daily_state_all(by="hermes", reason="uji", confirm_live=False)
    assert out["reset"] == ["mm_hunter", "hyper_scalper", "trend_runner"]
    d = eng.detail("mm_hunter")["runtimeState"]
    assert d["dailyHalted"] is False and d["consecutiveLosses"] == 0
    assert d["cooldownUntil"] is None and d["dailyResetAt"] and d["tradesLastHour"] == 0
    assert all(
        any(a["eventType"] == "manual_daily_reset" for a in eng.store.audit_rows(bot_id=b))
        for b in out["reset"]
    )
    eng.store.update_state("trend_runner", execution_mode="live")
    with pytest.raises(LifecycleError) as ei:
        eng.reset_daily_state_all(by="hermes", reason="x", confirm_live=False)
    assert ei.value.code == "live_confirmation_required"


# ---------------------------------------------------------------------------------------------
# flexible management (A4): usd/price triggers, fixed SL/TP, runner, effectiveManagement
# ---------------------------------------------------------------------------------------------


def test_management_usd_and_price_triggers() -> None:
    pos = _scalper_pos(volume=0.1, contract_size=100.0)  # +1.2 price = +$12.00
    usd = {"beEnabled": True, "beTriggerUnit": "usd", "beTriggerValue": 10.0}
    assert management_manage(_mg_ctx(usd), pos)
    usd["beTriggerValue"] = 15.0
    assert management_manage(_mg_ctx(usd), pos) == []
    price = {"beEnabled": True, "beTriggerUnit": "price", "beTriggerValue": 1.0}
    assert management_manage(_mg_ctx(price), pos)
    price["beTriggerValue"] = 1.5
    assert management_manage(_mg_ctx(price), pos) == []


def test_management_config_validation_for_fixed_and_runner() -> None:
    raw = default_config("mm_hunter")
    raw["management"]["slMode"] = "fixed_price"
    with pytest.raises(ConfigError) as e1:
        validate_config("mm_hunter", raw)
    assert "slFixedPrice" in str(e1.value)
    raw = default_config("mm_hunter")
    raw["management"]["noTpRunner"] = True
    with pytest.raises(ConfigError) as e2:
        validate_config("mm_hunter", raw)
    assert "trailEnabled" in str(e2.value)
    raw["management"].update({"trailEnabled": True})
    assert validate_config("mm_hunter", raw).management.noTpRunner is True
    raw["risk"]["requireSL"] = False
    with pytest.raises(ConfigError):
        validate_config("mm_hunter", raw)


@pytest.mark.asyncio
async def test_fixed_exit_modes_runner_and_fixed_lot(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    await rt.market_data.publish_tick(_tick("3650.000"))
    quote = await eng.hub.quote("XAUUSD")
    assert quote is not None
    cfg, _ = eng.config("mm_hunter")
    regime = _regime(instrument="XAUUSD", bid=quote.bid, ask=quote.ask, spreadPrice=0.2)
    sig = _signal(quote.ask, "buy", 5)  # ATR-ish SL 2.0 / TP 4.0

    def eff_with(**mg: Any) -> Any:
        raw = cfg.model_dump()
        raw["management"].update(mg)
        return effective_config(validate_config("mm_hunter", raw), "XAUUSD", None)

    atr = eng._apply_exit_modes(eff_with(), sig, 100.0, "XAUUSD", regime)  # noqa: SLF001
    assert atr is sig  # default: untouched
    fp = eng._apply_exit_modes(  # noqa: SLF001
        eff_with(slMode="fixed_price", slFixedPrice=3.0, tpMode="fixed_price", tpFixedPrice=9.0),
        sig,
        100.0,
        "XAUUSD",
        regime,
    )
    assert isinstance(fp, EntrySignal)
    assert fp.entry - fp.stop_loss == pytest.approx(3.0)
    assert fp.take_profit - fp.entry == pytest.approx(9.0)
    # $2 SL / $5 TP at 0.01 lot x contract 100 = 2.0 / 5.0 price units
    fu = eng._apply_exit_modes(  # noqa: SLF001
        eff_with(slMode="fixed_usd", slFixedUsd=2.0, tpMode="fixed_usd", tpFixedUsd=5.0),
        sig,
        100.0,
        "XAUUSD",
        regime,
    )
    assert isinstance(fu, EntrySignal)
    assert fu.entry - fu.stop_loss == pytest.approx(2.0)
    assert fu.take_profit - fu.entry == pytest.approx(5.0)
    # spread floor keeps the SL beyond minSlSpreadMultiplier x spread
    tight = eng._apply_exit_modes(  # noqa: SLF001
        eff_with(slMode="fixed_price", slFixedPrice=0.05), sig, 100.0, "XAUUSD", regime
    )
    assert isinstance(tight, EntrySignal) and tight.entry - tight.stop_loss >= 0.2 * 3.0 - 1e-9
    # no-TP runner: TP removed, SL stays
    rn = eng._apply_exit_modes(  # noqa: SLF001
        eff_with(noTpRunner=True, trailEnabled=True), sig, 100.0, "XAUUSD", regime
    )
    assert isinstance(rn, EntrySignal) and rn.take_profit is None and rn.stop_loss < rn.entry
    # fixed lot: used as-is when within the risk budget, refused when it exceeds it
    raw = cfg.model_dump()
    raw["risk"].update({"fixedLot": 0.01, "riskPerTradeUsd": 3.0})
    eff = effective_config(validate_config("mm_hunter", raw), "XAUUSD", None)
    vol, _ = eng._size(eff, sig, 100.0, "XAUUSD")  # noqa: SLF001
    assert vol == pytest.approx(0.01)
    raw["risk"]["fixedLot"] = 5.0
    eff = effective_config(validate_config("mm_hunter", raw), "XAUUSD", None)
    vol, why = eng._size(eff, sig, 100.0, "XAUUSD")  # noqa: SLF001
    assert vol is None and "lot tetap" in why


def test_effective_management_and_detail_fields(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        r = client.put(
            "/v1/trading/python-bots/hyper_scalper/config",
            json={
                "updatedBy": "hermes",
                "reason": "uji",
                "config": {"management": {"beEnabled": True, "useBuiltInManagement": False}},
            },
        )
        assert r.status_code == 200
        d = client.get("/v1/trading/python-bots/hyper_scalper").json()
        em = d["effectiveManagement"]["perInstrument"]["XAUUSD"]
        assert em["builtInActive"] == [] and em["genericActive"] == ["break_even"]
        assert "precedence" in d["effectiveManagement"]
        narrow = client.get(
            "/v1/trading/python-bots/hyper_scalper",
            params={"fields": "activeConfig,runtimeState", "includeSchema": "false"},
        ).json()
        assert set(narrow) == {"botId", "activeConfig", "runtimeState"}
        assert (
            "configSchema"
            not in client.get(
                "/v1/trading/python-bots/hyper_scalper", params={"includeSchema": "false"}
            ).json()
        )
        bad = client.get("/v1/trading/python-bots/hyper_scalper", params={"fields": "nope"})
        assert bad.status_code == 422 and bad.json()["errors"][0]["received"] == "nope"
        all_reset = client.post(
            "/v1/trading/python-bots/reset-daily-state-all",
            json={"reason": "uji", "updatedBy": "hermes"},
        )
        assert all_reset.status_code == 200 and len(all_reset.json()["items"]) == 3


def test_rest_b1_capabilities_validate_dryrun_batch(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    base = "/v1/trading/python-bots"
    with TestClient(app) as client:
        cap = client.get(f"{base}/capabilities").json()
        assert "allow_independent" in cap["coordination"]["oppositeDirectionPolicy"]
        assert cap["hardRules"]["requireSL"] is True
        sch = client.get(f"{base}/hyper_scalper/config/schema").json()
        assert "strategy.requireHtfAlignment" in sch["configSchema"]
        assert client.get(f"{base}/nope/config/schema").status_code == 404
        body = {"updatedBy": "hermes", "reason": "t", "config": {"strategy": {"maxAdx": 20}}}
        v = client.put(f"{base}/mm_hunter/config/validate", json=body)
        assert v.status_code == 200 and v.json()["dryRun"] is True
        assert v.json()["diff"] == [{"path": "strategy.maxAdx", "from": 26.0, "to": 20}]
        d = client.put(f"{base}/mm_hunter/config?dryRun=true", json=body).json()
        assert d["dryRun"] is True
        assert client.get(f"{base}/mm_hunter").json()["configRevision"] == 1  # nothing written
        bad = {"updatedBy": "h", "reason": "t", "config": {"strategy": {"maxAdx": "x"}}}
        r = client.put(f"{base}/mm_hunter/config/validate", json=bad)
        assert r.status_code == 422 and r.json()["errors"]
        # batch: one invalid item means nothing is applied
        items = [
            {"botId": "mm_hunter", "config": {"strategy": {"maxAdx": 20}}},
            {"botId": "trend_runner", "config": {"strategy": {"maxAdx": "x"}}},
        ]
        r = client.post(f"{base}/config/batch", json={"items": items, "reason": "t"})
        assert r.status_code == 422
        assert client.get(f"{base}/mm_hunter").json()["configRevision"] == 1
        items[1]["config"] = {"risk": {"riskPerTradeUsd": 0.4}}
        pre = client.post(f"{base}/config/batch?dryRun=true", json={"items": items, "reason": "t"})
        assert pre.status_code == 200 and pre.json()["applied"] is False
        assert client.get(f"{base}/mm_hunter").json()["configRevision"] == 1
        ok = client.post(f"{base}/config/batch", json={"items": items, "reason": "t"})
        assert ok.status_code == 200 and ok.json()["applied"] is True
        assert client.get(f"{base}/mm_hunter").json()["configRevision"] == 2
        assert client.get(f"{base}/trend_runner").json()["configRevision"] == 2


def test_adaptive_lot_follows_sl_distance_and_is_off_by_default(tmp_path: Path) -> None:
    eng = _rt(tmp_path).pybots
    raw = default_config("mm_hunter")
    assert validate_config("mm_hunter", raw).risk.adaptiveLot is False
    raw["risk"].update({"fixedLot": 0.02, "maxLot": 0.02, "riskPerTradeUsd": 3.0})

    def size(dist: float, adaptive: bool) -> tuple[float | None, str]:
        raw["risk"]["adaptiveLot"] = adaptive
        eff = effective_config(validate_config("mm_hunter", raw), "XAUUSD", None)
        sig = EntrySignal("buy", 3500.0, 3500.0 - dist, None, "test", 1)
        return eng._size(eff, sig, 100.0, "XAUUSD")  # noqa: SLF001

    eng.lot_rules = lambda inst: (0.01, 0.01, 100.0)  # type: ignore[method-assign]
    store = eng._rt.store  # noqa: SLF001
    store.update_risk_limits(
        store.get_risk_limits().model_copy(update={"max_lot_per_trade": "0.02"})
    )
    assert size(2.0, False)[0] is None  # fixed 0.02 risks $4: unchanged behaviour, refused
    assert size(1.0, True)[0] == pytest.approx(0.02)  # near SL, capped by maxLot
    assert size(2.0, True)[0] == pytest.approx(0.01)  # rounded down, never up
    vol, why = size(3.5, True)  # 0.01 lot risks $3.50
    assert vol is None and why.startswith("lot minimum")


def test_adaptive_lot_counts_as_loosening_when_lot_can_grow() -> None:
    from app.pybots.orchestrator import risk_loosened

    raw = default_config("mm_hunter")
    raw["risk"].update({"fixedLot": 0.01, "maxLot": 0.02})
    old = validate_config("mm_hunter", raw)
    raw["risk"]["adaptiveLot"] = True
    new = validate_config("mm_hunter", raw)
    assert any("adaptiveLot" in m for m in risk_loosened(old.risk, new.risk))
    assert not risk_loosened(new.risk, old.risk)


@pytest.mark.parametrize("patch", [{"fixedLot": None}, {"fixedLot": 0.02}])
def test_dropping_or_raising_a_fixed_lot_needs_confirmation(patch: dict[str, Any]) -> None:
    from app.pybots.orchestrator import risk_loosened

    raw = default_config("mm_hunter")
    raw["risk"].update({"fixedLot": 0.01, "maxLot": 0.02})
    old = validate_config("mm_hunter", raw)
    raw["risk"].update(patch)
    for adaptive in (False, True):
        raw["risk"]["adaptiveLot"] = adaptive
        new = validate_config("mm_hunter", raw)
        assert any("fixedLot" in m for m in risk_loosened(old.risk, new.risk)), adaptive
