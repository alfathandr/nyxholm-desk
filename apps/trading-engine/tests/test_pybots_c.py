"""Python bots, part C: monthly PnL, instrument dropdown/toggle, per-instrument settings,
per-instrument position limits, optional reason/updatedBy, and optional settings fields."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.pybots.config import ConfigError, effective_config
from app.pybots.orchestrator import LifecycleError, PyBotsEngine
from tests.test_execution_and_momentum_hardening import _settings
from tests.test_pybots import _rt, _start

BASE = "/v1/trading/python-bots"


def _client(tmp_path: Path) -> Any:
    return TestClient(create_app(_settings(tmp_path), auto_connect_exness=False))


def _row(bot: str, mode: str, **extra: Any) -> dict[str, Any]:
    return {
        "bot_id": bot,
        "mode": mode,
        "account_key": "k",
        "position_id": f"p-{time.time_ns()}",
        "instrument": "XAUUSD",
        "side": "buy",
        "volume": 0.01,
        "initial_volume": 0.01,
        "open_price": 3650.0,
        "stop_loss": 3648.0,
        "take_profit": 3654.0,
        "initial_sl": 3648.0,
        "client_order_id": f"cid-{time.time_ns()}",
        **extra,
    }


def _closed(rt: Any, bot: str, mode: str, pnl: float, closed_at: str) -> None:
    rt.pybots.store.insert_position(
        _row(
            bot,
            mode,
            account_key=rt.pybots.bridge.account_key(mode),
            status="closed",
            closed_at=closed_at,
            close_price=3648.0,
            close_reason="sl",
            net_pnl_usd=pnl,
        )
    )


# ---------------------------------------------------------------------------------------------
# 1. monthly PnL
# ---------------------------------------------------------------------------------------------


def test_month_start_is_first_of_wib_month() -> None:
    # 2026-11-30 17:30 UTC = 2026-12-01 00:30 WIB -> already December in WIB
    at = datetime(2026, 11, 30, 17, 30, tzinfo=UTC)
    assert PyBotsEngine._month_start(at) == "2026-11-30T17:00:00+00:00"  # noqa: SLF001
    # one minute before WIB midnight is still November
    at = datetime(2026, 11, 30, 16, 59, tzinfo=UTC)
    assert PyBotsEngine._month_start(at) == "2026-10-31T17:00:00+00:00"  # noqa: SLF001


def test_monthly_pnl_counts_only_this_wib_month_and_mode(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    _start(rt, "mm_hunter", "demo_sim")
    start = eng._month_start()  # noqa: SLF001
    start_dt = datetime.fromisoformat(start)
    _closed(rt, "mm_hunter", "demo_sim", -9.0, (start_dt - timedelta(seconds=1)).isoformat())
    _closed(rt, "mm_hunter", "demo_sim", 2.5, start)  # boundary: included
    _closed(rt, "mm_hunter", "demo_sim", -1.0, datetime.now(UTC).isoformat())
    _closed(rt, "mm_hunter", "shadow", 50.0, datetime.now(UTC).isoformat())  # other mode
    _closed(rt, "trend_runner", "demo_sim", 7.0, datetime.now(UTC).isoformat())  # other bot
    s = eng.summary("mm_hunter")
    assert s["monthRealizedPnlUsd"] == 1.5
    assert s["monthTrades"] == 2
    assert s["monthStartAt"] == start
    # a manual daily reset changes "today" but never the month
    eng.reset_daily_state("mm_hunter", by="u", reason="", confirm_live=False)
    s = eng.summary("mm_hunter")
    assert s["todayRealizedPnlUsd"] == 0.0 and s["monthRealizedPnlUsd"] == 1.5


def test_monthly_pnl_in_overview_and_detail_with_wib_companion(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        items = c.get(BASE).json()["items"]
        one = next(i for i in items if i["botId"] == "mm_hunter")
        assert one["monthRealizedPnlUsd"] == 0.0 and one["monthTrades"] == 0
        assert one["monthStartAt"].endswith("+00:00")
        assert one["monthStartAtWib"].endswith("T00:00:00+07:00")
        assert one["monthStartAtWib"][8:10] == "01"
        d = c.get(f"{BASE}/mm_hunter?includeSchema=false").json()
        assert "monthRealizedPnlUsd" in d and "monthStartAtWib" in d


def test_pybots_pnl_isolated_per_account_and_mode(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    now = datetime.now(UTC).isoformat()

    # Record demo_sim trades under demo_sim account scope
    rt.store.set_mode("demo_sim")
    _start(rt, "hyper_scalper", "demo_sim")
    _closed(rt, "hyper_scalper", "demo_sim", -7.89, now)
    s_demo = eng.summary("hyper_scalper")
    assert s_demo["todayRealizedPnlUsd"] == -7.89
    assert s_demo["todayTrades"] == 1
    assert s_demo["monthRealizedPnlUsd"] == -7.89
    assert s_demo["monthTrades"] == 1

    # Switch engine to real acc-A: demo_sim trades must NOT leak into acc-A view
    rt.store.set_mode("real")
    rt.store.active_account_key = "acc-A"
    s_real_a_hs = eng.summary("hyper_scalper")
    assert s_real_a_hs["todayRealizedPnlUsd"] == 0.0
    assert s_real_a_hs["todayTrades"] == 0
    assert s_real_a_hs["monthRealizedPnlUsd"] == 0.0
    assert s_real_a_hs["monthTrades"] == 0
    assert eng.telemetry("hyper_scalper", "demo_sim", "24h")["items"][0]["totalTrades"] == 0

    # Record live trades and an open position on acc-A
    _start(rt, "mm_hunter", "live")
    _closed(rt, "mm_hunter", "live", 12.5, now)
    rt.pybots.store.insert_position(
        _row("mm_hunter", "live", account_key="acc-A", status="open")
    )
    s_a = eng.summary("mm_hunter")
    assert s_a["todayRealizedPnlUsd"] == 12.5
    assert s_a["monthRealizedPnlUsd"] == 12.5
    assert s_a["openPositionsCount"] == 1
    assert eng.overview()["accountKey"] == "acc-A"

    # Switch to real acc-B: acc-A PnL and open positions must NOT leak into acc-B
    rt.store.active_account_key = "acc-B"
    s_b = eng.summary("mm_hunter")
    assert s_b["todayRealizedPnlUsd"] == 0.0
    assert s_b["todayTrades"] == 0
    assert s_b["monthRealizedPnlUsd"] == 0.0
    assert s_b["monthTrades"] == 0
    assert s_b["openPositionsCount"] == 0
    assert eng.overview()["accountKey"] == "acc-B"

    # Switch back to acc-A: acc-A data reappears intact
    rt.store.active_account_key = "acc-A"
    s_a_back = eng.summary("mm_hunter")
    assert s_a_back["todayRealizedPnlUsd"] == 12.5
    assert s_a_back["monthRealizedPnlUsd"] == 12.5
    assert s_a_back["openPositionsCount"] == 1


# ---------------------------------------------------------------------------------------------
# 2. instrument dropdown (single) and per-instrument toggle
# ---------------------------------------------------------------------------------------------


def test_put_instrument_success_noop_and_invalid(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        r = c.put(f"{BASE}/mm_hunter/instrument", json={"instrument": "btcusdm"})
        assert r.status_code == 200, r.text
        b = r.json()
        assert b["changed"] is True and b["instrument"] == "BTCUSD"
        assert b["instruments"] == ["BTCUSD"] and b["activeConfig"]["instruments"] == ["BTCUSD"]
        assert "XAUUSD" in b["previousInstruments"] and b["configRevision"] == 2
        assert b["tradableNow"] is True and b["note"] is None  # shadow: every instrument
        again = c.put(f"{BASE}/mm_hunter/instrument", json={"instrument": "BTCUSD"}).json()
        assert again["changed"] is False and again["configRevision"] == 2 and again["diff"] == []
        bad = c.put(f"{BASE}/mm_hunter/instrument", json={"instrument": "DOGE"})
        assert bad.status_code == 422
        [err] = bad.json()["errors"]
        assert err["path"] == "instrument" and err["received"] == "DOGE"
        assert "XAUUSD" in err["allowed"] and err["message"]
        assert c.put(f"{BASE}/nope/instrument", json={"instrument": "XAUUSD"}).status_code == 404
        hist = c.get(f"{BASE}/mm_hunter/config/history").json()["items"]
        assert hist[0]["reason"] == "pilih instrumen BTCUSD"


def test_put_instrument_note_for_non_shadow_non_active(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        assert c.post(f"{BASE}/mm_hunter/start", json={"executionMode": "demo_sim"}).status_code
        b = c.put(f"{BASE}/mm_hunter/instrument", json={"instrument": "ETHUSD"}).json()
        assert b["tradableNow"] is False  # demo_sim: no quote source for ETHUSD in this test
        assert "BLOCKED_NO_DATA" in b["note"] and "ETHUSD" in b["note"]
        b = c.put(f"{BASE}/mm_hunter/instrument", json={"instrument": "XAUUSD"}).json()
        assert b["tradableNow"] is True and b["note"] is None


def test_switching_off_instrument_keeps_open_positions_managed(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as c:
        eng = app.state.runtime.pybots
        eng.store.insert_position(
            _row("mm_hunter", "shadow", account_key=eng.bridge.account_key("shadow"), status="open")
        )
        b = c.put(f"{BASE}/mm_hunter/instrument", json={"instrument": "BTCUSD"}).json()
        assert b["changed"] is True
        assert b["openPositionsKeptManaged"] == [{"instrument": "XAUUSD", "count": 1}]
        assert b["openPositionsNote"]
        # _manage walks every open row of the bot regardless of cfg.instruments
        assert [r["instrument"] for r in eng.store.open_positions(bot_id="mm_hunter")] == ["XAUUSD"]
        d = c.get(f"{BASE}/mm_hunter?fields=openPositions").json()
        assert len(d["openPositions"]) == 1


def test_toggle_instruments_on_off_and_all_off(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        url = f"{BASE}/mm_hunter/instruments"
        r = c.put(f"{url}/ETHUSD", json={"enabled": False})
        assert r.status_code == 200, r.text
        b = r.json()
        assert b["changed"] is True and b["enabled"] is False
        assert "ETHUSD" not in b["instruments"] and b["instruments"] == [
            "XAUUSD",
            "BTCUSD",
            "EURUSD",
        ]
        assert c.put(f"{url}/ETHUSD", json={"enabled": False}).json()["changed"] is False
        b = c.put(f"{url}/ETHUSD", json={"enabled": True, "reason": "aktifkan"}).json()
        assert b["enabled"] is True and b["instruments"][-1] == "ETHUSD"
        for inst in ("XAUUSD", "BTCUSD", "EURUSD", "ETHUSD"):
            b = c.put(f"{url}/{inst}", json={"enabled": False}).json()
        assert b["instruments"] == [] and b["scansNothing"] is True
        items = c.get(f"{BASE}/mm_hunter/instrument-settings").json()["items"]
        assert not any(i["enabled"] for i in items.values())
        assert c.get(f"{BASE}/mm_hunter/effective-config").status_code == 200
        b = c.put(f"{url}/BTCUSD", json={"enabled": True}).json()
        assert b["instruments"] == ["BTCUSD"]
        items = c.get(f"{BASE}/mm_hunter/instrument-settings").json()["items"]
        assert items["BTCUSD"]["enabled"] is True and items["XAUUSD"]["enabled"] is False
        assert c.put(f"{url}/FOO", json={"enabled": True}).status_code == 422
        assert c.put(f"{url}/XAUUSD", json={}).status_code == 422  # enabled is the one field


# ---------------------------------------------------------------------------------------------
# 3. per-instrument settings
# ---------------------------------------------------------------------------------------------


def test_instrument_settings_get_put_merge_null_replace_dryrun_delete(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        url = f"{BASE}/mm_hunter/instrument-settings"
        g = c.get(url).json()
        assert g["botId"] == "mm_hunter" and set(g["items"]) == set(g["supportedInstruments"])
        assert g["items"]["XAUUSD"]["overrides"] == {"minTpToSpreadMultiplier": 4.5}
        assert g["items"]["XAUUSD"]["overrideCount"] == 1
        assert g["items"]["BTCUSD"]["overrides"] == {}
        assert g["items"]["XAUUSD"]["effective"]["filters"]["minTpToSpreadMultiplier"] == 4.5
        rev0 = g["configRevision"]

        # merge (dotted key is canonicalised to the bare name)
        r = c.put(f"{url}/XAUUSD", json={"config": {"risk.riskPerTradeUsd": 0.4}})
        assert r.status_code == 200, r.text
        b = r.json()
        assert b["configRevision"] == rev0 + 1 and b["changed"] is True
        assert b["overrides"] == {"minTpToSpreadMultiplier": 4.5, "riskPerTradeUsd": 0.4}
        assert b["effective"]["risk"]["riskPerTradeUsd"] == 0.4
        assert any(d["path"] == "instrumentOverrides.XAUUSD.riskPerTradeUsd" for d in b["diff"])
        eff = c.get(f"{BASE}/mm_hunter/effective-config?instrument=XAUUSD").json()
        assert eff["effective"]["risk"]["riskPerTradeUsd"] == 0.4
        other = c.get(f"{BASE}/mm_hunter/effective-config?instrument=BTCUSD").json()
        assert other["effective"]["risk"]["riskPerTradeUsd"] == 0.5  # untouched

        # null removes that key's override (back to the bot default)
        b = c.put(f"{url}/XAUUSD", json={"config": {"minTpToSpreadMultiplier": None}}).json()
        assert b["overrides"] == {"riskPerTradeUsd": 0.4}
        assert b["effective"]["filters"]["minTpToSpreadMultiplier"] == 4.0

        # dry run: nothing written
        d = c.put(f"{url}/XAUUSD?dryRun=true", json={"config": {"maxSpreadSpikeMultiplier": 1.5}})
        assert d.json()["dryRun"] is True and d.json()["overrides"]["maxSpreadSpikeMultiplier"]
        assert c.get(url).json()["configRevision"] == rev0 + 2

        # replace swaps the whole block
        b = c.put(
            f"{url}/xauusdm", json={"config": {"maxSpreadSpikeMultiplier": 1.5}, "replace": True}
        ).json()
        assert b["instrument"] == "XAUUSD" and b["overrides"] == {"maxSpreadSpikeMultiplier": 1.5}

        # history records each change with a readable reason
        hist = c.get(f"{BASE}/mm_hunter/config/history?limit=3").json()["items"]
        assert hist[0]["reason"] == "setelan XAUUSD (ganti)"

        # delete resets the block; second delete is a no-op
        r = c.request("DELETE", f"{url}/XAUUSD", json={"reason": "bersih"})
        assert r.status_code == 200 and r.json()["overrides"] == {} and r.json()["changed"]
        r = c.request("DELETE", f"{url}/XAUUSD")
        assert r.status_code == 200 and r.json()["changed"] is False
        assert c.get(url).json()["items"]["XAUUSD"]["overrideCount"] == 0


def test_instrument_settings_reject_forbidden_unknown_and_invalid(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        url = f"{BASE}/mm_hunter/instrument-settings/XAUUSD"
        for key, val in (
            ("requireSL", True),
            ("risk.requireSL", True),
            ("allowPendingOrders", False),
            ("executionMode", "live"),
            ("enabled", True),
            ("instruments", ["XAUUSD"]),
            ("bogusKey", 1),
        ):
            r = c.put(url, json={"config": {key: val}})
            assert r.status_code == 422, key
            assert r.json()["errors"][0]["path"] == f"config.{key}", key
        r = c.put(url, json={"config": {"riskPerTradeUsd": -1}})
        assert r.status_code == 422
        [err] = r.json()["errors"]
        assert err["path"] == "config.riskPerTradeUsd" and err["received"] == -1
        r = c.put(url, json={"config": {"maxPositionsPerInstrument": 3}})  # > maxOpenPositions 2
        assert r.status_code == 422
        assert c.put(f"{BASE}/mm_hunter/instrument-settings/DOGE", json={}).status_code == 422
        assert c.get(f"{BASE}/mm_hunter/instrument-settings").json()["configRevision"] == 1


def test_instrument_override_obeys_b4_and_global_guard(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    _start(rt, "mm_hunter", "live")
    patch = {"riskPerTradeUsd": 0.9}
    with pytest.raises(LifecycleError) as ei:
        eng.update_instrument_settings("mm_hunter", "XAUUSD", patch)
    assert ei.value.code == "live_confirmation_required" and "XAUUSD" in str(ei.value)
    dry = eng.update_instrument_settings("mm_hunter", "XAUUSD", patch, dry_run=True)
    assert dry["needsConfirmLive"] is True and dry["loosensRisk"]
    out = eng.update_instrument_settings("mm_hunter", "XAUUSD", patch, confirm_live=True)
    assert out["effective"]["risk"]["riskPerTradeUsd"] == 0.9
    # an override may never exceed the global Hard Risk Guard
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_risk_per_trade_usd": "1.00"})
    )
    with pytest.raises(ConfigError) as ce:
        eng.update_instrument_settings(
            "mm_hunter", "BTCUSD", {"riskPerTradeUsd": 2.0}, confirm_live=True, reason="x"
        )
    assert "BTCUSD" in str(ce.value) and "maxRiskPerTradeUsd" in str(ce.value)


# ---------------------------------------------------------------------------------------------
# 4. per-instrument position limits
# ---------------------------------------------------------------------------------------------


def _open(inst: str, n: int) -> list[dict[str, Any]]:
    return [{"instrument": inst} for _ in range(n)]


def test_position_limit_is_per_instrument_by_default(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    cfg, _ = eng.config("trend_runner")  # maxOpenPositions 2, maxPositionsPerInstrument 2
    assert cfg.risk.positionLimitScope == "per_instrument"
    eff = effective_config(cfg, "XAUUSD", None)
    rows = _open("BTCUSD", 2) + _open("XAUUSD", 1)
    # XAUUSD still has room for its 2nd position although BTCUSD already holds 2
    assert eng.position_limit_block(eff, "XAUUSD", rows) is None
    assert "XAUUSD" in (eng.position_limit_block(eff, "XAUUSD", rows + _open("XAUUSD", 1)) or "")
    # all_instruments keeps the old bot-wide count
    eng.update_config(
        "trend_runner",
        {"risk": {"positionLimitScope": "all_instruments"}},
        updated_by="u",
        reason="",
    )
    cfg, _ = eng.config("trend_runner")
    eff = effective_config(cfg, "XAUUSD", None)
    assert "semua instrumen" in (eng.position_limit_block(eff, "XAUUSD", rows) or "")


def test_position_limits_differ_per_instrument_via_overrides(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    eng.update_instrument_settings(
        "trend_runner", "XAUUSD", {"maxOpenPositions": 3, "maxPositionsPerInstrument": 3}
    )
    eng.update_instrument_settings(
        "trend_runner", "BTCUSD", {"maxOpenPositions": 1, "maxPositionsPerInstrument": 1}
    )
    cfg, _ = eng.config("trend_runner")
    xau, btc = effective_config(cfg, "XAUUSD", None), effective_config(cfg, "BTCUSD", None)
    assert (xau.risk.maxOpenPositions, btc.risk.maxOpenPositions) == (3, 1)
    rows = _open("XAUUSD", 2) + _open("BTCUSD", 1)
    assert eng.position_limit_block(xau, "XAUUSD", rows) is None
    assert eng.position_limit_block(btc, "BTCUSD", rows) is not None
    # validator: maxPositionsPerInstrument <= maxOpenPositions per effective instrument config
    with pytest.raises(ConfigError):
        eng.update_instrument_settings("trend_runner", "ETHUSD", {"maxPositionsPerInstrument": 3})


def test_widening_position_scope_on_live_needs_confirm(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    eng.update_config(
        "mm_hunter", {"risk": {"positionLimitScope": "all_instruments"}}, updated_by="u", reason=""
    )
    _start(rt, "mm_hunter", "live")
    with pytest.raises(LifecycleError) as ei:
        eng.update_config(
            "mm_hunter",
            {"risk": {"positionLimitScope": "per_instrument"}},
            updated_by="u",
            reason="",
        )
    assert ei.value.code == "live_confirmation_required"
    out = eng.update_config(
        "mm_hunter",
        {"risk": {"positionLimitScope": "per_instrument"}},
        updated_by="owner",
        reason="per instrumen",
        confirm_live=True,
    )
    assert out["activeConfig"]["risk"]["positionLimitScope"] == "per_instrument"


# ---------------------------------------------------------------------------------------------
# 5. optional reason / updatedBy (B4 untouched)
# ---------------------------------------------------------------------------------------------


def test_reason_and_updated_by_are_optional(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as c:
        r = c.put(f"{BASE}/mm_hunter/config", json={"config": {"risk": {"riskPerTradeUsd": 0.4}}})
        assert r.status_code == 200, r.text
        r = c.put(
            f"{BASE}/mm_hunter/config",
            json={"config": {"risk": {"riskPerTradeUsd": 0.3}}, "updatedBy": "", "reason": None},
        )
        assert r.status_code == 200, r.text
        hist = c.get(f"{BASE}/mm_hunter/config/history").json()["items"]
        assert hist[0]["updatedBy"] == "user" and hist[0]["reason"] == ""
        ev = app.state.runtime.pybots.store.audit_rows(
            bot_id="mm_hunter", event_type="CONFIG_CHANGED"
        )[0]
        assert ev["message"].endswith("oleh user")
        assert c.post(f"{BASE}/mm_hunter/config/rollback", json={"revision": 2}).status_code == 200
        assert c.post(f"{BASE}/pause-all", json={}).status_code == 200
        r = c.post(f"{BASE}/resume-all", json={})
        assert r.status_code == 409 and r.json()["code"] == "confirmation_required"
        assert c.post(f"{BASE}/resume-all", json={"confirm": True}).status_code == 200
        assert c.post(f"{BASE}/reset-daily-state-all", json={}).status_code == 200
        r = c.post(f"{BASE}/coordination/rollback", json={"revision": 1, "reason": ""})
        assert r.status_code in (200, 404)


def test_live_loosening_needs_confirm_but_no_reason(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        assert (
            c.post(
                f"{BASE}/mm_hunter/start", json={"executionMode": "live", "confirmLive": True}
            ).status_code
            == 200
        )
        body: dict[str, Any] = {"config": {"risk": {"riskPerTradeUsd": 0.9}}}
        r = c.put(f"{BASE}/mm_hunter/config", json=body)
        assert r.status_code == 409 and r.json()["code"] == "live_confirmation_required"
        r = c.put(f"{BASE}/mm_hunter/config", json={**body, "confirmLive": True})
        assert r.status_code == 200
        c.post(
            f"{BASE}/presets",
            json={
                "name": "loose",
                "botId": "mm_hunter",
                "config": {"risk": {"maxDailyLossUsd": 1.8}},
            },
        )
        r = c.post(f"{BASE}/presets/loose/apply", json={"botId": "mm_hunter"})
        assert r.status_code == 409 and r.json()["code"] == "live_confirmation_required"
        r = c.post(f"{BASE}/presets/loose/apply", json={"botId": "mm_hunter", "confirmLive": True})
        assert r.status_code == 200
        r = c.post(f"{BASE}/reset-daily-state-all", json={})
        assert r.status_code == 409  # confirmLive for live bots stays


# ---------------------------------------------------------------------------------------------
# 6. non-pybots settings bodies: nothing mandatory, sent values still validated
# ---------------------------------------------------------------------------------------------


def test_risk_limits_partial_and_null_keep_current(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        before = c.get("/v1/trading/risk-limits").json()
        r = c.put("/v1/trading/risk-limits", json={"maxOpenPositions": 3})
        assert r.status_code == 200, r.text
        after = r.json()
        assert after["maxOpenPositions"] == 3
        assert after["maxDailyLossUsd"] == before["maxDailyLossUsd"]
        assert after["maxLotPerTrade"] == before["maxLotPerTrade"]
        r = c.put(
            "/v1/trading/risk-limits",
            json={"maxLotPerTrade": None, "maxDailyLossUsd": None, "riskMode": None},
        )
        assert r.status_code == 200, r.text
        assert r.json()["maxDailyLossUsd"] == before["maxDailyLossUsd"]
        assert r.json()["requireStopLoss"] is True
        lot_btc = before["instruments"]["BTCUSD"]["maxLotPerTrade"]
        r = c.put(
            "/v1/trading/risk-limits", json={"instruments": {"BTCUSD": {"maxSpreadPrice": "50"}}}
        )
        assert r.status_code == 200, r.text
        assert r.json()["instruments"]["BTCUSD"]["maxLotPerTrade"] == lot_btc
        assert r.json()["instruments"]["BTCUSD"]["maxSpreadPrice"] == "50"
        # values that are sent are validated as strictly as before
        assert c.put("/v1/trading/risk-limits", json={"maxOpenPositions": 0}).status_code == 422
        assert c.put("/v1/trading/risk-limits", json={"maxQuoteAgeMs": 10}).status_code == 422
        r = c.put("/v1/trading/risk-limits", json={"maxDailyLossUsd": "-1"})
        assert r.status_code == 422
        r = c.put("/v1/trading/risk-limits", json={"requireStopLoss": False})
        assert r.status_code == 200 and r.json()["requireStopLoss"] is True


def test_demo_profile_fields_optional(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        before = c.get("/v1/trading/demo/profile").json()
        r = c.put("/v1/trading/demo/profile", json={"leverage": 500})
        assert r.status_code == 200, r.text
        after = r.json()
        assert after["leverage"] == 500
        for key in ("initialBalance", "accountType", "currency", "swapFree"):
            assert after[key] == before[key], key
        r = c.put("/v1/trading/demo/profile", json={})
        assert r.status_code == 200 and r.json()["leverage"] == 500
        r = c.put("/v1/trading/demo/profile", json={"leverage": None, "swapFree": None})
        assert r.status_code == 200 and r.json()["leverage"] == 500
        assert c.put("/v1/trading/demo/profile", json={"leverage": 1}).status_code == 422


def test_autopilot_config_clear_halt_null_is_false(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        r = c.put("/v1/trading/autopilot/config", json={"clearHalt": None})
        assert r.status_code == 200, r.text
