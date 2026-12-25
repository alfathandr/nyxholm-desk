"""Backtest metrics, AI replay gate/controller, diagnostics, storage/sync/recorder and API."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.backtest.api import build_backtest_router
from app.backtest.bars import Bar, complete_frames
from app.backtest.broker import BrokerConfig
from app.backtest.engine import BacktestEngine, EngineConfig
from app.backtest.metrics import compare_summaries, compute_report, max_drawdown
from app.backtest.recorder import SnapshotRecorder
from app.backtest.replay import (
    AiReplayRunner,
    GateConfig,
    PriorityGate,
    ReplayController,
    parse_llm_decision,
)
from app.backtest.risk import RiskConfig
from app.backtest.service import BacktestService
from app.backtest.storage import MarketStore
from app.backtest.sync import CandleSync, find_gaps
from tests.test_backtest_engine import T0, synth_m1


def _trade(group, side, net, risk, session="asia", ts=T0, reason="TP_HIT", comm=0.0):
    return {
        "ticket": f"{group}-1",
        "groupId": group,
        "side": side,
        "netPnl": net,
        "riskAmount": risk,
        "session": session,
        "openTs": ts,
        "closeTs": ts + 600,
        "exitReason": reason,
        "commission": comm,
        "swap": 0.0,
    }


def test_metrics_on_hand_computed_series():
    trades = [
        _trade("G1", "buy", 20.0, 10.0, comm=1.0),
        _trade("G2", "sell", -10.0, 10.0, session="london", reason="SL_HIT"),
        _trade("G3", "buy", 15.0, 10.0, session="newyork"),
        _trade("G4", "sell", -5.0, 10.0, session="london", reason="SL_HIT"),
    ]
    curve = [(1, 1020.0), (2, 1010.0), (3, 1025.0), (4, 1020.0)]
    r = compute_report(trades, curve, initial_balance=1000.0)
    assert r["trades"] == 4 and r["wins"] == 2 and r["losses"] == 2
    assert r["netPnl"] == pytest.approx(20.0)
    assert r["winrate"] == pytest.approx(50.0)
    assert r["profitFactor"] == pytest.approx(35 / 15, rel=1e-3)
    assert r["expectancyR"] == pytest.approx((2.0 - 1.0 + 1.5 - 0.5) / 4)
    assert r["maxDrawdown"] == pytest.approx(10.0)
    assert r["maxDrawdownPct"] == pytest.approx(10 / 1020 * 100, rel=1e-4)
    assert r["finalBalance"] == pytest.approx(1020.0)
    assert r["bySession"]["london"]["trades"] == 2
    assert r["bySession"]["london"]["netPnl"] == pytest.approx(-15.0)
    assert r["byDirection"]["buy"]["winrate"] == pytest.approx(100.0)
    assert r["exitReasons"] == {"TP_HIT": 2, "SL_HIT": 2}
    assert max_drawdown([(0, 100.0), (1, 50.0), (2, 200.0), (3, 150.0)]) == {
        "maxDrawdown": 50.0,
        "maxDrawdownPct": 50.0,
    }
    cmp = compare_summaries(r, {**r, "netPnl": 40.0, "expectancyR": 0.9})
    assert cmp["metrics"]["netPnl"]["delta"] == pytest.approx(20.0)
    assert cmp["winner"] == "b"


def test_split_position_counts_as_one_trade():
    trades = [
        _trade("G1", "buy", 5.0, 5.0, reason="TP_PARTIAL"),
        _trade("G1", "buy", -1.0, 5.0, reason="SL_HIT"),
    ]
    r = compute_report(trades, [], initial_balance=100.0)
    assert r["trades"] == 1 and r["wins"] == 1
    assert r["expectancyR"] == pytest.approx(0.4)


def _engine(days: int = 10, seed: int = 3) -> BacktestEngine:
    frames = complete_frames({"M1": synth_m1(days * 1440, seed=seed)})
    cfg = EngineConfig(
        broker=BrokerConfig(spread_override=0.2),
        risk=RiskConfig(mode="fixed", fixed_amount=10.0),
        from_ts=T0 + 2 * 86400,
    )
    return BacktestEngine(frames, cfg)


class FakeLlm:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, *, role: str, system_prompt: str, payload: dict) -> dict:
        assert role == "backtrade_replay_agent"
        assert system_prompt
        self.calls.append(payload)
        bid = payload["bid"]
        # future data must never appear in the payload
        assert all(row[0] + 300 <= payload["t"] for row in payload["recentM5"])
        if len(self.calls) == 2 and not payload["positions"]:
            return {
                "content": (
                    f'{{"action": "buy", "sl": {bid - 3}, "tp": {bid + 6}, '
                    f'"planZone": [{bid - 1}, {bid + 1}], "detectedGame": "range", '
                    '"chosenTactic": "fade", "reason": "test"}'
                ),
                "model": "fake-model",
                "usage": {"inputTokens": 100, "outputTokens": 20},
            }
        return {"decision": {"action": "hold", "reason": "wait"}, "usage": {"inputTokens": 50}}


async def test_event_gate_skips_most_bars_and_records_decisions():
    engine = _engine()
    llm = FakeLlm()
    sink: list[dict] = []
    runner = AiReplayRunner(
        engine,
        llm,
        gate=GateConfig(heartbeat_bars=48, zone_atr_k=0.05, vol_mult=3.0),
        priority=PriorityGate(),
        decision_sink=sink.append,
    )
    await runner.run()
    bars = engine.total_bars
    assert bars > 2000
    assert 0 < len(llm.calls) < bars * 0.15
    assert runner.gate.calls == len(llm.calls)
    assert runner.gate.skipped == bars - len(llm.calls)
    assert len(sink) == len(llm.calls)
    assert sink[1]["action"] == "buy" and sink[1]["model"] == "fake-model"
    assert runner.tokens_in >= 100
    assert any(d["action"].startswith("open_") for d in engine.decisions)
    triggers = {d.get("trigger") for d in sink}
    assert "heartbeat" in triggers and "initial" in triggers


async def test_replay_controller_pause_step_and_speed():
    engine = _engine(days=3)
    llm = FakeLlm()
    ctl = ReplayController(paused=True, speed=50)
    assert ctl.speed == 10.0
    runner = AiReplayRunner(engine, llm, controller=ctl, gate=GateConfig(heartbeat_bars=1000))
    task = asyncio.create_task(runner.run())
    await asyncio.sleep(0.05)
    assert ctl.bars_done == 0
    ctl.step(3)
    await asyncio.sleep(0.05)
    assert ctl.bars_done == 3
    ctl.play()
    await asyncio.wait_for(task, 10)
    assert ctl.bars_done == engine.total_bars


async def test_priority_gate_live_calls_go_first():
    gate = PriorityGate()
    order: list[str] = []
    async with gate.high():
        low = asyncio.create_task(_enter(gate.low(), order, "low"))
        high = asyncio.create_task(_enter(gate.high(), order, "high"))
        await asyncio.sleep(0.01)
    await asyncio.gather(low, high)
    assert order == ["high", "low"]


async def _enter(cm, order: list[str], name: str) -> None:
    async with cm:
        order.append(name)


def test_parse_llm_decision_variants():
    assert parse_llm_decision({"action": "SELL", "sl": "2010", "reason": "x"})["side"] == "sell"
    assert parse_llm_decision({"text": 'ok {"action": "wait"}'})["action"] == "hold"
    with pytest.raises(ValueError):
        parse_llm_decision({"action": "teleport"})


def _seed_store(tmp_path, days: int = 8) -> MarketStore:
    store = MarketStore(tmp_path / "market.db")
    m1 = synth_m1(days * 1440, seed=5)
    frames = complete_frames({"M1": m1})
    for tf, bars in frames.items():
        store.upsert_candles("default", "XAUUSD", tf, bars)
    return store


def test_diagnostic_backtest_fields(tmp_path):
    svc = BacktestService(_seed_store(tmp_path))
    out = svc.diagnostic_backtest(
        "XAUUSD",
        12,
        [
            {"side": "buy", "entry": 2000.0, "sl": 1999.5, "tp": 2000.8},
            {"side": "sell", "entryPrice": 2000.0, "stopLoss": 2004.0},
        ],
    )
    for key in (
        "trend",
        "atr",
        "choppinessIndex",
        "whipsawIndex",
        "twoWayRatio",
        "spreadAvg",
        "failedTrades",
        "flagCounts",
        "marketFlags",
    ):
        assert key in out
    assert out["tokens"] == 0
    assert set(out["trend"]) == {"H1", "M15"}
    first = out["failedTrades"][0]
    assert first["slAtrRatio"] is not None and first["spreadTargetRatio"] is not None
    assert "sl_too_tight" in first["flags"]
    assert "spread_heavy" in first["flags"]
    assert out["failedTrades"][1]["spreadTargetRatio"] is not None
    with pytest.raises(ValueError):
        svc.diagnostic_backtest("XAUUSD", 3, [])


async def test_candle_sync_is_incremental_and_detects_gaps(tmp_path):
    store = MarketStore(tmp_path / "m.db")
    bars = synth_m1(300)
    del bars[100:110]  # a 10-minute hole on a Thursday morning
    calls: list[tuple[int, int]] = []

    async def fetch(symbol, timeframe, from_ts, to_ts):
        calls.append((from_ts, to_ts))
        return [
            {"time": b.ts, "open": b.o, "high": b.h, "low": b.lo, "close": b.c, "volume": 5}
            for b in bars
            if from_ts <= b.ts < to_ts
        ]

    sync = CandleSync(store, fetch, max_bars_per_request=100)
    rep = await sync.sync("XAUUSD", "M1", T0, T0 + 300 * 60)
    assert rep.inserted == 290 and rep.requests == 3
    assert [(g.missing_bars, g.kind) for g in rep.gaps] == [(10, "missing")]
    calls.clear()
    rep2 = await sync.sync("XAUUSD", "M1", T0, T0 + 300 * 60)
    assert rep2.inserted == 0 and calls == []  # resumes from last stored bar
    weekend = [b for b in synth_m1(3, t0=T0 + 86400 + 20 * 3600)]  # Fri 20:00 UTC
    weekend[2].ts = T0 + 4 * 86400  # Monday 00:00 UTC
    assert find_gaps(weekend, "M1")[-1].kind == "market_closed"


async def test_snapshot_recorder_stores_null_orderbook(tmp_path):
    store = MarketStore(tmp_path / "m.db")
    rec = SnapshotRecorder(
        store,
        lambda: {"ts": T0, "bid": 2000.0, "ask": 2000.3},
        symbol_fn=lambda: "XAUUSD",
        interval_seconds=5,
    )
    assert rec.interval_seconds == 60
    row = await rec.record_once()
    assert row is not None and row["spread"] == pytest.approx(0.3)
    snaps = store.load_snapshots("default", "XAUUSD", T0 - 1, T0 + 1)
    assert snaps[0]["orderbookImbalance"] is None and snaps[0]["whaleWalls"] is None

    async def async_snap():
        return {"bid": 2001.0, "ask": 2001.2, "orderbookImbalance": 0.3, "whaleWalls": [1]}

    rec2 = SnapshotRecorder(store, async_snap, symbol_fn=lambda: "XAUUSD")
    rec2.start()
    await asyncio.sleep(0.05)
    await rec2.stop()
    assert rec2.recorded == 1 and store.snapshot_count("default", "XAUUSD") == 2


def _wait_done(client: TestClient, run_id: str) -> dict:
    deadline = time.time() + 30
    while time.time() < deadline:
        body = client.get(f"/v1/trading/backtest/reports/{run_id}").json()
        if body["status"] in ("done", "failed", "cancelled"):
            return body
        time.sleep(0.05)
    raise AssertionError("backtest did not finish")


def test_api_router_end_to_end(tmp_path):
    store = _seed_store(tmp_path)
    app = FastAPI()
    app.include_router(build_backtest_router(BacktestService(store)))
    base = {
        "symbol": "XAUUSD",
        "fromTs": T0 + 3 * 86400,
        "toTs": T0 + 8 * 86400,
        "strategy": "ema_pullback",
        "strategyParams": {"require_h1": False},
        "spreadOverride": 0.2,
        "accountType": "raw_spread",
        "risk": {"mode": "fixed", "fixedAmount": 10},
    }
    with TestClient(app) as client:
        r1 = client.post("/v1/trading/backtest/runs", json=base)
        assert r1.status_code == 202, r1.text
        run_a = _wait_done(client, r1.json()["id"])
        assert run_a["status"] == "done", run_a["error"]
        assert run_a["source"] == "backtest"
        assert run_a["summary"]["bars"] > 1000
        assert run_a["summary"]["orderBookCoverage"] == 0.0
        assert run_a["equity"] and isinstance(run_a["trades"], list)
        assert all("exitReason" in t for t in run_a["trades"])

        r2 = client.post(
            "/v1/trading/backtest/runs",
            json={**base, "ratchet": {"enabled": True}, "profileKey": "exness-raw-spread"},
        )
        run_b = _wait_done(client, r2.json()["id"])
        assert run_b["status"] == "done"

        listing = client.get("/v1/trading/backtest/reports").json()["items"]
        assert {run_a["id"], run_b["id"]} <= {r["id"] for r in listing}
        cmp = client.post(
            "/v1/trading/backtest/compare", json={"a": run_a["id"], "b": run_b["id"]}
        ).json()
        assert set(cmp["metrics"]) >= {"netPnl", "winrate", "maxDrawdownPct"}

        cov = client.get("/v1/trading/backtest/data-coverage?symbol=XAUUSD").json()
        assert {row["timeframe"] for row in cov["timeframes"]} == {"M1", "M5", "M15", "H1", "H4"}

        bad = client.post("/v1/trading/backtest/runs", json={**base, "toTs": base["fromTs"]})
        assert bad.status_code == 422
        no_llm = client.post("/v1/trading/backtest/runs", json={**base, "mode": "ai_replay"})
        assert no_llm.status_code == 400
        assert client.get("/v1/trading/backtest/reports/nope").status_code == 404
        assert client.post("/v1/trading/backtest/runs/nope/cancel").status_code == 404
        ctl = client.post(
            f"/v1/trading/backtest/replay/{run_a['id']}/control", json={"action": "pause"}
        )
        assert ctl.status_code == 404
        done_cancel = client.post(f"/v1/trading/backtest/runs/{run_a['id']}/cancel")
        assert done_cancel.json()["status"] == "done"


def test_api_ai_replay_run_with_control(tmp_path):
    store = _seed_store(tmp_path, days=5)
    llm = FakeLlm()
    svc = BacktestService(store, llm_invoke=llm, priority=PriorityGate())
    app = FastAPI()
    app.include_router(build_backtest_router(svc))
    with TestClient(app) as client:
        res = client.post(
            "/v1/trading/backtest/runs",
            json={
                "mode": "ai_replay",
                "fromTs": T0 + 3 * 86400,
                "toTs": T0 + 4 * 86400,
                "spreadOverride": 0.2,
                "replay": {"paused": True, "heartbeatBars": 24},
            },
        )
        assert res.status_code == 202, res.text
        run_id = res.json()["id"]
        step = client.post(
            f"/v1/trading/backtest/replay/{run_id}/control", json={"action": "step", "value": 2}
        )
        assert step.status_code == 200
        speed = client.post(
            f"/v1/trading/backtest/replay/{run_id}/control", json={"action": "speed", "value": 4}
        )
        assert speed.json()["speed"] == 4.0
        client.post(f"/v1/trading/backtest/replay/{run_id}/control", json={"action": "play"})
        run = _wait_done(client, run_id)
        assert run["status"] == "done", run["error"]
        assert run["summary"]["llmCalls"] == len(llm.calls)
        assert run["summary"]["gateSkipped"] > run["summary"]["llmCalls"]
        assert len(run["decisions"]) == len(llm.calls)


def test_cancel_running_fast_backtest(tmp_path):
    store = _seed_store(tmp_path, days=8)

    async def scenario() -> dict:
        svc = BacktestService(store)
        run = await svc.create_run(
            {"fromTs": T0 + 3 * 86400, "toTs": T0 + 8 * 86400, "spreadOverride": 0.2},
            start=False,
        )
        svc.cancel(run["id"])
        return svc.get_run(run["id"])

    assert asyncio.run(scenario())["status"] == "cancelled"


def test_cancel_started_run_and_snapshot_index_point_in_time(tmp_path):
    from app.backtest.cursor import SnapshotIndex

    store = _seed_store(tmp_path, days=8)

    async def scenario() -> dict:
        svc = BacktestService(store)
        run = await svc.create_run(
            {"fromTs": T0 + 3 * 86400, "toTs": T0 + 8 * 86400, "spreadOverride": 0.2}
        )
        svc.cancel(run["id"])
        return await svc.wait(run["id"], timeout=30)

    assert asyncio.run(scenario())["status"] == "cancelled"

    idx = SnapshotIndex(
        [
            {"ts": 100, "spread": 0.3, "orderbookImbalance": 0.2, "whaleWalls": None},
            {"ts": 400, "spread": 0.5, "orderbookImbalance": None},
        ],
        max_age_seconds=120,
    )
    assert idx.at(99) is None
    assert idx.orderbook_at(150) == {"imbalance": 0.2, "whaleWalls": None}
    assert idx.orderbook_at(300) == "unavailable"  # stale, and t=400 row is in the future
    assert idx.orderbook_at(400) == "unavailable"  # row exists but order book was null


def test_candles_endpoint_returns_ordered_bars_and_validates_params(tmp_path):
    store = _seed_store(tmp_path, days=2)
    app = FastAPI()
    app.include_router(build_backtest_router(BacktestService(store)))
    start, end = T0, T0 + 86400
    with TestClient(app) as client:
        ok = client.get(
            "/v1/trading/backtest/candles",
            params={"symbol": "XAUUSD", "timeframe": "m5", "from": start, "to": end},
        )
        assert ok.status_code == 200, ok.text
        items = ok.json()["items"]
        assert items, "expected stored M5 candles in range"
        assert set(items[0]) == {"time", "open", "high", "low", "close", "volume"}
        times = [it["time"] for it in items]
        assert times == sorted(times) and times[0] >= start and times[-1] < end

        other = client.get(
            "/v1/trading/backtest/candles",
            params={
                "symbol": "XAUUSD",
                "timeframe": "M5",
                "from": start,
                "to": end,
                "accountKey": "nobody",
            },
        )
        assert other.status_code == 200 and other.json() == {"items": []}

        bad_cases = [
            {"symbol": "XAUUSD", "timeframe": "M3", "from": start, "to": end},
            {"symbol": "", "timeframe": "M5", "from": start, "to": end},
            {"symbol": "NOTREAL", "timeframe": "M5", "from": start, "to": end},
            {"symbol": "XAUUSD", "timeframe": "M5", "from": "abc", "to": end},
            {"symbol": "XAUUSD", "timeframe": "M5", "from": end, "to": start},
            {"symbol": "XAUUSD", "timeframe": "M5", "from": start},
        ]
        for params in bad_cases:
            r = client.get("/v1/trading/backtest/candles", params=params)
            assert r.status_code == 400, (params, r.text)


def test_candles_endpoint_caps_at_5000_items(tmp_path):
    store = MarketStore(tmp_path / "cap.db")
    bars = [Bar(T0 + i * 60, 1.0, 1.0, 1.0, 1.0, 1.0, None) for i in range(5200)]
    store.upsert_candles("default", "XAUUSD", "M1", bars)
    app = FastAPI()
    app.include_router(build_backtest_router(BacktestService(store)))
    with TestClient(app) as client:
        r = client.get(
            "/v1/trading/backtest/candles",
            params={"symbol": "XAUUSD", "timeframe": "M1", "from": T0, "to": T0 + 5200 * 60},
        )
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 5000
    assert items[0]["time"] == T0


# ---- replay budget (defaults, estimate, rejection) ---------------------------------------


def test_replay_defaults_are_frugal():
    from app.backtest.replay import (
        DEFAULT_HEARTBEAT_BARS,
        DEFAULT_MAX_CALLS,
        DEFAULT_MIN_GAP_BARS,
        HARD_MAX_CALLS,
    )
    from app.backtest.service import BacktestRunParams

    r = BacktestRunParams.model_validate({"fromTs": 0, "toTs": 86400, "mode": "ai_replay"}).replay
    assert (r.heartbeat_bars, r.min_gap_bars, r.max_calls) == (48, 6, 60)
    assert (DEFAULT_HEARTBEAT_BARS, DEFAULT_MIN_GAP_BARS, DEFAULT_MAX_CALLS) == (48, 6, 60)
    assert HARD_MAX_CALLS == 500
    g = GateConfig()
    assert (g.heartbeat_bars, g.min_gap_bars, g.max_calls) == (48, 6, 60)


async def test_gate_spaces_calls_and_stops_at_max_calls():
    engine = _engine()
    llm = FakeLlm()
    runner = AiReplayRunner(
        engine,
        llm,
        gate=GateConfig(heartbeat_bars=48, min_gap_bars=12, zone_atr_k=5.0, max_calls=7),
        priority=PriorityGate(),
    )
    await runner.run()
    assert len(llm.calls) == 7 == runner.gate.calls
    ts = [c["t"] for c in llm.calls]
    # Only an invalidation cross may come sooner than 12 M5 bars (3600 s) after the previous call.
    close = sum(1 for a, b in zip(ts, ts[1:], strict=False) if b - a < 12 * 300)
    assert close <= 1  # only the invalidation level may break the gap


def test_api_rejects_replay_over_hard_limit_and_over_budget(tmp_path):
    store = _seed_store(tmp_path, days=5)
    svc = BacktestService(store, llm_invoke=FakeLlm(), priority=PriorityGate())
    app = FastAPI()
    app.include_router(build_backtest_router(svc))
    base = {
        "mode": "ai_replay",
        "fromTs": T0 + 3 * 86400,
        "toTs": T0 + 4 * 86400,
        "spreadOverride": 0.2,
    }
    with TestClient(app) as client:
        too_big = client.post(
            "/v1/trading/backtest/runs", json={**base, "replay": {"maxCalls": 501, "paused": True}}
        )
        assert too_big.status_code == 422
        assert "batas keras 500" in too_big.text
        null_cap = client.post(
            "/v1/trading/backtest/runs", json={**base, "replay": {"maxCalls": None, "paused": True}}
        )
        assert null_cap.status_code == 422
        bad_beat = client.post(
            "/v1/trading/backtest/runs",
            json={**base, "replay": {"heartbeatBars": 2, "minGapBars": 6, "paused": True}},
        )
        assert bad_beat.status_code == 422 and "heartbeatBars" in bad_beat.text
        # One day of M5 is about 288 bars: a heartbeat every 6 bars alone needs 48 calls (cap 10).
        over = client.post(
            "/v1/trading/backtest/runs",
            json={**base, "replay": {"heartbeatBars": 6, "maxCalls": 10, "paused": True}},
        )
        assert over.status_code == 400
        detail = over.json()["detail"]
        assert "Replay AI ditolak" in detail and "maxCalls 10" in detail
        queued = client.get("/v1/trading/backtest/reports").json()["items"]
        assert queued == []  # nothing was queued


def test_api_replay_response_has_call_estimate(tmp_path):
    store = _seed_store(tmp_path, days=5)
    svc = BacktestService(store, llm_invoke=FakeLlm(), priority=PriorityGate())
    app = FastAPI()
    app.include_router(build_backtest_router(svc))
    with TestClient(app) as client:
        res = client.post(
            "/v1/trading/backtest/runs",
            json={
                "mode": "ai_replay",
                "fromTs": T0 + 3 * 86400,
                "toTs": T0 + 4 * 86400,
                "spreadOverride": 0.2,
                "replay": {"paused": True},
            },
        )
        assert res.status_code == 202, res.text
        est = res.json()["estimate"]
        assert est["budget"] == 60 and est["hardLimit"] == 500
        assert est["bars"] > 200
        assert 1 <= est["minCalls"] <= est["maxCalls"] <= 60
        assert est["heartbeatOnlyCalls"] == 1 + (est["bars"] - 1) // 48
        client.post(f"/v1/trading/backtest/runs/{res.json()['id']}/cancel")
