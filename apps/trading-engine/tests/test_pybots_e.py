"""Python bots, part E: execution on every toggled instrument (not only the active one).

The engine's active instrument stays XAUUSD (AI Autopilot / manual). A bot opens and
manages BTCUSD / EURUSD positions with that instrument's own quote, contract spec and risk
limits; live stays on the active instrument (the Exness live adapter is bound to one symbol).
"""

from __future__ import annotations

import dataclasses
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.domain import TickSnapshot, utc_now
from app.pybots import orchestrator as orch
from app.pybots.strategies import EntrySignal
from app.runtime import TradingRuntime
from app.schemas.trading import TradingOpenPositionRequest
from tests.sim_broker import sim_app
from tests.test_execution_and_momentum_hardening import _settings, _tick
from tests.test_pybots import _flat_bars, _rt

BASE = "/v1/trading/python-bots"
TFS = (("M1", 60), ("M5", 300), ("M15", 900), ("H1", 3600), ("H4", 14400))


def _q(inst: str, bid: str, ask: str, digits: int, *, age: float = 0.0) -> TickSnapshot:
    at = utc_now() - timedelta(seconds=age)
    return TickSnapshot(
        instrument=inst,
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=digits,
        source_timestamp=at,
        observed_at=at,
        source="exness_ws",
    )


async def _btc(rt: TradingRuntime, bid: str = "90000.00", *, spread: str = "10.00", age=0.0):
    ask = f"{Decimal(bid) + Decimal(spread):.2f}"
    return await rt.ingest_instrument_quote(_q("BTCUSD", bid, ask, 2, age=age))


async def _eur(rt: TradingRuntime, bid: str = "1.10000", ask: str = "1.10010") -> None:
    await rt.ingest_instrument_quote(_q("EURUSD", bid, ask, 5))


async def _setup(tmp_path: Path) -> TradingRuntime:
    rt = _rt(tmp_path)
    await rt.market_data.publish_tick(_tick("3650.000"))
    await _btc(rt)
    await _eur(rt)
    rt.pybots.start_bot("mm_hunter", "live", confirm_live=True, by="t")
    return rt


def _sig(side: str, entry: float, dist: float, bar_ts: int = 1, tp_mult: float = 2.0):
    d = 1 if side == "buy" else -1
    return EntrySignal(side, entry, entry - d * dist, entry + d * dist * tp_mult, "t", bar_ts)


async def _open(
    rt: TradingRuntime,
    inst: str,
    side: str,
    dist: float,
    *,
    volume: float = 0.01,
    bar_ts: int = 1,
    bot: str = "mm_hunter",
) -> Any:
    eng = rt.pybots
    quote = await eng.hub.quote(inst)
    assert quote is not None
    entry = quote.ask if side == "buy" else quote.bid
    async with eng.bridge.lock(bot, inst):
        return await eng.bridge.open(
            bot_id=bot,
            instrument=inst,
            signal=_sig(side, entry, dist, bar_ts),
            volume=volume,
            mode="live",
            quote=quote,
            contract_size=eng._contract_size(inst),  # noqa: SLF001
            config_revision=1,
            regime={},
        )


def _inst_limits(rt: TradingRuntime, inst: str, **upd: Any) -> None:
    lim = rt.store.get_risk_limits(instrument=inst)
    rt.store.update_risk_limits(lim.model_copy(update=upd), instrument=inst)


def _row(rt: TradingRuntime, pid: str) -> dict[str, Any]:
    return next(r for r in rt.pybots.store.open_positions() if r["position_id"] == pid)


async def _demo_pos(rt: TradingRuntime, pid: str) -> Any:
    return next(
        (p for p in await rt.demo.list_positions(rt.market_data.latest_tick) if p.id == pid),
        None,
    )


