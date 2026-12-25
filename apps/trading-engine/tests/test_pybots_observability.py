"""Release-hold safety (B6), exit slippage and SL/TP history (B2), attribution (B7),
effective behaviour (B9), build/health views (C). Demo simulator only; no broker is contacted."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.exness.errors import ExnessError
from app.main import create_app
from app.pybots import insights, recovery
from app.pybots import orchestrator as orch
from app.pybots.config import effective_config, resolved_behaviour
from app.schemas.trading import TradingOpenPositionRequest
from tests.test_execution_and_momentum_hardening import _settings, _tick
from tests.test_pybots_e import _open, _setup
from tests.test_pybots_recovery import _age_orders, _broker, _deal, _live_row, _status


async def _lost_order(rt: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    async def lost(*a: Any, **kw: Any) -> Any:
        raise ConnectionError("no answer")

    real = rt.demo.open_position
    monkeypatch.setattr(rt.demo, "open_position", lost)
    assert (await _open(rt, "XAUUSD", "buy", 2.0)).status == "UNKNOWN"
    monkeypatch.setattr(rt.demo, "open_position", real)
    return rt.pybots


@pytest.mark.asyncio
async def test_release_refused_when_broker_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = await _lost_order(rt, monkeypatch)

    async def down(_eng: Any) -> list[Any]:
        raise ConnectionError("broker down")

    _age_orders(rt, 90)
    monkeypatch.setattr(recovery, "broker_positions", down)
    with pytest.raises(orch.LifecycleError) as err:
        await eng.release_unknown_orders("mm_hunter", instrument=None, by="o", reason="cek")
    assert err.value.code == "reconcile_unavailable"
    assert _status(rt) == ["UNKNOWN"]


@pytest.mark.asyncio
async def test_release_refused_while_an_orphan_may_exist_then_acknowledged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = await _lost_order(rt, monkeypatch)
    # same side and instrument, but it does not fingerprint-match the lost order
    # straight at the simulator: no origin label, no comment tag
    await rt.demo.open_position(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3645.000"
        ),
        _tick("3650.000"),
        "manual-orphan",
    )
    [pos] = await _broker(rt)
    _age_orders(rt, 90)
    await eng.reconcile()
    [hold] = eng.order_holds("mm_hunter")
    assert hold["instrument"] == "XAUUSD" and hold["ageSeconds"] >= 0
    with pytest.raises(orch.LifecycleError) as err:
        await eng.release_unknown_orders("mm_hunter", instrument=None, by="o", reason="cek")
    assert err.value.code == "orphan_position_possible" and pos.id in str(err.value)
    released = await eng.release_unknown_orders(
        "mm_hunter", instrument=None, by="o", reason="itu manual", acknowledged=[pos.id]
    )
    assert len(released) == 1 and not eng.order_holds()


async def _release(eng: Any, **kw: Any) -> list[str]:
    return await eng.release_unknown_orders(
        "mm_hunter", instrument=None, by="o", reason="cek", **kw
    )


@pytest.mark.asyncio
async def test_release_refused_while_the_order_can_still_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = await _lost_order(rt, monkeypatch)
    _age_orders(rt, int(recovery.MATCH_AFTER_SECONDS) - 10)
    with pytest.raises(orch.LifecycleError) as err:
        await _release(eng)
    assert (err.value.status, err.value.code) == (409, "order_too_recent")
    assert _status(rt) == ["UNKNOWN"]
    _age_orders(rt, int(recovery.MATCH_AFTER_SECONDS) + 1)
    assert len(await _release(eng)) == 1


@pytest.mark.asyncio
async def test_release_reads_past_the_snapshot_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adapter keeps a snapshot for seconds; a fill after it must still be seen."""
    rt = await _setup(tmp_path)
    eng = await _lost_order(rt, monkeypatch)
    _age_orders(rt, 90)
    await rt.demo.open_position(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3645.000"
        ),
        _tick("3650.000"),
        "late-fill",
    )
    real, fresh = rt.demo.list_positions, [False]

    async def cached(quote: Any) -> list[Any]:
        return list(await real(quote)) if fresh[0] else []

    async def no_deals(*a: Any, **k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(rt.demo, "list_positions", cached)
    monkeypatch.setattr(
        rt.demo, "invalidate_cache", lambda: fresh.__setitem__(0, True), raising=False
    )
    monkeypatch.setattr(recovery, "deals_since", no_deals, raising=False)
    with pytest.raises(orch.LifecycleError) as err:
        await _release(eng)
    assert err.value.code == "orphan_position_possible"


@pytest.mark.asyncio
async def test_release_checks_deals_and_operation_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = await _lost_order(rt, monkeypatch)
    _age_orders(rt, 90)
    real_history = rt.demo.list_history

    async def down(*a: Any, **k: Any) -> Any:
        raise ConnectionError("history down")

    monkeypatch.setattr(rt.demo, "list_history", down)
    with pytest.raises(orch.LifecycleError) as err:
        await _release(eng)
    assert err.value.code == "reconcile_unavailable"

    # filled and closed again before anybody looked: only the deals show it
    async def closed_already(*a: Any, **k: Any) -> Any:
        page = await real_history(*a, **k)
        deal = _deal("gone-7", "open", entry="3650.0").model_copy(update={"side": "buy"})
        return page.model_copy(update={"items": [deal]})

    monkeypatch.setattr(rt.demo, "list_history", closed_already)
    with pytest.raises(orch.LifecycleError) as err:
        await _release(eng)
    assert err.value.code == "orphan_position_possible" and "gone-7" in str(err.value)
    monkeypatch.setattr(rt.demo, "list_history", real_history)

    class Rest:
        answer: Any = {"status": "pending"}

        async def get_operation_status(self, _op: str) -> Any:
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    rest = Rest()
    monkeypatch.setattr(rt.demo, "rest", rest, raising=False)
    monkeypatch.setattr(rt.demo, "_normalize_operation_payload", lambda d: d, raising=False)
    [order] = eng.store.unknown_orders()
    eng.store.set_order_operation(order["client_order_id"], "op-9")
    for answer in (
        {"status": "pending"}, {"status": "completed"}, {}, ConnectionError("down"),
        ExnessError("boom", http_status=503),
    ):
        rest.answer = answer
        with pytest.raises(orch.LifecycleError) as err:
            await _release(eng)
        assert err.value.code == "reconcile_unavailable" and "op-9" in str(err.value)
        assert _status(rt) == ["UNKNOWN"]
    rest.answer = ExnessError("not found", http_status=404)
    assert len(await _release(eng)) == 1


@pytest.mark.asyncio
async def test_exit_slippage_and_external_sl_change_are_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    row = _live_row(rt, "p9")  # buy 3650, SL 3648
    pos = type(
        "P", (), {"id": "p9", "stop_loss": "3648.5", "take_profit": "3654.0", "comment": None}
    )()
    eng._observe_broker("mm_hunter", row, pos)  # noqa: SLF001
    eng._observe_broker("mm_hunter", row, pos)  # noqa: SLF001 - recorded once
    [change] = eng.store.sltp_history(row["id"])
    assert (change["from"], change["to"], change["actor"]) == (3648.0, 3648.5, "external")
    fresh = eng.store.open_positions()[0]
    assert fresh["stop_loss"] == 3648.0 and fresh["broker_sl"] == 3648.5  # management unchanged

    async def history(_eng: Any) -> list[Any]:
        return [_deal("p9", "open", entry="3650.2"), _deal("p9", "sl", exit_="3648.2")]

    monkeypatch.setattr(recovery, "history_items", history)
    await eng._broker_gone("mm_hunter", fresh, await eng.hub.quote("XAUUSD"))  # noqa: SLF001
    [closed] = eng.store.closed_positions(bot_id="mm_hunter", limit=1)
    view = insights.trade_view(closed)["exitSlippage"]
    assert view["plannedPrice"] == 3648.5 and view["entryFillPrice"] == 3650.2
    assert view["slippagePrice"] == pytest.approx(0.3)
    assert view["slippageUsd"] == pytest.approx(0.3)  # 0.01 lot x 100 oz
    summary = orch._metrics("mm_hunter", None, [closed], {})["exitSlippage"]  # noqa: SLF001
    assert summary["n"] == 1 and summary["byLevel"]["sl"]["totalUsd"] == pytest.approx(0.3)


@pytest.mark.asyncio
async def test_attribution_is_recorded_and_shown(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    assert (await _open(rt, "XAUUSD", "buy", 2.0)).ok
    await eng._manage("mm_hunter", eng._state("mm_hunter"))  # noqa: SLF001
    last = insights.bot_health(eng, "mm_hunter")["attribution"]["lastResolution"]
    assert last["resolvedBy"] == "ack_position_id" and last["positionIdReturned"] is True
    assert last["commentReturned"] in (True, False)


@pytest.mark.parametrize(
    ("patch", "active"),
    [({"htfAlignmentMode": "prefer"}, True), ({"htfAlignmentMode": "off"}, False)],
)
def test_hyper_scalper_resolved_behaviour(tmp_path: Path, patch: dict, active: bool) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        eng = app.state.runtime.pybots
        cfg, _ = eng.config("hyper_scalper")
        cfg = cfg.model_copy(
            update={
                "strategy": {**cfg.strategy, "requireHtfAlignment": True, **patch},
                "instruments": [],
            }
        )
        out = resolved_behaviour(cfg, effective_config(cfg, "XAUUSD", "standard_cent"))
        assert out["htfFilter"]["active"] is active
        assert out["breakEven"]["activeOnProfitTarget"] is True  # built-in, beEnabled false
        assert out["scanning"]["active"] is False
        body = client.get("/v1/trading/python-bots/hyper_scalper/effective-config").json()
        assert "resolved" in body


def test_build_flags_and_bot_health_over_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_COMMIT", "abc123")
    monkeypatch.setenv("BUILD_TIME", "2026-12-23T01:00:00Z")
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        for path in ("health", "capabilities"):
            body = client.get(f"/v1/trading/python-bots/{path}").json()
            assert body["build"]["commit"] == "abc123"
            assert body["build"]["builtAtWib"] == "2026-12-23T08:00:00+07:00"
            assert body["configSchema"]["version"] >= 2 and body["configSchema"]["hash"]
            flags = body["featureFlags"]
            assert set(flags["aiAutopilot"].values()) == {False}
            assert flags["bots"]["mm_hunter"]["adaptiveLot"] is False
        one = client.get("/v1/trading/python-bots/trend_runner/health")
        assert one.status_code == 200
        assert one.json()["aiAutopilot"] == {
            "enabled": False, "watching": 0, "lastReviewAt": None, "waiting": None,
            "autoSlPlus": False, "blockedBy": None, "lastError": None,
        }
        assert one.json()["orderHolds"] == []
        assert client.get("/v1/trading/python-bots/nope/health").status_code == 404
        cfg = client.get("/v1/trading/autopilot/config")
        assert cfg.status_code == 200 and "adaptiveLotSizing" in cfg.json()


def test_old_database_gains_the_new_columns(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app):
        store = app.state.runtime.pybots.store
        with store._store.connect() as conn:  # noqa: SLF001
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(python_bot_positions)")}
    assert {"broker_sl", "exit_slippage_usd", "attribution_json"} <= cols


def test_mandate_empty_list_needs_an_explicit_permission() -> None:
    from app.pybots.mandates import MandateParam, _check_value

    path = "filters.blackoutWindowsWib"
    rule = MandateParam(path=path, allowed=["Fri 19:00-21:00"]).model_dump()
    assert not _check_value(path, ["Fri 19:00-21:00"], rule)
    assert _check_value(path, [], rule)  # would clear every blackout
    assert _check_value(path, [], {"allowed": ["x"]})  # mandates stored before the field existed
    assert not _check_value(path, [], {**rule, "allowEmpty": True})
