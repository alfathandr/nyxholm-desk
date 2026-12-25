"""Python bots, spec part B: safety, observability, mandates, experiments, backtest, presets."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.pybots import insights, lab
from app.pybots.api import _stamp
from app.pybots.config import ConfigError, in_windows, validate_config
from app.pybots.indicators import Bar
from app.pybots.orchestrator import LifecycleError
from app.pybots.strategies import EntrySignal, Skip
from tests.test_execution_and_momentum_hardening import _settings, _tick
from tests.test_pybots import (
    _capture_notifications,
    _flat_bars,
    _insert_loss,
    _open_demo,
    _open_side,
    _rt,
    _signal,
    _start,
)

BASE = "/v1/trading/python-bots"


def _client(tmp_path: Path) -> Any:
    return TestClient(create_app(_settings(tmp_path), auto_connect_exness=False))


# ---------------------------------------------------------------------------------------------
# B4 safety
# ---------------------------------------------------------------------------------------------


def test_live_risk_loosening_needs_confirm_everywhere(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    _start(rt, "mm_hunter", "live")
    base = {"updatedBy": "hermes"}
    # tightening is free
    eng.update_config(
        "mm_hunter", {"risk": {"riskPerTradeUsd": 0.4}}, reason="ketat", **{"updated_by": "hermes"}
    )
    for patch in (
        {"risk": {"riskPerTradeUsd": 0.5}},
        {"risk": {"maxDailyLossUsd": 2.0}},
        {"risk": {"enableDailyLossHalt": False}},
        {"risk": {"dailyHaltAppliesToExecutionModes": ["demo_sim"]}},
    ):
        with pytest.raises(LifecycleError) as ei:
            eng.update_config("mm_hunter", patch, reason="x", updated_by="hermes")
        assert ei.value.status == 409 and ei.value.code == "live_confirmation_required", patch
        # dry run reports it instead of failing
        dr = eng.update_config("mm_hunter", patch, reason="x", updated_by="hermes", dry_run=True)
        assert dr["loosensRisk"] and dr["warnings"]
    out = eng.update_config(
        "mm_hunter",
        {"risk": {"riskPerTradeUsd": 0.5}},
        reason="",  # never required
        updated_by="owner",
        confirm_live=True,
    )
    assert out["configRevision"] >= 3
    # batch cannot sneak a loosening in without confirmation, and nothing is written
    rev_before = eng.config("mm_hunter")[1]
    with pytest.raises(ConfigError):
        eng.config_batch(
            [
                {"botId": "mm_hunter", "config": {"risk": {"riskPerTradeUsd": 0.6}}},
                {"botId": "trend_runner", "config": {"risk": {"riskPerTradeUsd": 0.3}}},
            ],
            updated_by="hermes",
            reason="batch",
        )
    assert eng.config("mm_hunter")[1] == rev_before
    assert eng.config("trend_runner")[1] == 1
    _ = base


def test_risk_loosened_detects_every_weaker_setting() -> None:
    from app.pybots.config import default_config
    from app.pybots.orchestrator import risk_loosened

    old = validate_config(
        "mm_hunter",
        {
            **default_config("mm_hunter"),
            "risk": {**default_config("mm_hunter")["risk"], "maxLot": 0.01},
        },
    ).risk
    raw = default_config("mm_hunter")
    raw["risk"].update(
        {
            "maxLot": 0.05,
            "maxOpenPositions": 3,
            "maxDailyLossUsd": 3.0,
            "riskPerTradeUsd": 0.9,
            "enableDailyLossHalt": False,
            "dailyHaltAppliesToExecutionModes": ["demo_sim"],
        }
    )
    new = validate_config("mm_hunter", raw).risk
    found = " | ".join(risk_loosened(old, new))
    for key in (
        "maxDailyLossUsd",
        "enableDailyLossHalt",
        "dailyHaltAppliesToExecutionModes",
        "riskPerTradeUsd",
        "maxLot",
        "maxOpenPositions",
    ):
        assert key in found, key
    assert risk_loosened(new, old) == [] or "maxLot" not in " ".join(risk_loosened(new, old))


def test_loosening_is_free_for_shadow_and_demo(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    _start(rt, "mm_hunter", "demo_sim")
    out = eng.update_config(
        "mm_hunter", {"risk": {"riskPerTradeUsd": 0.9}}, reason="demo", updated_by="hermes"
    )
    assert out["diff"]


def test_mode_cannot_change_through_put_config(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        r = c.put(
            f"{BASE}/mm_hunter/config",
            json={
                "updatedBy": "hermes",
                "reason": "coba",
                "config": {
                    "executionMode": "live",
                    "enabled": True,
                    "risk": {"maxTradesPerHour": 5},
                },
            },
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ignored"]["keys"] == ["executionMode", "enabled"]
        d = c.get(f"{BASE}/mm_hunter?fields=executionMode,enabled").json()
        assert d["executionMode"] == "shadow" and d["enabled"] is False


def test_pause_status_and_resume_all_with_confirmation(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        assert c.get(f"{BASE}/pause-status").json()["anyPaused"] is False
        assert c.post(f"{BASE}/pause-all", json={"reason": "uji"}).status_code == 200
        st = c.get(f"{BASE}/pause-status").json()
        assert st["allPaused"] is True and st["note"]
        r = c.post(f"{BASE}/resume-all", json={"reason": "lanjut"})
        assert r.status_code == 409 and r.json()["code"] == "confirmation_required"
        r = c.post(f"{BASE}/resume-all", json={"reason": "lanjut", "confirm": True})
        assert r.status_code == 200 and sorted(r.json()["resumed"]) == [
            "hyper_scalper",
            "mm_hunter",
            "trend_runner",
        ]
        assert c.get(f"{BASE}/pause-status").json()["anyPaused"] is False


def test_pause_state_survives_engine_restart(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    rt.pybots.pause_all(by="t", reason="x")
    from app.pybots.orchestrator import PyBotsEngine

    fresh = PyBotsEngine(rt)  # a new engine reads the persisted runtime state
    assert fresh.pause_status()["allPaused"] is True


@pytest.mark.asyncio
async def test_exposure_combines_bots_with_net_direction_and_risk(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    rt.pybots.update_config  # noqa: B018 - engine exists
    await _open_side(rt, "mm_hunter", "buy", 1)
    await _open_side(rt, "hyper_scalper", "buy", 2)
    out = await insights.exposure(rt.pybots)
    [xau] = [i for i in out["items"] if i["instrument"] == "XAUUSD"]
    assert xau["longLots"] == pytest.approx(0.02) and xau["netDirection"] == "long"
    assert {o["owner"] for o in xau["owners"]} == {"mm_hunter", "hyper_scalper"}
    assert xau["riskToSlUsd"] == pytest.approx(0.02 * 100 * 2.0 * 1.0, rel=0.05)
    assert out["limits"]["maxCombinedInstrumentRiskUsd"] is not None


def test_history_all_merges_bot_and_coordination_revisions(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        c.put(
            f"{BASE}/coordination",
            json={"oppositeDirectionPolicy": "allow_independent", "reason": "uji"},
        )
        c.put(
            f"{BASE}/mm_hunter/config",
            json={"updatedBy": "hermes", "reason": "a", "config": {"strategy": {"maxAdx": 20}}},
        )
        h = c.get(f"{BASE}/history").json()
        scopes = {i["scope"] for i in h["items"]}
        assert {"coordination", "mm_hunter"} <= scopes
        assert all(
            i["createdAt"].endswith("+00:00") and i["createdAtWib"].endswith("+07:00")
            for i in h["items"]
        )


# ---------------------------------------------------------------------------------------------
# B2 trades, telemetry, audit
# ---------------------------------------------------------------------------------------------


def _closed(
    rt: Any,
    bot: str,
    pnl: float,
    n: int,
    *,
    reason: str = "shadow TP kena",
    mode: str = "demo_sim",
    minutes_ago: int = 0,
    side: str = "buy",
) -> None:
    now = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    for i in range(n):
        rt.pybots.store.insert_position(
            {
                "bot_id": bot,
                "mode": mode,
                "account_key": rt.pybots.bridge.account_key(mode),
                "position_id": f"t-{bot}-{time.time_ns()}-{i}",
                "instrument": "XAUUSD",
                "side": side,
                "volume": 0.01,
                "initial_volume": 0.01,
                "open_price": 3650.0,
                "stop_loss": 3648.0,
                "take_profit": 3654.0,
                "initial_sl": 3648.0,
                "initial_tp": 3654.0,
                "client_order_id": f"c-{time.time_ns()}-{i}",
                "status": "closed",
                "opened_at": (now - timedelta(minutes=3)).isoformat(),
                "closed_at": (now - timedelta(seconds=i)).isoformat(),
                "close_price": 3654.0 if pnl > 0 else 3648.0,
                "close_reason": reason if pnl > 0 else "shadow SL kena",
                "net_pnl_usd": pnl,
                "fees_usd": 0.02,
                "best_price": 3652.0,
                "worst_price": 3649.0,
                "config_revision": 3,
                "regime_json": '{"adxM15": 18.0, "atrRatioM5": 1.0}',
            }
        )


def test_trades_endpoint_pages_and_has_full_detail(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    _closed(rt, "mm_hunter", 1.5, 3)
    _closed(rt, "mm_hunter", -0.5, 2)
    _closed(rt, "trend_runner", 2.0, 1)
    page1 = insights.trades(
        rt.pybots, bot_id="mm_hunter", mode=None, since=None, until=None, limit=2, cursor=None
    )
    assert page1["count"] == 2 and page1["nextCursor"]
    page2 = insights.trades(
        rt.pybots,
        bot_id="mm_hunter",
        mode=None,
        since=None,
        until=None,
        limit=2,
        cursor=page1["nextCursor"],
    )
    page3 = insights.trades(
        rt.pybots,
        bot_id="mm_hunter",
        mode=None,
        since=None,
        until=None,
        limit=2,
        cursor=page2["nextCursor"],
    )
    ids = [t["id"] for p in (page1, page2, page3) for t in p["items"]]
    assert len(ids) == 5 and len(set(ids)) == 5 and page3["nextCursor"] is None
    t = next(x for x in page1["items"] + page2["items"] + page3["items"] if x["netPnlUsd"] > 0)
    assert t["initialTp"] == 3654.0 and t["initialSl"] == 3648.0
    assert t["configRevision"] == 3 and t["durationSeconds"] >= 170
    assert (
        t["netPnlUsd"]
        and t["feesUsd"] == 0.02
        and t["grossPnlUsd"] == pytest.approx(t["netPnlUsd"] + 0.02)
    )
    assert t["mfeR"] == pytest.approx(1.0) and t["maeR"] == pytest.approx(-0.5)
    assert t["exitReason"] == "tp" and t["botName"] == "MM Hunter"
    assert t["openedAt"].endswith("+00:00") and t["openedAtWib"].endswith("+07:00")
    losses = [x for p in (page1, page2, page3) for x in p["items"] if x["netPnlUsd"] < 0]
    assert losses and all(x["exitReason"] == "sl" for x in losses)
    only_tr = insights.trades(
        rt.pybots, bot_id="trend_runner", mode=None, since=None, until=None, limit=10, cursor=None
    )
    assert only_tr["count"] == 1


def test_trades_rest_validates_input(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        assert c.get(f"{BASE}/trades?mode=bogus").status_code == 422
        assert c.get(f"{BASE}/trades?since=bukan-tanggal").status_code == 422
        assert c.get(f"{BASE}/trades?cursor=zzz").status_code == 422
        assert c.get(f"{BASE}/trades?botId=nope").status_code == 404
        ok = c.get(f"{BASE}/trades?limit=5").json()
        assert ok["items"] == [] and ok["nextCursor"] is None


def test_telemetry_breakdowns_custom_window_and_sample_flags(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    _closed(rt, "mm_hunter", 1.0, 25)
    _closed(rt, "mm_hunter", -1.0, 3, side="sell", reason="x")
    out = rt.pybots.telemetry("mm_hunter", None, "24h", breakdown=True, min_sample=20)
    head = out["items"][0]
    bd = head["breakdowns"]
    assert set(bd) >= {
        "session",
        "hourWib",
        "regimeAdx",
        "regimeAtrRatio",
        "direction",
        "exitReason",
        "skipReason",
    }
    assert bd["direction"]["buy"]["sufficientSample"] is True
    assert bd["direction"]["sell"]["sufficientSample"] is False
    assert "jangan menyimpulkan" in bd["direction"]["sell"]["note"]
    ci = bd["direction"]["buy"]["winRateCI95"]
    assert ci and 0 < ci[0] <= bd["direction"]["buy"]["winRate"] <= ci[1] <= 1
    assert bd["regimeAdx"]["adx_low"]["n"] == 28
    # custom window: nothing happened in the future
    since = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    empty = rt.pybots.telemetry("mm_hunter", None, "24h", since=since)
    assert empty["window"] == "custom" and empty["items"][0]["totalTrades"] == 0
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    until = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
    assert (
        rt.pybots.telemetry("mm_hunter", None, "24h", since=past, until=until)["items"][0][
            "totalTrades"
        ]
        == 0
    )
    with pytest.raises(LifecycleError):
        rt.pybots.telemetry("mm_hunter", None, "24h", since="nonsense")


def test_audit_pagination_filters_and_summary(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    st = rt.pybots.store
    for i in range(7):
        st.audit(
            "mm_hunter",
            "SIGNAL_SKIPPED",
            f"s{i}",
            skip_reason="BLOCKED_SPREAD_RATIO",
            instrument="XAUUSD",
        )
    for i in range(3):
        st.audit("mm_hunter", "SIGNAL_SKIPPED", f"c{i}", skip_reason="BLOCKED_COOLDOWN")
    st.audit("hyper_scalper", "SIGNAL_EXECUTED", "ok", instrument="XAUUSD")
    kw: dict[str, Any] = {
        "bot_id": "mm_hunter",
        "instrument": None,
        "event_type": None,
        "skip_reason": "BLOCKED_SPREAD_RATIO",
        "since": None,
        "until": None,
    }
    p1 = insights.audit_page(rt.pybots, limit=3, cursor=None, **kw)
    p2 = insights.audit_page(rt.pybots, limit=3, cursor=p1["nextCursor"], **kw)
    p3 = insights.audit_page(rt.pybots, limit=3, cursor=p2["nextCursor"], **kw)
    ids = [i["id"] for p in (p1, p2, p3) for i in p["items"]]
    assert len(ids) == 7 and len(set(ids)) == 7 and p3["nextCursor"] is None
    assert all(i["skipReason"] == "BLOCKED_SPREAD_RATIO" for p in (p1, p2, p3) for i in p["items"])
    assert p1["items"][0]["createdAt"].endswith("+00:00")
    assert p1["items"][0]["createdAtWib"].endswith("+07:00")
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    none = insights.audit_page(rt.pybots, limit=10, cursor=None, **{**kw, "since": future})
    assert none["items"] == []
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    summ = insights.audit_summary(rt.pybots, since=since, until=None, bot_id=None, window="24h")
    mm = next(b for b in summ["bots"] if b["botId"] == "mm_hunter")
    assert mm["skipReasons"]["BLOCKED_SPREAD_RATIO"] == 7
    assert mm["skipReasons"]["BLOCKED_COOLDOWN"] == 3
    hs = next(b for b in summ["bots"] if b["botId"] == "hyper_scalper")
    assert hs["eventTypes"]["SIGNAL_EXECUTED"] == 1


def test_audit_rest_endpoints(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        c.app.state.runtime.pybots.store.audit(
            "mm_hunter", "SIGNAL_SKIPPED", "x", skip_reason="BLOCKED_COOLDOWN"
        )
        a = c.get(f"{BASE}/audit?skipReason=BLOCKED_COOLDOWN&limit=5").json()
        assert a["count"] == 1 and a["items"][0]["botName"] == "MM Hunter"
        s = c.get(f"{BASE}/audit/summary?window=24h").json()
        assert any(b["skipReasons"].get("BLOCKED_COOLDOWN") for b in s["bots"])
        assert c.get(f"{BASE}/audit/summary?window=9y").status_code == 422
        assert c.get(f"{BASE}/audit?since=bad").status_code == 422


@pytest.mark.asyncio
async def test_blocked_signals_resolve_with_hypothetical_outcome(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    await rt.market_data.publish_tick(_tick("3650.000"))
    q = await eng.hub.quote("XAUUSD")
    assert q is not None
    win = EntrySignal("buy", q.ask, q.ask - 2.0, q.ask + 4.0, "t", bar_ts=11)
    lose = EntrySignal("buy", q.ask, q.ask - 2.0, q.ask + 4.0, "t", bar_ts=12)
    lab.record_blocked(eng, "mm_hunter", "XAUUSD", "demo_sim", win, "BLOCKED_SPREAD_RATIO")
    lab.record_blocked(eng, "mm_hunter", "XAUUSD", "demo_sim", win, "BLOCKED_SPREAD_RATIO")  # dupe
    lab.record_blocked(eng, "mm_hunter", "XAUUSD", "demo_sim", lose, "BLOCKED_SPREAD_RATIO")
    rows = eng.store.virtual_rows(kind="blocked")
    assert len(rows) == 2
    # price runs to the TP: both hypothetical trades win
    await rt.market_data.publish_tick(_tick("3660.000"))
    await eng.hub.quote("XAUUSD")
    assert lab.resolve_virtual(eng) == 2
    rep = lab.blocked_report(
        eng, bot_id="mm_hunter", skip_reason=None, since=None, limit=10, min_sample=1
    )
    [s] = rep["summary"]
    assert s["skipReason"] == "BLOCKED_SPREAD_RATIO" and s["n"] == 2 and s["winRate"] == 1.0
    assert s["expectancyR"] == pytest.approx(2.0, rel=0.05)
    assert s["verdict"] == "filter ini membuang sinyal yang untung"
    assert rep["items"][0]["wouldHaveProfited"] is True
    small = lab.blocked_report(
        eng, bot_id=None, skip_reason=None, since=None, limit=10, min_sample=50
    )
    assert small["summary"][0]["verdict"] == "belum cukup data"


@pytest.mark.asyncio
async def test_blocked_signal_sl_outcome(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    await rt.market_data.publish_tick(_tick("3650.000"))
    q = await eng.hub.quote("XAUUSD")
    assert q is not None
    sig = EntrySignal("sell", q.bid, q.bid + 2.0, q.bid - 4.0, "t", bar_ts=21)
    lab.record_blocked(
        eng, "hyper_scalper", "XAUUSD", "demo_sim", sig, "BLOCKED_CONFLICT_DIRECTION"
    )
    await rt.market_data.publish_tick(_tick("3655.000"))
    await eng.hub.quote("XAUUSD")
    assert lab.resolve_virtual(eng) == 1
    v = eng.store.virtual_rows(kind="blocked")[0]
    assert v["outcome"] == "sl" and v["r_multiple"] == pytest.approx(-1.0, abs=0.01)


def test_blocked_signals_rest_and_health(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        r = c.get(f"{BASE}/blocked-signals")
        assert r.status_code == 200 and r.json()["summary"] == []
        h = c.get(f"{BASE}/health").json()
        assert h["status"] in ("ok", "degraded") and len(h["bots"]) == 3
        b = h["bots"][0]
        assert {
            "lastCycleAt",
            "lastCycleAgeSeconds",
            "lastError",
            "status",
            "taskAlive",
            "expectedIntervalSeconds",
        } <= set(b)
        assert h["feed"]["status"] in ("ok", "stale", "no_data")
        assert h["nowWib"].endswith("+07:00") and h["now"].endswith("+00:00")


def test_notifications_name_the_bot_for_halt_and_error(tmp_path: Path) -> None:
    import asyncio

    async def go() -> list[dict[str, Any]]:
        rt = _rt(tmp_path)
        sent = _capture_notifications(rt)
        rt.pybots._notify(
            "hyper_scalper",
            "bot_error",
            mode="demo_sim",
            instrument=None,  # noqa: SLF001
            reason="boom",
        )
        rt.pybots._notify(
            "mm_hunter",
            "cooldown_bot_day_halted",
            mode="live",  # noqa: SLF001
            instrument="XAUUSD",
            reason="batas rugi",
            net=-1.6,
        )
        await asyncio.sleep(0)
        return sent

    sent = asyncio.run(go())
    by_event = {p["event"]: p for p in sent}
    assert by_event["bot_error"]["botName"] == "Hyper Scalper"
    assert by_event["bot_error"]["botId"] == "hyper_scalper"
    assert by_event["cooldown_bot_day_halted"]["botName"] == "MM Hunter"
    assert all(p["botName"] != "python_bot" for p in sent)


def test_quote_stats_report_age_percentiles_and_stale_pct(tmp_path: Path) -> None:
    from types import SimpleNamespace

    rt = _rt(tmp_path)
    eng = rt.pybots
    for age, stale in ((100, False), (200, False), (3000, True), (150, False)):
        eng._count_quote(
            "hyper_scalper",
            "XAUUSD",  # noqa: SLF001
            SimpleNamespace(stale=stale, quote=object(), quoteAgeMs=age),
        )
    [s] = insights.quote_stats(eng)["items"]
    assert s["cycles"] == 4 and s["staleBlocked"] == 1 and s["staleBlockedPct"] == 25.0
    assert s["ageMsMax"] == 3000 and s["ageMsP50"] in (150, 200) and s["maxQuoteAgeMs"]


# ---------------------------------------------------------------------------------------------
# B7 sizing + UTC
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sizing_warning_explains_level_and_survives_restart(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    await rt.market_data.publish_tick(_tick("3650.000"))
    q = await eng.hub.quote("XAUUSD")
    assert q is not None
    sig = EntrySignal("buy", q.ask, q.ask - 5.0, q.ask + 8.0, "t", bar_ts=31)  # needs $5 at 0.01
    lab.record_blocked(eng, "mm_hunter", "XAUUSD", "demo_sim", sig, "BLOCKED_MIN_LOT_RISK")
    eng.store.count_skip("mm_hunter", "XAUUSD", "BLOCKED_MIN_LOT_RISK", "demo_sim")
    eng._min_lot_block.clear()  # noqa: SLF001 - as after a restart
    cfg, _ = eng.config("mm_hunter")
    [w] = [x for x in eng.sizing_warnings("mm_hunter", cfg) if x["instrument"] == "XAUUSD"]
    assert w["level"] == "blocked" and w["blockedSignals24h"] == 1
    assert w["lastRequiredRiskUsd"] == pytest.approx(5.0, rel=0.01)
    assert w["lastBlockedAt"] and w["lastBlockedAt"].endswith("+00:00")
    assert "lot minimum" in w["levelReason"]
    assert w["suggestedRiskPerTradeUsd"] >= 5.0 - 1e-6


def test_stamp_normalises_naive_and_adds_wib() -> None:
    out = _stamp(
        {"a": {"createdAt": "2026-01-01T00:00:00", "x": [{"closedAt": "2026-01-01T10:00:00Z"}]}}
    )
    assert out["a"]["createdAt"] == "2026-01-01T00:00:00+00:00"
    assert out["a"]["createdAtWib"] == "2026-01-01T07:00:00+07:00"
    assert out["a"]["x"][0]["closedAtWib"] == "2026-01-01T17:00:00+07:00"


def test_detail_timestamps_are_explicit_utc(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        c.app.state.runtime.pybots.store.update_state(
            "mm_hunter", last_cycle_at="2026-02-02T03:04:05"
        )
        d = c.get(f"{BASE}/mm_hunter?includeSchema=false").json()
        assert d["lastCycleAt"] == "2026-02-02T03:04:05+00:00"
        assert d["lastCycleAtWib"] == "2026-02-02T10:04:05+07:00"


# ---------------------------------------------------------------------------------------------
# B5 instruments, accounts, sessions, blackouts
# ---------------------------------------------------------------------------------------------


def test_overrides_reach_strategy_and_management_with_clear_effective_view(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    eng.update_config(
        "mm_hunter",
        {
            "instrumentOverrides": {
                "XAUUSD": {"maxAdx": 22, "beEnabled": True, "riskPerTradeUsd": 0.4}
            },
            "accountProfileOverrides": {"standard_cent": {"maxAdx": 18, "trailEnabled": True}},
        },
        reason="override",
        updated_by="hermes",
    )
    v = eng.effective_view("mm_hunter", "XAUUSD", "raw_spread")
    assert v["effective"]["strategy"]["maxAdx"] == 22
    assert v["effective"]["management"]["beEnabled"] is True
    assert v["effective"]["risk"]["riskPerTradeUsd"] == 0.4
    assert [x["layer"] for x in v["layersApplied"]] == ["instrumentOverrides.XAUUSD"]
    cent = eng.effective_view("mm_hunter", "XAUUSD", "standard_cent")
    # instrument layer wins over the account profile layer
    assert cent["effective"]["strategy"]["maxAdx"] == 22
    assert cent["effective"]["management"]["trailEnabled"] is True
    assert [x["layer"] for x in cent["layersApplied"]] == [
        "accountProfileOverrides.standard_cent",
        "instrumentOverrides.XAUUSD",
    ]
    with pytest.raises(ConfigError):
        eng.update_config(
            "mm_hunter",
            {"instrumentOverrides": {"XAUUSD": {"maxAdx": 999}}},
            reason="bad",
            updated_by="hermes",
        )
    with pytest.raises(ConfigError):  # hard rules cannot be loosened through an override
        eng.update_config(
            "mm_hunter",
            {"instrumentOverrides": {"XAUUSD": {"requireSL": False}}},
            reason="bad",
            updated_by="hermes",
        )


def test_account_binding_blocks_other_accounts_and_cent_units_show(tmp_path: Path) -> None:
    import asyncio

    rt = _rt(tmp_path)
    eng = rt.pybots
    _start(rt, "mm_hunter", "demo_sim")
    info = eng.account_info()
    assert info["key"] and info["usdToAccountUnit"] in (1, 100)
    eng.update_config(
        "mm_hunter", {"accountKey": "some-other-account"}, reason="bind", updated_by="hermes"
    )
    out = asyncio.run(
        eng._scan(
            "mm_hunter",
            "XAUUSD",
            eng._state("mm_hunter"),  # noqa: SLF001
            dry_run=True,
        )
    )
    assert out["skipReason"] == "BLOCKED_ACCOUNT_MISMATCH"
    assert out["skipPayload"]["boundAccountKey"] == "some-other-account"
    eng.update_config(
        "mm_hunter", {"accountKey": info["key"]}, reason="bind ok", updated_by="hermes"
    )
    out = asyncio.run(
        eng._scan(
            "mm_hunter",
            "XAUUSD",
            eng._state("mm_hunter"),  # noqa: SLF001
            dry_run=True,
        )
    )
    assert out["skipReason"] != "BLOCKED_ACCOUNT_MISMATCH"


def test_contract_specs_endpoint_is_read_not_assumed(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        r = c.get(f"{BASE}/instruments/specs?instrument=XAUUSD").json()
        [x] = r["items"]
        assert x["contractSize"] == 100.0 and x["volumeMin"] == 0.01
        assert x["pipSize"] == pytest.approx(0.1) and x["tickValueUsdPerLot"] > 0
        assert "marketHours" in x and x["lotUnit"]
        allx = c.get(f"{BASE}/instruments/specs").json()["items"]
        assert {i["instrument"] for i in allx} >= {"XAUUSD", "EURUSD"}


def test_weekday_sessions_and_rollover_blackout_windows() -> None:
    mon, sat = 0, 5
    assert in_windows(900, ["Mon-Fri 13:00-23:30"], mon)
    assert not in_windows(900, ["Mon-Fri 13:00-23:30"], sat)
    assert in_windows(900, ["13:00-23:30"], sat)  # no day prefix: every day (compatible)
    assert in_windows(30, ["Fri 22:00-02:00"], 5)  # after-midnight part belongs to Friday's window
    assert not in_windows(30, ["Fri 22:00-02:00"], 4)
    with pytest.raises(ConfigError):
        cfg = {"filters": {"blackoutWindowsWib": ["Funday 01:00-02:00"]}}
        from app.pybots.config import default_config

        raw = default_config("mm_hunter")
        raw["filters"].update(cfg["filters"])
        validate_config("mm_hunter", raw)
    from app.pybots.config import default_config

    raw = default_config("mm_hunter")
    raw["filters"]["blackoutWindowsWib"] = ["04:55-05:10", "Mon-Fri 19:25-19:40"]
    raw["filters"]["allowedSessionsWib"] = {"XAUUSD": ["Mon-Fri 13:00-23:30"]}
    assert validate_config("mm_hunter", raw).filters.blackoutWindowsWib[0] == "04:55-05:10"


def test_manual_blackout_calendar_crud_and_matching(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        now = datetime.now(UTC)
        body = {
            "label": "NFP",
            "startAt": (now - timedelta(minutes=5)).isoformat(),
            "endAt": (now + timedelta(minutes=30)).isoformat(),
            "botIds": ["hyper_scalper"],
            "instruments": ["XAUUSD"],
            "updatedBy": "owner",
        }
        r = c.post(f"{BASE}/blackouts", json=body)
        assert r.status_code == 200, r.text
        bid = r.json()["id"]
        eng = c.app.state.runtime.pybots
        assert insights.active_manual_blackout(eng, "hyper_scalper", "XAUUSD")["label"] == "NFP"
        assert insights.active_manual_blackout(eng, "mm_hunter", "XAUUSD") is None
        assert insights.active_manual_blackout(eng, "hyper_scalper", "EURUSD") is None
        bad = c.post(f"{BASE}/blackouts", json={**body, "endAt": body["startAt"]})
        assert bad.status_code == 422
        assert len(c.get(f"{BASE}/blackouts").json()["items"]) == 1
        assert c.delete(f"{BASE}/blackouts/{bid}").status_code == 200
        assert c.delete(f"{BASE}/blackouts/{bid}").status_code == 404
        assert insights.active_manual_blackout(eng, "hyper_scalper", "XAUUSD") is None


# ---------------------------------------------------------------------------------------------
# B3 mandates
# ---------------------------------------------------------------------------------------------


def _mandate(c: Any, **over: Any) -> dict[str, Any]:
    body = {
        "botIds": ["mm_hunter"],
        "parameters": [
            {"path": "strategy.maxAdx", "min": 15, "max": 30},
            {"path": "risk.maxTradesPerHour", "min": 2, "max": 8},
        ],
        "maxChangesPerDay": 3,
        "minIntervalSeconds": 0,
        "expiresAt": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
        "approvedBy": "owner",
        **over,
    }
    r = c.post(f"{BASE}/mandates", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _agent_put(c: Any, bot: str, config: dict[str, Any], **extra: Any) -> Any:
    return c.put(
        f"{BASE}/{bot}/config",
        json={
            "updatedBy": "hermes",
            "reason": "tuning",
            "config": config,
            "viaAgent": True,
            **extra,
        },
    )


def test_mandates_default_off_agent_unchanged_until_policy_on(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        assert c.get(f"{BASE}/mandates").json() == {
            "policy": {"requireMandateForAgent": False},
            "items": [],
        }
        assert _agent_put(c, "mm_hunter", {"strategy": {"maxAdx": 20}}).status_code == 200
        r = c.put(f"{BASE}/mandates/policy", json={"requireMandateForAgent": True})
        assert r.json()["requireMandateForAgent"] is True
        denied = _agent_put(c, "mm_hunter", {"strategy": {"maxAdx": 21}})
        assert denied.status_code == 403 and denied.json()["code"] == "mandate_required"
        # a human (viaAgent false) is never blocked by the policy
        human = c.put(
            f"{BASE}/mm_hunter/config",
            json={"updatedBy": "owner", "reason": "manual", "config": {"strategy": {"maxAdx": 22}}},
        )
        assert human.status_code == 200


def test_mandate_bounds_expiry_pace_and_pause(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        m = _mandate(c, maxChangesPerDay=2)
        mid = m["id"]
        assert m["status"] == "active" and m["expiresAtWib"].endswith("+07:00")
        ok = _agent_put(c, "mm_hunter", {"strategy": {"maxAdx": 20}}, mandateId=mid)
        assert ok.status_code == 200 and ok.json()["mandateId"] == mid
        out = _agent_put(c, "mm_hunter", {"strategy": {"maxAdx": 40}}, mandateId=mid)
        assert out.status_code == 403 and "batas atas" in out.json()["title"]
        unknown = _agent_put(c, "mm_hunter", {"strategy": {"minSweepAtr": 0.2}}, mandateId=mid)
        assert unknown.status_code == 403 and "tidak termasuk" in unknown.json()["title"]
        wrong_bot = _agent_put(c, "trend_runner", {"risk": {"maxTradesPerHour": 5}}, mandateId=mid)
        assert wrong_bot.status_code == 403 and "tidak mencakup" in wrong_bot.json()["title"]
        assert (
            _agent_put(c, "mm_hunter", {"strategy": {"maxAdx": 21}}, mandateId=mid).status_code
            == 200
        )
        limit = _agent_put(c, "mm_hunter", {"strategy": {"maxAdx": 22}}, mandateId=mid)
        assert limit.status_code == 403 and "24 jam" in limit.json()["title"]
        got = c.get(f"{BASE}/mandates/{mid}").json()
        assert got["usage"]["changes24h"] == 2
        # denials and changes are audited with the mandate id
        rows = c.get(f"{BASE}/audit?eventType=MANDATE_DENIED&botId=mm_hunter").json()["items"]
        assert rows and rows[0]["payload"]["mandateId"] == mid
        chg = c.get(f"{BASE}/audit?eventType=MANDATE_CHANGE").json()["items"]
        assert len(chg) == 2
        cfg_audit = c.get(f"{BASE}/audit?eventType=CONFIG_CHANGED&botId=mm_hunter").json()["items"]
        assert any((r["payload"] or {}).get("mandateId") == mid for r in cfg_audit)
        # pausing stops it and is persisted
        assert (
            c.post(f"{BASE}/mandates/{mid}/pause", json={"updatedBy": "hermes"}).status_code == 200
        )
        paused = _agent_put(c, "mm_hunter", {"strategy": {"maxAdx": 19}}, mandateId=mid)
        assert paused.status_code == 403 and "paused" in paused.json()["title"]
        assert c.post(f"{BASE}/mandates/{mid}/resume", json={}).json()["status"] == "active"
        assert c.post(f"{BASE}/mandates/pause-all", json={}).json()["paused"] == [mid]
        assert c.get(f"{BASE}/mandates/{mid}").json()["status"] == "paused"
        assert c.post(f"{BASE}/mandates/{mid}/revoke", json={}).json()["status"] == "revoked"


def test_mandate_expiry_forbidden_paths_and_dry_run(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        r = c.post(
            f"{BASE}/mandates",
            json={
                "botIds": ["mm_hunter"],
                "parameters": [{"path": "strategy.maxAdx", "min": 1, "max": 9}],
                "expiresAt": past,
            },
        )
        assert r.status_code == 422
        far = (datetime.now(UTC) + timedelta(days=90)).isoformat()
        r = c.post(
            f"{BASE}/mandates",
            json={
                "botIds": ["mm_hunter"],
                "parameters": [{"path": "strategy.maxAdx", "min": 1, "max": 9}],
                "expiresAt": far,
            },
        )
        assert r.status_code == 422
        for path in (
            "risk.requireSL",
            "filters.allowPendingOrders",
            "risk.enableDailyLossHalt",
            "executionMode",
        ):
            r = c.post(
                f"{BASE}/mandates",
                json={
                    "botIds": ["mm_hunter"],
                    "parameters": [{"path": path, "allowed": [True]}],
                    "expiresAt": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
                },
            )
            assert r.status_code == 422, path
        m = _mandate(c)
        eng = c.app.state.runtime.pybots
        body = next(x for x in eng.store.mandates() if x["id"] == m["id"])
        eng.store.save_mandate(
            m["id"],
            {
                **{
                    k: v
                    for k, v in body.items()
                    if k not in ("id", "status", "approvedBy", "createdAt", "updatedAt")
                },
                "expiresAt": past,
            },
            "active",
            "owner",
        )
        exp = _agent_put(c, "mm_hunter", {"strategy": {"maxAdx": 20}}, mandateId=m["id"])
        assert exp.status_code == 403 and "expired" in exp.json()["title"]
        assert c.get(f"{BASE}/mandates/{m['id']}").json()["status"] == "expired"
        extended = c.post(
            f"{BASE}/mandates/{m['id']}/extend",
            json={"expiresAt": (datetime.now(UTC) + timedelta(days=1)).isoformat()},
        ).json()
        assert extended["status"] == "active"
        dry = c.put(
            f"{BASE}/mm_hunter/config/validate",
            json={
                "updatedBy": "hermes",
                "reason": "x",
                "config": {"strategy": {"maxAdx": 24}},
                "viaAgent": True,
                "mandateId": m["id"],
            },
        )
        assert dry.status_code == 200 and dry.json()["mandate"]["violations"] == []
        assert c.get(f"{BASE}/mm_hunter?fields=configRevision").json()["configRevision"] == 1


def test_mandate_trigger_min_trades_and_batch(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        m = _mandate(
            c,
            minTradesSinceLastChange=3,
            botIds=["mm_hunter", "trend_runner"],
            parameters=[{"path": "risk.maxTradesPerHour", "min": 2, "max": 8}],
        )
        mid = m["id"]
        rt = c.app.state.runtime
        assert (
            _agent_put(c, "mm_hunter", {"risk": {"maxTradesPerHour": 5}}, mandateId=mid).status_code
            == 403
        )  # no closed trades yet
        _closed(rt, "mm_hunter", 1.0, 3, minutes_ago=-2)
        ok = _agent_put(c, "mm_hunter", {"risk": {"maxTradesPerHour": 5}}, mandateId=mid)
        assert ok.status_code == 200, ok.text
        # batch by the agent is gated per item and stays atomic
        batch = {
            "items": [
                {"botId": "mm_hunter", "config": {"risk": {"maxTradesPerHour": 5}}},
                {"botId": "trend_runner", "config": {"risk": {"maxTradesPerHour": 5}}},
            ],
            "reason": "b",
            "viaAgent": True,
            "mandateId": mid,
        }
        r = c.post(f"{BASE}/config/batch", json=batch)
        assert r.status_code == 422  # mm_hunter needs 3 more trades since the last change
        assert c.get(f"{BASE}/trend_runner?fields=configRevision").json()["configRevision"] == 1


def test_mandate_stop_condition_pauses_on_losses(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        m = _mandate(c, stopIfNetPnlBelowUsd=-2.0)
        rt = c.app.state.runtime
        _insert_loss(rt, "mm_hunter", "demo_sim", -3.0)
        r = _agent_put(c, "mm_hunter", {"strategy": {"maxAdx": 20}}, mandateId=m["id"])
        assert r.status_code == 403 and "syarat berhenti" in r.json()["title"]
        assert c.get(f"{BASE}/mandates/{m['id']}").json()["status"] == "paused"


def test_mandate_covers_coordination_paths(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        m = _mandate(
            c,
            parameters=[
                {
                    "path": "coordination.oppositeDirectionPolicy",
                    "allowed": ["block_same_symbol", "allow_different_bot"],
                }
            ],
        )
        r = c.put(
            f"{BASE}/coordination",
            json={
                "oppositeDirectionPolicy": "allow_independent",
                "viaAgent": True,
                "mandateId": m["id"],
                "reason": "x",
            },
        )
        assert r.status_code == 403 and "diizinkan" in r.json()["title"]
        r = c.put(
            f"{BASE}/coordination",
            json={
                "oppositeDirectionPolicy": "allow_different_bot",
                "viaAgent": True,
                "mandateId": m["id"],
                "reason": "x",
            },
        )
        assert r.status_code == 200 and r.json()["revision"] >= 2


# ---------------------------------------------------------------------------------------------
# B6 experiments, presets, backtest
# ---------------------------------------------------------------------------------------------


def _fake_entry(ctx: Any) -> EntrySignal | Skip:
    """Deterministic strategy: needs maxAdx > 30 to fire; entry every bar."""
    if float(ctx.cfg.strategy.maxAdx) <= 30:
        return Skip("BLOCKED_HOSTILE_REGIME", "adx")
    q = ctx.regime.quote
    px = q.ask
    return EntrySignal("buy", px, px - 0.4, px + 0.8, "fake", int(ctx.now_ts // 60))


@pytest.mark.asyncio
async def test_shadow_compare_runs_candidate_next_to_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.pybots.strategies import StrategyContext

    monkeypatch.setitem(lab.ENTRY, "mm_hunter", _fake_entry)
    rt = _rt(tmp_path)
    eng = rt.pybots
    exp = lab.create_experiment(
        eng, "mm_hunter", "adx lebih longgar", {"strategy": {"maxAdx": 40}}, "hermes"
    )
    assert exp["status"] == "running" and exp["variants"]["candidate"]["signals"] == 0
    await rt.market_data.publish_tick(_tick("3650.000"))
    regime = await eng.regime.snapshot("XAUUSD")
    cfg, _ = eng.config("mm_hunter")
    from app.pybots.config import effective_config

    for i in range(3):
        ctx = StrategyContext(
            "XAUUSD",
            effective_config(cfg, "XAUUSD", None),
            regime,
            now_ts=1000.0 + 60 * i,
            positions=[],
        )
        active = _fake_entry(ctx)  # active config (maxAdx 26) -> Skip
        assert isinstance(active, Skip)
        lab.shadow_experiments(eng, "mm_hunter", "XAUUSD", ctx, active)
        lab.shadow_experiments(eng, "mm_hunter", "XAUUSD", ctx, active)  # deduped per bar
    rep = lab.experiment_report(eng, exp["id"], min_sample=1)
    assert rep["variants"]["active"]["signals"] == 0
    assert rep["variants"]["candidate"]["signals"] == 3
    q = await eng.hub.quote("XAUUSD")
    assert q is not None
    await rt.market_data.publish_tick(_tick("3652.000"))  # +2.0: candidate TP (0.8) hit
    await eng.hub.quote("XAUUSD")
    assert lab.resolve_virtual(eng) == 3
    rep = lab.experiment_report(eng, exp["id"], min_sample=1)
    c = rep["variants"]["candidate"]
    assert c["n"] == 3 and c["winRate"] == 1.0 and c["expectancyR"] > 1.0
    assert rep["comparison"]["ready"] is False  # active has no sample: not comparable yet
    stopped = lab.stop_experiment(eng, exp["id"], "hermes")
    assert stopped["status"] == "stopped"
    assert (
        lab.experiment_report(eng, exp["id"])["variants"]["candidate"]["sufficientSample"] is False
    )


def test_experiments_rest_validates_candidate_and_limits(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        bad = c.post(
            f"{BASE}/mm_hunter/experiments",
            json={"name": "x", "config": {"strategy": {"maxAdx": "banyak"}}},
        )
        assert bad.status_code == 422 and bad.json()["errors"]
        ok = c.post(
            f"{BASE}/mm_hunter/experiments",
            json={"name": "x", "config": {"strategy": {"maxAdx": 20}}},
        )
        assert ok.status_code == 200, ok.text
        eid = ok.json()["id"]
        lst = c.get(f"{BASE}/mm_hunter/experiments").json()["items"]
        assert [e["id"] for e in lst] == [eid]
        assert c.get(f"{BASE}/mm_hunter/experiments").json()["items"][0]["note"]
        assert c.post(f"{BASE}/mm_hunter/experiments/{eid}/stop").json()["status"] == "stopped"
        assert c.post(f"{BASE}/mm_hunter/experiments/nope/stop").status_code == 404


def test_presets_versioning_apply_and_delete(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        p1 = c.post(
            f"{BASE}/presets",
            json={
                "name": "conservative",
                "botId": "mm_hunter",
                "config": {"strategy": {"maxAdx": 18}},
                "description": "ketat",
            },
        ).json()
        p2 = c.post(
            f"{BASE}/presets",
            json={
                "name": "conservative",
                "botId": "mm_hunter",
                "config": {"strategy": {"maxAdx": 16}},
            },
        ).json()
        assert (p1["version"], p2["version"]) == (1, 2)
        listed = c.get(f"{BASE}/presets").json()["items"]
        assert len(listed) == 1 and listed[0]["version"] == 2
        assert len(c.get(f"{BASE}/presets?allVersions=true").json()["items"]) == 2
        bad = c.post(
            f"{BASE}/presets",
            json={"name": "rusak", "botId": "mm_hunter", "config": {"strategy": {"maxAdx": 9999}}},
        )
        assert bad.status_code == 422
        r = c.post(
            f"{BASE}/presets/conservative/apply",
            json={"botId": "mm_hunter", "version": 1, "updatedBy": "hermes", "reason": "pakai v1"},
        )
        assert r.status_code == 200 and r.json()["preset"] == {"name": "conservative", "version": 1}
        assert r.json()["activeConfig"]["strategy"]["maxAdx"] == 18
        wrong = c.post(
            f"{BASE}/presets/conservative/apply", json={"botId": "trend_runner", "reason": "x"}
        )
        assert wrong.status_code == 422
        assert (
            c.post(
                f"{BASE}/presets/ghost/apply", json={"botId": "mm_hunter", "reason": "x"}
            ).status_code
            == 404
        )
        assert c.delete(f"{BASE}/presets/conservative").status_code == 200
        assert c.get(f"{BASE}/presets").json()["items"] == []
        assert c.delete(f"{BASE}/presets/conservative").status_code == 404


def _history_bars(n: int, tf: int, start: float, drift: float = 0.0) -> list[Bar]:
    end = int(time.time()) // tf * tf - tf
    out: list[Bar] = []
    for i in range(n):
        t = end - (n - 1 - i) * tf
        base = start + drift * i + 1.5 * ((i % 7) - 3) / 3
        out.append(Bar(t, base, base + 0.6, base - 0.6, base + 0.2, 100))
    return out


@pytest.mark.asyncio
async def test_backtest_replays_candidate_without_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(lab.ENTRY, "mm_hunter", _fake_entry)
    rt = _rt(tmp_path)
    eng = rt.pybots
    for tf, sec, n in (
        ("M1", 60, 400),
        ("M5", 300, 300),
        ("M15", 900, 300),
        ("H1", 3600, 200),
        ("H4", 14400, 120),
    ):
        eng.hub.seed_candles("XAUUSD", tf, _history_bars(n, sec, 3600.0))
    rev = eng.config("mm_hunter")[1]
    none = await lab.backtest(
        eng,
        "mm_hunter",
        patch={},
        instrument="XAUUSD",
        from_ts=None,
        to_ts=None,
        assumed_spread=0.2,
        max_hold_minutes=30,
    )
    assert none["trades"] == 0 and none["skipReasonBreakdown"]  # default maxAdx 26: fake skips
    res = await lab.backtest(
        eng,
        "mm_hunter",
        patch={"strategy": {"maxAdx": 40}},
        instrument="XAUUSD",
        from_ts=None,
        to_ts=None,
        assumed_spread=0.2,
        max_hold_minutes=30,
    )
    assert res["trades"] > 5 and res["summary"]["n"] == res["trades"]
    assert set(res["outcomes"]) == {"tp", "sl", "timeout"}
    assert sum(res["outcomes"].values()) == res["trades"]
    assert res["limitations"] and res["coverage"]["m1Bars"] == 400
    assert res["assumedSpread"] == 0.2 and res["candidatePatch"] == {"strategy": {"maxAdx": 40}}
    again = await lab.backtest(
        eng,
        "mm_hunter",
        patch={"strategy": {"maxAdx": 40}},
        instrument="XAUUSD",
        from_ts=None,
        to_ts=None,
        assumed_spread=0.2,
        max_hold_minutes=30,
    )
    assert again["summary"] == res["summary"]  # deterministic
    assert eng.config("mm_hunter")[1] == rev  # config untouched
    assert eng.store.open_positions() == [] and eng.store.closed_positions() == []
    # range outside the available data yields no trades but a clear coverage block
    far = datetime.now(UTC) - timedelta(days=30)
    empty = await lab.backtest(
        eng,
        "mm_hunter",
        patch={"strategy": {"maxAdx": 40}},
        instrument="XAUUSD",
        from_ts=far - timedelta(days=1),
        to_ts=far,
        assumed_spread=0.2,
        max_hold_minutes=30,
    )
    assert empty["trades"] == 0


def test_backtest_rest_rejects_bad_candidate(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        r = c.post(f"{BASE}/mm_hunter/backtest", json={"config": {"strategy": {"maxAdx": "x"}}})
        assert r.status_code == 422 and r.json()["errors"]
        r = c.post(f"{BASE}/mm_hunter/backtest", json={"fromTs": "kemarin"})
        assert r.status_code == 422
        r = c.post(f"{BASE}/ghost/backtest", json={})
        assert r.status_code == 404


def test_capabilities_lists_new_surface(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        cap = c.get(f"{BASE}/capabilities").json()
        text = " ".join(cap["endpoints"])
        for needle in (
            "/trades",
            "/health",
            "/audit/summary",
            "/blocked-signals",
            "/mandates",
            "/presets",
            "/blackouts",
            "/instruments/specs",
            "/backtest",
            "/experiments",
            "/coordination/exposure",
            "/pause-status",
            "/resume-all",
            "/effective-config",
            "/history",
            "/quote-stats",
        ):
            assert needle in text, needle
        assert cap["features"]["mandates"]["defaultEnabled"] is False
        _ = _flat_bars, _signal, _open_demo