# ---------------------------------------------------------------------------------------------
# entries on non-active instruments
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_demo_bot_opens_btc_and_eur_while_xau_is_active(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    assert rt.active_instrument == "XAUUSD"
    btc = await _open(rt, "BTCUSD", "buy", 40.0)
    eur = await _open(rt, "EURUSD", "sell", 0.0005, bar_ts=2)
    assert btc.ok and eur.ok, (btc, eur)
    p_btc = await _demo_pos(rt, btc.position_id)
    p_eur = await _demo_pos(rt, eur.position_id)
    # filled at each instrument's own quote, SL with that instrument's digits
    assert p_btc.instrument == "BTCUSD" and p_btc.open_price == "90010.00"
    assert p_btc.stop_loss == "89970.00" and p_btc.current_price == "90000.00"
    assert p_eur.instrument == "EURUSD" and p_eur.open_price == "1.10000"
    assert p_eur.stop_loss == "1.10050" and p_eur.current_price == "1.10010"
    # floating PnL uses the instrument quote and contract size (EURUSD 100k, BTCUSD 1)
    assert p_btc.floating_pnl == "-0.10" and p_eur.floating_pnl == "-0.10"
    # an XAUUSD bot entry is unaffected
    xau = await _open(rt, "XAUUSD", "buy", 2.0, bot="trend_runner", bar_ts=3)
    assert xau.ok and (await _demo_pos(rt, xau.position_id)).open_price == "3650.200"
    acct = await rt.demo.get_account(rt.market_data.latest_tick)
    assert Decimal(acct.used_margin) > 0 and Decimal(acct.floating_pnl) < 0


@pytest.mark.asyncio
async def test_scan_executes_signal_on_non_active_instrument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    for tf, sec in TFS:
        eng.hub.seed_candles("BTCUSD", tf, _flat_bars(300, 90000.0, sec, wiggle=50))
    eng.toggle_instrument("mm_hunter", "BTCUSD", True)

    def fake(ctx: Any) -> EntrySignal:
        return _sig("buy", float(ctx.regime.ask), 40.0, int(time.time()) // 60 * 60)

    monkeypatch.setitem(orch.ENTRY, "mm_hunter", fake)
    out = await eng._scan("mm_hunter", "BTCUSD", eng._state("mm_hunter"), dry_run=False)  # noqa: SLF001
    assert out["decision"] == "signal", out
    [row] = eng.store.open_positions(bot_id="mm_hunter")
    assert row["instrument"] == "BTCUSD" and row["mode"] == "live"
    assert (await _demo_pos(rt, row["position_id"])).instrument == "BTCUSD"
    assert eng.store.audit_rows(event_type="SIGNAL_EXECUTED")


# ---------------------------------------------------------------------------------------------
# guard: quote age / spread / limits of the ORDER instrument
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_quote_of_order_instrument_rejects_only_that_instrument(
    tmp_path: Path,
) -> None:
    rt = await _setup(tmp_path)
    rt._instrument_quotes.clear()  # noqa: SLF001
    await _btc(rt, age=30.0)  # BTCUSD quote 30 s old > maxQuoteAgeMs 5000
    stale = await _open(rt, "BTCUSD", "buy", 40.0)
    assert not stale.ok and "STALE_QUOTE" in stale.message
    xau = await _open(rt, "XAUUSD", "buy", 2.0, bar_ts=2)
    assert xau.ok, xau  # the active instrument is not affected

    # and the other way round: a stale XAUUSD stream never blocks a fresh BTCUSD quote
    rt2 = _rt(tmp_path / "b")
    old = dataclasses.replace(_tick("3650.000"), observed_at=utc_now() - timedelta(seconds=30))
    await rt2.market_data.publish_tick(old)
    await _btc(rt2)
    rt2.pybots.start_bot("mm_hunter", "live", confirm_live=True, by="t")
    assert (await _open(rt2, "BTCUSD", "buy", 40.0)).ok
    x = await _open(rt2, "XAUUSD", "buy", 2.0, bar_ts=2)
    assert not x.ok and "STALE_QUOTE" in x.message


@pytest.mark.asyncio
async def test_wide_spread_of_order_instrument_rejects(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    await _btc(rt, spread="30.00")  # BTCUSD maxSpreadPrice 25.00
    wide = await _open(rt, "BTCUSD", "buy", 60.0)
    assert not wide.ok and "SPREAD_TOO_WIDE" in wide.message
    assert (await _open(rt, "XAUUSD", "buy", 2.0, bar_ts=2)).ok


@pytest.mark.asyncio
async def test_per_instrument_limits_apply_to_order_instrument(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    over = await _open(rt, "BTCUSD", "buy", 20.0 * 1.5, volume=0.02)
    assert not over.ok and "LOT_LIMIT_EXCEEDED:0.02>0.01" in over.message
    _inst_limits(rt, "BTCUSD", max_lot_per_trade="0.02", max_total_lots="0.02")
    assert (await _open(rt, "BTCUSD", "buy", 30.0, volume=0.02, bar_ts=2)).ok
    total = await _open(rt, "BTCUSD", "buy", 30.0, bar_ts=3)
    assert not total.ok and "TOTAL_LOT_LIMIT_EXCEEDED" in total.message
    # XAUUSD's own total-lot cap (1.00) is not eaten by BTCUSD lots
    assert (await _open(rt, "XAUUSD", "buy", 2.0, bar_ts=4)).ok


@pytest.mark.asyncio
async def test_account_wide_limits_still_count_every_instrument(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_open_positions": 2})
    )
    assert (await _open(rt, "BTCUSD", "buy", 40.0)).ok
    assert (await _open(rt, "EURUSD", "buy", 0.0005, bar_ts=2)).ok
    third = await _open(rt, "XAUUSD", "buy", 2.0, bar_ts=3)
    assert not third.ok and "MAX_OPEN_POSITIONS_REACHED" in third.message


# ---------------------------------------------------------------------------------------------
# management of non-active positions
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_modify_partial_close_on_non_active_positions(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    _inst_limits(rt, "BTCUSD", max_lot_per_trade="0.02", max_total_lots="0.02")
    btc = await _open(rt, "BTCUSD", "buy", 40.0, volume=0.02)
    eur = await _open(rt, "EURUSD", "buy", 0.0005, bar_ts=2)
    assert btc.ok and eur.ok
    await _btc(rt, "90050.00")  # below TP 90090
    await _eur(rt, "1.10050", "1.10060")
    # modify SL with the instrument's own quote and digits
    res = await eng.bridge.modify_sl("mm_hunter", _row(rt, btc.position_id), 90015.0, "BE")
    assert res.ok, res
    assert (await _demo_pos(rt, btc.position_id)).stop_loss == "90015.00"
    res = await eng.bridge.modify_sl("mm_hunter", _row(rt, eur.position_id), 1.10012, "BE")
    assert res.ok, res
    assert (await _demo_pos(rt, eur.position_id)).stop_loss == "1.10012"
    # SL on the wrong side of the BTCUSD quote is refused (validated vs BTCUSD, not XAUUSD)
    bad = await eng.bridge.modify_sl("mm_hunter", _row(rt, btc.position_id), 90200.0, "x")
    assert not bad.ok
    # partial close at the BTCUSD bid
    q = await eng.hub.quote("BTCUSD")
    part = await eng.bridge.close(
        "mm_hunter", _row(rt, btc.position_id), quote=q, reason="tp1", fraction=0.5
    )
    assert part.ok and float(part.message) == pytest.approx(0.01 * 40.0)
    assert (await _demo_pos(rt, btc.position_id)).volume == "0.01"
    full = await eng.bridge.close("mm_hunter", _row(rt, btc.position_id), quote=q, reason="x")
    assert full.ok and await _demo_pos(rt, btc.position_id) is None
    # the BTCUSD close deal is booked at the BTCUSD price
    hist = await rt.demo.list_history()
    closes = [h for h in hist.items if h.instrument == "BTCUSD" and h.exit_price]
    assert closes and all(h.exit_price == "90050.00" for h in closes)


@pytest.mark.asyncio
async def test_close_refuses_stale_non_active_quote(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    btc = await _open(rt, "BTCUSD", "buy", 40.0)
    rt._instrument_quotes.clear()  # noqa: SLF001
    await _btc(rt, "90050.00", age=30.0)
    q = await rt.pybots.hub.quote("BTCUSD")
    res = await rt.pybots.bridge.close("mm_hunter", _row(rt, btc.position_id), quote=q, reason="x")
    assert not res.ok and "STALE_QUOTE" in res.message
    assert await _demo_pos(rt, btc.position_id) is not None


@pytest.mark.asyncio
async def test_simulator_sl_tp_only_trigger_on_own_instrument_ticks(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    btc = await _open(rt, "BTCUSD", "buy", 40.0)
    assert btc.ok
    # an XAUUSD tick (far below the BTCUSD SL) never touches the BTCUSD position
    await rt.market_data.publish_tick(_tick("3640.000"))
    assert await _demo_pos(rt, btc.position_id) is not None
    events = await _btc(rt, "89960.00")  # below SL 89970
    assert [e["event"] for e in events] == ["sl_triggered"]
    assert events[0]["exitPrice"] == "89960.00" and events[0]["instrument"] == "BTCUSD"
    assert await _demo_pos(rt, btc.position_id) is None


@pytest.mark.asyncio
async def test_reconcile_and_unknown_order_per_instrument(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    btc = await _open(rt, "BTCUSD", "buy", 40.0)
    # broker side close (e.g. manual from the UI) is picked up by reconcile
    await rt.demo.close_position(btc.position_id, None, rt.market_data.latest_tick, "ui")
    await eng.reconcile()
    assert not [r for r in eng.store.open_positions() if r["position_id"] == btc.position_id]
    closed = eng.store.closed_positions(bot_id="mm_hunter", limit=5)
    assert closed[0]["instrument"] == "BTCUSD" and closed[0]["close_price"] is not None

    # an UNKNOWN EURUSD order whose position exists at the broker is bound by reconcile
    coid = "mm_hunter:EURUSD:99:buy:1"
    bcid = "bcid-eur-1"
    _, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="EURUSD", side="buy", volume="0.01", stopLoss="1.09950"
        ),
        source="python_bot",
        client_request_id=bcid,
    )
    assert ack is not None and ack.position_id
    eng.store.record_order(
        coid,
        bot_id="mm_hunter",
        instrument="EURUSD",
        side="buy",
        mode="live",
        broker_cid=bcid,
    )
    eng.store.resolve_order(coid, "UNKNOWN", message="timeout")
    await eng.reconcile()
    row = _row(rt, ack.position_id)
    assert row["instrument"] == "EURUSD" and row["bot_id"] == "mm_hunter"
    assert row["contract_size"] == pytest.approx(100000.0)
    assert not eng.store.unknown_orders("mm_hunter")


@pytest.mark.asyncio
async def test_toggle_off_instrument_keeps_managing_its_position(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    eng.toggle_instrument("mm_hunter", "BTCUSD", True)
    btc = await _open(rt, "BTCUSD", "buy", 40.0)
    eng.toggle_instrument("mm_hunter", "BTCUSD", False)
    assert "BTCUSD" not in eng.config("mm_hunter")[0].instruments
    await _btc(rt, "90080.00")
    await eng.cycle("mm_hunter")
    row = _row(rt, btc.position_id)
    assert float(row["best_price"]) == pytest.approx(90080.0)  # managed on its own quote
    await _btc(rt, "89900.00")  # SL hit at the simulator, then the bot books the close
    await eng.cycle("mm_hunter")
    assert not [r for r in eng.store.open_positions() if r["position_id"] == btc.position_id]


@pytest.mark.asyncio
async def test_kill_switch_flattens_non_active_at_own_quote(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    btc = await _open(rt, "BTCUSD", "buy", 40.0)
    res = await rt.trigger_kill_switch(by="t", reason="test")
    assert res.closed_positions == 1 and res.errors == []
    assert await _demo_pos(rt, btc.position_id) is None
    hist = await rt.demo.list_history()
    assert any(h.instrument == "BTCUSD" and h.exit_price == "90000.00" for h in hist.items)


# ---------------------------------------------------------------------------------------------
# coordination across instruments
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_conflict_sees_manual_position_on_non_active_instrument(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    eng.set_coordination({"oppositeDirectionPolicy": "block_same_symbol"}, "t")
    q = rt.quote_for_instrument("BTCUSD")
    ack = await rt.demo.open_position(
        TradingOpenPositionRequest(
            instrument="BTCUSD", side="buy", volume="0.01", stopLoss="89900.00"
        ),
        q,
        "manual-1",
    )
    sig = _sig("sell", 90000.0, 40.0)
    blk = await eng._conflict("mm_hunter", "BTCUSD", "live", sig, 0.01, 1.0)  # noqa: SLF001
    assert blk is not None and blk.reason == "BLOCKED_CONFLICT_DIRECTION"
    assert blk.payload["blockingPositionId"] == ack.position_id
    # another instrument is unaffected
    assert await eng._conflict("mm_hunter", "EURUSD", "live", sig, 0.01, 1.0) is None  # noqa: SLF001


# ---------------------------------------------------------------------------------------------
# executableInstruments / capabilities / toggle response / live safety
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_executable_instruments_in_summary_and_detail(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    rt._symbol_specs.pop("ETHUSD")  # noqa: SLF001
    eng = rt.pybots
    s = eng.summary("mm_hunter")
    assert s["executableInstruments"] == ["XAUUSD", "BTCUSD", "EURUSD"]
    assert list(s["nonExecutableReasons"]) == ["ETHUSD"]
    assert s["nonExecutableReasons"]["ETHUSD"].startswith("BLOCKED_SYMBOL_SPEC")
    assert eng.detail("mm_hunter")["executableInstruments"] == s["executableInstruments"]
    # live multi-instrument execution is always enabled for active bot instruments
    caps = eng.capabilities()["features"]["multiInstrumentExecution"]
    assert caps == {"live": True}


def test_toggle_response_follows_new_rules(tmp_path: Path) -> None:
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as c:
        rt = app.state.runtime
        rt._instrument_quotes["BTCUSD"] = _q("BTCUSD", "90000.00", "90010.00", 2)  # noqa: SLF001
        c.app.state.runtime._symbol_specs.pop("ETHUSD")  # noqa: SLF001
        body = {"executionMode": "live", "confirmLive": True}
        assert c.post(f"{BASE}/mm_hunter/start", json=body).status_code == 200
        url = f"{BASE}/mm_hunter/instruments"
        c.put(f"{url}/BTCUSD", json={"enabled": False})
        b = c.put(f"{url}/BTCUSD", json={"enabled": True}).json()
        assert b["tradableNow"] is True and b["note"] is None
        c.put(f"{url}/ETHUSD", json={"enabled": False})
        b = c.put(f"{url}/ETHUSD", json={"enabled": True}).json()
        assert b["tradableNow"] is False and "BLOCKED_SYMBOL_SPEC" in b["note"]
        off = c.put(f"{url}/BTCUSD", json={"enabled": False}).json()
        assert off["tradableNow"] is False and off["note"] is None
        d = c.get(f"{BASE}/mm_hunter?includeSchema=false").json()
        assert "BTCUSD" not in d["executableInstruments"]
        assert "ETHUSD" in d["nonExecutableReasons"]
        caps = c.get(f"{BASE}/capabilities").json()
        assert caps["features"]["multiInstrumentExecution"] == {"live": True}


@pytest.mark.asyncio
async def test_live_off_active_instrument_needs_spec_and_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    monkeypatch.setattr(eng, "_engine_mode", lambda: "real")
    rt._symbol_map = {"XAUUSD": "XAUUSDm", "BTCUSD": "BTCUSDm"}  # noqa: SLF001
    rt._symbol_specs = {"XAUUSD": rt._symbol_specs["XAUUSD"]}  # noqa: SLF001
    monkeypatch.setattr(rt, "tradable_instruments", lambda: ["XAUUSD", "BTCUSD"])
    assert eng.exec_block("live", "XAUUSD") is None
    # no separate multi-instrument switch: BTCUSD checks broker spec directly (fail closed)
    blk = eng.exec_block("live", "BTCUSD")
    assert blk is not None and blk.reason == "BLOCKED_SYMBOL_SPEC"
    blk = eng.exec_block("live", "EURUSD")
    assert blk is not None and blk.reason == "BLOCKED_INSTRUMENT_UNAVAILABLE"
    view = eng.executable_view("mm_hunter", "live")
    assert view["executableInstruments"] == ["XAUUSD"]
    assert set(view["nonExecutableReasons"]) == {"BTCUSD", "ETHUSD", "EURUSD"}
    # defense in depth: runtime still refuses an order whose broker spec is missing
    monkeypatch.setattr(rt, "active_adapter", lambda: SimpleNamespace(mode="real"))
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="BTCUSD", side="buy", volume="0.01", stopLoss="89900.00"
        ),
        source="python_bot",
    )
    assert ack is None and decision.reasons[0] == "SYMBOL_SPEC_MISSING:BTCUSD"


# ---------------------------------------------------------------------------------------------
# AI Autopilot / manual unchanged
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_and_ai_entries_keep_active_instrument_quote(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    for source in ("manual", "autopilot"):
        decision, ack = await rt.open_position_guarded(
            TradingOpenPositionRequest(
                side="buy", volume="0.01", stopLoss="3648.000", takeProfit="3660.000"
            ),
            source=source,
        )
        assert ack is not None and ack.position_id, decision.reasons
        p = await _demo_pos(rt, ack.position_id)
        assert p.instrument == "XAUUSD" and p.open_price == "3650.200"
    # a manual order naming another instrument is rejected before reaching the broker/simulator
    dec_foreign, ack_foreign = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="BTCUSD", side="buy", volume="0.01", stopLoss="3640.000"
        ),
        source="manual",
    )
    assert not dec_foreign.allowed and ack_foreign is None
    assert any("INSTRUMENT_MISMATCH" in r for r in dec_foreign.reasons)
    assert rt.quote_for_instrument("XAUUSD") is rt.market_data.latest_tick
    assert await rt.ingest_instrument_quote(_tick("3700.000")) == []  # active is ignored
    assert rt.market_data.latest_tick.bid == Decimal("3650.000")


@pytest.mark.asyncio
async def test_rest_quote_poll_uses_real_bar_time_not_fetch_time(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    now = int(time.time())
    bar_t = {"t": now // 60 * 60}

    async def get_candles(symbol: str, tf: str, **kw: Any) -> list[dict[str, Any]]:
        assert kw["price_type"] == "both"  # one request, not two
        return [{"time": bar_t["t"], "bid": {"close": "90000.00"}, "ask": {"close": "90012.00"}}]

    rt.real = SimpleNamespace(rest=SimpleNamespace(get_candles=get_candles))  # type: ignore[assignment]
    rt._symbol_map = {"XAUUSD": "XAUUSDm", "BTCUSD": "BTCUSDm"}  # noqa: SLF001
    rt._symbol_specs = {"XAUUSD": rt._symbol_specs["XAUUSD"]}  # noqa: SLF001
    try:
        assert rt.instrument_quote_source("BTCUSD") == "rest"
        q = await rt.refresh_instrument_quote("BTCUSD")
        assert q is not None and q.source == "exness_rest"
        assert q.ask - q.bid == Decimal("12.00") and q.age_ms() < 2000  # forming bar: fresh
        # a finished bar (market closed / lagging feed) is as old as its end, never "now"
        bar_t["t"] = now // 60 * 60 - 600
        rt._instrument_rest_at.clear()  # noqa: SLF001
        rt._instrument_quotes.clear()  # noqa: SLF001
        q = await rt.refresh_instrument_quote("BTCUSD")
        assert q is not None and q.age_ms() > 480_000
        assert q.is_stale(rt.store.get_risk_limits(instrument="BTCUSD").max_quote_age_ms)
    finally:
        rt.real = None
        rt._symbol_map = {}  # noqa: SLF001
