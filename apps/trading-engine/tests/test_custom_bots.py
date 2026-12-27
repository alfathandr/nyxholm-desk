"""Imported bots: the checker, the rules on candles, and the engine around them."""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any

import pytest
import time_machine
from fastapi.testclient import TestClient

from app.pybots import custom_guide, rules
from app.pybots.config import BOT_IDS, BOT_NAMES, ConfigError
from app.pybots.indicators import Bar
from app.pybots.orchestrator import LifecycleError
from app.pybots.regime import BAR_COUNTS
from app.pybots.rules import DefinitionError, View, expression, parse
from app.pybots.strategies import EntrySignal, Skip
from app.runtime import TradingRuntime
from tests.sim_broker import sim_app
from tests.test_execution_and_momentum_hardening import _settings, _tick
from tests.test_pybots import _ctx, _flat_bars, _regime, _rt


def _def(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "versi": 1,
        "nama": "Uji",
        "instrumen": ["XAUUSD"],
        "timeframe": "M5",
        "buy": [{"kiri": "close", "op": ">", "kanan": 0}],
        "stopLoss": {"harga": 3},
        "takeProfit": {"rr": 2},
    }
    base.update(kw)
    return {k: v for k, v in base.items() if v is not None}


def _errors(source: Any) -> dict[str, str]:
    with pytest.raises(DefinitionError) as got:
        parse(source)
    return {i["path"]: i["message"] for i in got.value.items}


def _bars(closes: list[float], sec: int = 300) -> list[Bar]:
    end = int(time.time()) // sec * sec - sec
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i else c
        t = end - (len(closes) - 1 - i) * sec
        out.append(Bar(t, o, max(o, c) + 0.1, min(o, c) - 0.1, c, 10))
    return out


def _view(rows: list[Bar], **more: list[Bar]) -> View:
    return View({"M5": rows, **more}, "M5", 0.2)


def _val(text: str, view: View, back: int = 0) -> float:
    return view.value(expression(text, "M5"), back)


# -- the checker ------------------------------------------------------------------------------


def test_examples_of_the_guide_are_accepted_and_every_word_is_explained() -> None:
    text = custom_guide.guide()
    for raw in custom_guide.EXAMPLES:
        assert parse(raw).summary()
        assert parse(f"Ini botnya:\n```json\n{json.dumps(raw)}\n```\nSelamat mencoba").name
    for word in (*rules.SERIES, *rules.PATTERNS, *rules.OPS, *rules.GUARD_KEYS, *rules.TOP_KEYS):
        assert f"`{word}" in text, word


def test_every_problem_is_reported_with_its_place() -> None:
    got = _errors(
        _def(
            instrumen=["XAUUSD", "GBPJPY"],
            buy=[
                {"kiri": "emaa(20)", "op": ">", "kanan": 1},
                {"kiri": "rsi", "op": ">>", "kanan": 1},
                {"semua": []},
            ],
            stopLoss=None,
            takeProfitt={"rr": 1},
            jaga={"trailingMulaiR": 1},
        )
    )
    assert "GBPJPY" in got["instrumen[1]"]
    assert "'ema'" in got["buy[0].kiri"]
    assert "rsi(14)" in got["buy[1].kiri"] and "memotong_naik" in got["buy[1].op"]
    assert "kosong" in got["buy[2].semua"]
    assert got["stopLoss"].startswith("wajib")
    assert "'takeProfit'" in got["takeProfitt"]
    assert "trailingAtr" in got["jaga.trailingMulaiR"]
    assert "JSON" in custom_guide.error_text([{"path": "", "message": "x"}])


@pytest.mark.parametrize(
    ("change", "path"),
    [
        ({"versi": 2}, "versi"),
        ({"nama": "a"}, "nama"),
        ({"nama": "<b>x</b>"}, "nama"),
        ({"timeframe": "M3"}, "timeframe"),
        ({"buy": None}, "buy"),
        ({"takeProfit": None}, "takeProfit"),
        ({"stopLoss": {"rr": 1}}, "stopLoss"),
        ({"stopLoss": {"atr": 0}}, "stopLoss.atr"),
        ({"stopLoss": {"sell": "low"}}, "stopLoss.buy"),
        ({"jam": {"mulai": "25:00", "selesai": "1:00"}}, "jam"),
        ({"jam": {"mulai": "14:00", "selesai": "23:00", "hari": "Senin"}}, "jam.hari"),
        ({"maksSpread": True}, "maksSpread"),
        ({"buy": [{"kiri": "ema(300)", "op": ">", "kanan": 1}]}, "buy[0].kiri"),
        ({"buy": [{"kiri": "macd(100, 200, 200)", "op": ">", "kanan": 1}]}, "buy[0].kiri"),
        ({"buy": [{"kiri": "close[51]", "op": ">", "kanan": 1}]}, "buy[0].kiri"),
        ({"buy": [{"kiri": "vwap@H1", "op": ">", "kanan": 1}]}, "buy[0].kiri"),
        ({"buy": [{"kiri": "__import__('os')", "op": ">", "kanan": 1}]}, "buy[0].kiri"),
        ({"buy": [{"kiri": 1, "op": ">", "kanan": 1, "dalam": 3}]}, "buy[0].dalam"),
        ({"buy": [{"pernah": {"fvg": "naik"}, "dalam": 3}]}, "buy[0]"),
        ({"buy": [{"pola": "hammer"}]}, "buy[0].pola"),
        ({"keluar": []}, None),
    ],
)
def test_checker_refuses(change: dict[str, Any], path: str | None) -> None:
    if path is None:
        assert parse(_def(**change)).exit_buy == ()
    else:
        assert path in _errors(_def(**change))


def test_text_that_is_not_json() -> None:
    assert "JSON" in _errors("tolong buatkan bot")[""]
    assert "baris 3" in _errors('x\n{"versi": 1,\n nama: 2}')
    assert "NaN" in _errors('{"versi": NaN}')[""]
    assert _errors("{" * 5000 + "}")
    assert "panjang" in _errors("{" + " " * rules.MAX_TEXT + "}")[""]
    assert _errors("[]")
    assert "kiri" in str(_errors(_def(buy=[{"kiri": 10**400, "op": ">", "kanan": 1}])))


def test_a_value_the_snapshot_cannot_hold_is_refused() -> None:
    late = {"kiri": "tertinggi(240)", "op": ">", "kanan": 1}
    assert parse(_def(buy=[late]))
    assert "candle" in _errors(_def(buy=[{"pernah": late, "dalam": 100}]))["buy[0].pernah.kiri"]
    assert min(BAR_COUNTS.values()) >= rules.MAX_CANDLES


def test_garbage_never_escapes_the_checker() -> None:
    rnd = random.Random(7)  # noqa: S311 - test data
    words = [None, True, -1, 1e9, "", "ema(20)", "((", "buy", [], {}, ["x"], {"semua": [1]}]
    keys = [*rules.TOP_KEYS, *rules.CONDITION_KEYS, "op", "kanan", "dalam", "atr", "rr", "x"]

    def make(depth: int) -> Any:
        if depth == 0 or rnd.random() < 0.3:
            return rnd.choice(words)
        if rnd.random() < 0.4:
            return [make(depth - 1) for _ in range(rnd.randrange(4))]
        return {rnd.choice(keys): make(depth - 1) for _ in range(rnd.randrange(5))}

    for _ in range(3000):
        with pytest.raises(DefinitionError):
            parse(_def(**{rnd.choice(rules.TOP_KEYS): make(4), "x": [make(3)]}))
        with pytest.raises((rules.Problem, ValueError)):
            expression("".join(rnd.choice("ema(20)@H1[+-*/ .,9") for _ in range(12)) + "?", "M5")


# -- values ---------------------------------------------------------------------------------------


def test_arithmetic_and_offsets() -> None:
    v = _view(_bars([10, 11, 13, 12]))
    assert _val("close", v) == 12
    assert _val("close[1] - 2 * 3 + 4 / 2", v) == 13 - 6 + 2
    assert _val("-(close - open)", v) == 1
    assert _val("max(close, close[1]) - min(1, 2) + abs(0 - 3)", v) == 15
    assert _val("sma(3)", v) == 12
    assert _val("tertinggi(2)", v) == pytest.approx(13.1)
    assert _val("terendah(2)", v) == pytest.approx(9.9)
    assert _val("close", v, back=2) == 11
    with pytest.raises(rules.NoData):
        _val("sma(5)", v)
    with pytest.raises(rules.NoData):
        _val("close / (close - close)", v)


def test_rsi_matches_wilder_reference() -> None:
    closes = [
        44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03, 45.61,
        46.28, 46.28, 46.00, 46.03, 46.41, 46.22, 45.64,
    ]
    got = rules.rsi_series(closes, 14)
    assert [round(x, 1) for x in got[:3]] == [70.5, 66.2, 66.5]
    assert rules.rsi_series([1.0] * 20, 14)[-1] == 50


def test_higher_timeframe_never_shows_the_future() -> None:
    m5 = _bars([float(i) for i in range(40)])
    base = m5[0].t // 900 * 900
    m15 = [Bar(base + i * 900, 0, 1, 0, float(i), 1) for i in range(14)]
    v = _view(m5, M15=m15)
    for back in range(30):
        closed_at = m5[-1 - back].t + 300
        j = v.index("M15", back)
        assert m15[j].t + 900 <= closed_at
        assert j + 1 == len(m15) or m15[j + 1].t + 900 > closed_at


def test_daily_levels_leave_out_the_partial_first_day() -> None:
    day = int(time.time()) // 86400 * 86400
    h1 = [
        Bar(t, 5, 100 + (t // 86400 - day // 86400), 1, 7, 1)
        for t in range(day - 2 * 86400 - 3600, day + 3 * 3600, 3600)
    ]
    v = _view(_bars([1.0, 2.0]), H1=h1)
    assert _val("high_harian(1)", v) == 99
    assert _val("high_harian(2)", v) == 98
    assert _val("open_harian", v) == 5
    with pytest.raises(rules.NoData):
        _val("high_harian(3)", v)


# -- conditions -----------------------------------------------------------------------------------


def _holds(raw: dict[str, Any], rows: list[Bar]) -> bool:
    [cond] = parse(_def(buy=[raw])).buy
    return cond.holds(_view(rows))


def test_crossing_holds_on_the_crossing_candle_only() -> None:
    up = {"kiri": "close", "op": "memotong_naik", "kanan": 10}
    assert _holds(up, _bars([9, 10, 11]))
    assert not _holds(up, _bars([9, 11, 12]))
    assert _holds({"pernah": up, "dalam": 2}, _bars([9, 11, 12]))
    assert not _holds({"bukan": {"pernah": up, "dalam": 2}}, _bars([9, 11, 12]))


def test_sequence_needs_the_order() -> None:
    def at(n: int) -> dict[str, Any]:
        return {"semua": [{"kiri": "close", "op": ">=", "kanan": n},
                          {"kiri": "close", "op": "<=", "kanan": n}]}

    seq = {"urutan": [at(1), at(2), at(3)], "dalam": 5}
    assert _holds(seq, _bars([1, 9, 2, 9, 3]))
    assert not _holds(seq, _bars([2, 9, 1, 9, 3]))
    assert not _holds(seq, _bars([1, 2, 3, 9]))
    assert not _holds({**seq, "dalam": 2}, _bars([1, 9, 2, 9, 3]))


def test_patterns_fvg_and_sweep() -> None:
    t = int(time.time()) // 300 * 300 - 3000
    down, up = Bar(t, 10, 10.2, 8.8, 9), Bar(t + 300, 8.9, 10.6, 8.7, 10.5)
    assert _holds({"pola": "engulfing_naik"}, [down, up])
    assert not _holds({"pola": "engulfing_turun"}, [down, up])
    assert _holds({"pola": "pin_bar_naik"}, [down, Bar(t + 300, 9.8, 10.1, 8, 10)])
    assert _holds({"pola": "inside_bar"}, [down, Bar(t + 300, 9.3, 9.8, 9, 9.5)])
    assert _holds({"pola": "tiga_candle_naik"}, _bars([5, 6, 7, 8]))
    # A gap between 10 and 12, then a candle that dips into it.
    gap = [Bar(t, 9, 10, 8, 10), Bar(t + 300, 10, 13, 10, 13), Bar(t + 600, 13, 14, 12, 14)]
    touch = Bar(t + 900, 14, 14, 11, 13)
    assert _holds({"fvg": "naik", "dalam": 5}, [*gap, touch])
    assert not _holds({"fvg": "naik", "dalam": 5}, gap)
    filled = Bar(t + 900, 14, 14, 9, 9.5)
    assert not _holds({"fvg": "naik", "dalam": 5}, [*gap, filled, Bar(t + 1200, 9, 12, 9, 11)])
    wave = _bars([10, 9, 8, 7, 8, 9, 10, 9.5, 9, 8.5])
    swept = Bar(wave[-1].t + 300, 8.5, 8.6, 6, 8)
    assert _holds({"sweep": "low", "lihat": 10}, [*wave, swept])
    assert not _holds({"sweep": "high", "lihat": 10}, [*wave, swept])


# -- signals --------------------------------------------------------------------------------------


def _entry(raw: dict[str, Any], **ctx: Any) -> EntrySignal | Skip:
    rows = ctx.pop("rows", None) or _flat_bars(60, 100, 300)
    c = _ctx("mm_hunter", _regime(instrument="XAUUSD", bars={"M5": rows}, **ctx))
    c.now_ts = rows[-1].t + 300 + 5
    return rules.rules_entry(parse(raw), c)


def test_entry_levels() -> None:
    s = _entry(_def())
    assert isinstance(s, EntrySignal)
    assert (s.side, s.entry, s.stop_loss, s.take_profit) == ("buy", 100.1, 97.1, 106.1)
    s = _entry(_def(buy=None, sell=[{"kiri": 1, "op": "<", "kanan": 2}]))
    assert isinstance(s, EntrySignal) and (s.entry, s.stop_loss) == (100.0, 103.0)
    s = _entry(_def(stopLoss={"buy": "close - 5"}, takeProfit={"buy": "close + 9"}))
    assert isinstance(s, EntrySignal) and s.stop_loss < 96 < 108 < (s.take_profit or 0)
    s = _entry(_def(takeProfit=None, jaga={"trailingAtr": 1}))
    assert isinstance(s, EntrySignal) and s.take_profit is None


def test_entry_is_refused_when_the_rules_do_not_give_a_trade() -> None:
    both = _entry(_def(sell=[{"kiri": 1, "op": "<", "kanan": 2}]))
    assert isinstance(both, Skip) and "bersamaan" in both.detail
    wrong = _entry(_def(stopLoss={"buy": "close + 5"}))
    assert isinstance(wrong, Skip) and "sisi yang salah" in wrong.detail
    short = _entry(_def(buy=[{"kiri": "ema(200)", "op": ">", "kanan": 1}]))
    assert isinstance(short, Skip) and short.reason == "BLOCKED_NO_DATA"
    c = _ctx("mm_hunter", _regime(bars={"M5": _flat_bars(60, 100, 300)}))
    c.now_ts = c.regime.bars["M5"][-1].t + 300 + 200
    late = rules.rules_entry(parse(_def()), c)
    assert isinstance(late, Skip) and late.reason == "NO_SETUP"


# -- the engine -----------------------------------------------------------------------------------


def _add(rt: TradingRuntime, name: str, **kw: Any) -> str:
    return rt.pybots.import_bot(parse(_def(nama=name, **kw)), replace_bot=None, by="t")["botId"]


def _on(rt: TradingRuntime, bot: str) -> None:
    rt.pybots.start_bot(bot, "live", confirm_live=True, by="t")


def test_five_stored_two_active(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    ids = [_add(rt, f"Bot {i}") for i in range(5)]
    with pytest.raises(LifecycleError, match="maksimal 5"):
        _add(rt, "Bot 6")
    _on(rt, ids[0])
    _on(rt, ids[1])
    _on(rt, ids[1])  # already on
    with pytest.raises(LifecycleError, match="Bot 0 dan Bot 1"):
        _on(rt, ids[2])
    _on(rt, "mm_hunter")  # the built-in bots are not counted
    with pytest.raises(LifecycleError, match="Matikan"):
        eng.delete_bot(ids[0], by="t")
    eng.store.update_state(ids[0], enabled=False)
    eng.delete_bot(ids[0], by="t")
    assert ids[0] not in BOT_IDS and BOT_NAMES[ids[0]] == "Bot 0"
    _on(rt, ids[2])
    _add(rt, "Bot 0")
    view = eng.custom_view()
    assert (len(view["items"]), view["activeCount"]) == (5, 2)
    with pytest.raises(LifecycleError):
        eng.delete_bot("mm_hunter", by="t")


def test_import_survives_a_restart_and_keeps_the_owners_risk(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    bot = _add(rt, "Tetap", jam={"mulai": "14:00", "selesai": "23:00"}, maksSpread=0.5)
    rt.pybots.update_config(bot, {"risk": {"fixedLot": 0.02, "riskPerTradeUsd": 2}},
                            updated_by="t", reason="")
    again = _rt(tmp_path)
    cfg = again.pybots.config(bot)[0]
    assert (cfg.risk.fixedLot, cfg.filters.maxSpreadPrice) == (0.02, 0.5)
    assert cfg.filters.activeHoursWib == ["14:00-23:00"]
    out = again.pybots.import_bot(
        parse(_def(nama="Baru", instrumen=["BTCUSD"])), replace_bot=bot, by="t"
    )
    cfg = again.pybots.config(bot)[0]
    assert (out["botName"], cfg.instruments, cfg.risk.fixedLot) == ("Baru", ["BTCUSD"], 0.02)
    assert cfg.filters.activeHoursWib == [] and cfg.filters.maxSpreadPrice is None
    with pytest.raises(ConfigError, match="sudah dipakai"):
        _add(again, "mm hunter")
    _on(again, bot)
    with pytest.raises(LifecycleError, match="Matikan"):
        again.pybots.import_bot(parse(_def()), replace_bot=bot, by="t")


def _seed(rt: TradingRuntime) -> None:
    for tf, sec in (("M1", 60), ("M5", 300), ("M15", 900), ("H1", 3600), ("H4", 14400)):
        rt.pybots.hub.seed_candles("XAUUSD", tf, _flat_bars(300, 3650, sec))


@pytest.mark.asyncio
async def test_bot_opens_and_closes_a_position_by_its_rules(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    raw = _def(keluar={"buy": [{"kiri": "close", "op": ">", "kanan": 0}]})
    bot = eng.import_bot(parse(raw), replace_bot=None, by="t")["botId"]
    eng.update_config(bot, {"risk": {"riskPerTradeUsd": 5}}, updated_by="t", reason="")
    _on(rt, bot)
    now = time.time()
    with time_machine.travel(now // 300 * 300 + 5, tick=True) as clock:
        _seed(rt)
        await rt.market_data.publish_tick(_tick("3650.000"))
        await eng.cycle(bot)
        [row] = eng.store.open_positions(bot_id=bot)
        assert row["side"] == "buy" and row["stop_loss"] is not None
        await eng.cycle(bot)  # the same candle neither adds nor closes
        assert len(eng.store.open_positions(bot_id=bot)) == 1
        clock.shift(300)
        eng.regime._cache.clear()  # kept by monotonic time, which the test clock leaves alone
        _seed(rt)
        await rt.market_data.publish_tick(_tick("3651.000"))
        eng.pause_bot(bot, by="t")
        await eng.cycle(bot)
        assert eng.store.open_positions(bot_id=bot) == []
        [done] = eng.store.closed_positions(bot_id=bot)
        assert done["net_pnl_usd"] > 0
        s = eng.summary(bot)
        assert (s["botName"], s["todayTrades"], s["custom"]) == ("Uji", 1, True)


@pytest.mark.asyncio
async def test_schedule_holds_entries_of_every_bot(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    bot = _add(rt, "Jadwal")
    await rt.market_data.publish_tick(_tick("3650.000"))
    _seed(rt)
    for b in ("mm_hunter", "trend_runner", bot):
        _on(rt, b)
        # The test clock is 15:00 WIB.
        eng.update_config(b, {"filters": {"activeHoursWib": ["16:00-17:00"]}},
                          updated_by="t", reason="")
        out = await eng.run_once(b, "XAUUSD")
        assert out["results"][0]["skipReason"] == "BLOCKED_SCHEDULE", b
        eng.update_config(b, {"filters": {"activeHoursWib": ["14:00-17:00"]}},
                          updated_by="t", reason="")
        out = await eng.run_once(b, "XAUUSD")
        assert out["results"][0]["skipReason"] not in ("BLOCKED_SCHEDULE", "BLOCKED_SESSION"), b


@pytest.mark.asyncio
async def test_each_bot_limit_has_its_own_switch(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    eng = rt.pybots
    bot = _add(rt, "Saklar")

    async def skip(risk: dict[str, Any]) -> str:
        eng.update_config(bot, {"risk": risk}, updated_by="t", reason="", confirm_live=True)
        [r] = (await eng.run_once(bot, "XAUUSD"))["results"]
        return r["detail"] if r["skipReason"] else "ok"

    with time_machine.travel(time.time() // 300 * 300 + 5, tick=True):
        await rt.market_data.publish_tick(_tick("3650.000"))
        _seed(rt)
        assert "riskPerTradeUsd" in await skip({"fixedLot": 0.02, "riskPerTradeUsd": 1})
        assert await skip({"enableRiskCap": False}) == "ok"
        assert "riskPerTradeUsd" in await skip({"fixedLot": None, "enableRiskCap": True})
        assert await skip({"enableRiskCap": False}) == "ok"
        eng._trades_last_hour = lambda *a: 99  # type: ignore[method-assign]
        assert "maxTradesPerHour" in await skip({})
        assert await skip({"enableTradesPerHour": False}) == "ok"
        assert eng.position_limit_block(
            _eff(eng, bot), "XAUUSD", [{"instrument": "XAUUSD"}] * 3
        )
        eng.update_config(bot, {"risk": {"enablePositionLimit": False}}, updated_by="t",
                          reason="", confirm_live=True)
        assert eng.position_limit_block(
            _eff(eng, bot), "XAUUSD", [{"instrument": "XAUUSD"}] * 3
        ) is None
    row = {"id": "x", "instrument": "XAUUSD", "side": "buy", "mode": "live", "position_id": "1"}
    eng.update_config(bot, {"risk": {"enableLossStreakCooldown": False,
                                     "maxConsecutiveLosses": 1}},
                      updated_by="t", reason="", confirm_live=True)
    eng._after_close(bot, row, -1.0, "uji")
    assert eng.summary(bot)["cooldownUntil"] is None
    eng.update_config(bot, {"risk": {"enableLossStreakCooldown": True}}, updated_by="t", reason="")
    eng._after_close(bot, row, -1.0, "uji")
    assert eng.summary(bot)["cooldownUntil"]


def _eff(eng: Any, bot: str) -> Any:
    from app.pybots.config import effective_config

    return effective_config(eng.config(bot)[0], "XAUUSD", None)


def test_switching_a_live_limit_off_needs_confirmation(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    _on(rt, "mm_hunter")
    for key in ("enableRiskCap", "enableTradesPerHour", "enablePositionLimit",
                "enableLossStreakCooldown", "enableDailyLossHalt"):
        with pytest.raises(LifecycleError, match=key):
            rt.pybots.update_config("mm_hunter", {"risk": {key: False}}, updated_by="t", reason="")


def test_rest_import_flow(tmp_path: Path) -> None:
    app = sim_app(_settings(tmp_path))
    with TestClient(app) as client:
        url = "/v1/trading/python-bots/custom"
        assert client.get(url).json()["maxBots"] == 5
        assert "ema" in client.get(f"{url}/guide").json()["text"]
        bad = client.post(f"{url}/check", json={"text": '{"versi": 1}'})
        assert bad.status_code == 422
        body = bad.json()
        assert body["code"] == "invalid_definition" and body["errors"]
        assert "stopLoss" in body["fixText"]
        text = json.dumps(_def(nama="Lewat REST"))
        ok = client.post(f"{url}/check", json={"text": text}).json()
        assert ok["name"] == "Lewat REST" and ok["summary"]
        assert client.get(url).json()["items"] == []
        made = client.post(url, json={"text": text}).json()
        bot = made["botId"]
        [item] = client.get(url).json()["items"]
        assert item["definition"]["nama"] == "Lewat REST"
        assert client.post(url, json={"text": text}).status_code == 422
        detail = client.get(f"/v1/trading/python-bots/{bot}")
        assert detail.status_code == 200, detail.text
        assert client.get(f"/v1/trading/python-bots/{bot}/effective-config").status_code == 200
        board = client.get("/v1/trading/python-bots").json()
        assert [b["botId"] for b in board["items"]][-1] == bot
        assert client.delete(f"{url}/{bot}").json() == {"deleted": bot}
        assert client.get(f"/v1/trading/python-bots/{bot}").status_code == 404
        assert client.delete(f"{url}/mm_hunter").status_code == 409


# -- account limits -------------------------------------------------------------------------------


def test_account_limits_can_be_switched_off_one_by_one(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    lim = rt.store.get_risk_limits()
    rt.store.update_risk_limits(lim.model_copy(update={"max_open_positions": 2}))
    out = rt.store.update_risk_limits(
        type(lim).model_validate(
            {**rt.store.get_risk_limits().model_dump(by_alias=True),
             "disabledLimits": ["openPositions", "spread"]}
        )
    )
    assert out.disabled_limits == ["openPositions", "spread"]
    got = rt.store.get_risk_limits()
    assert got.disabled_limits == ["openPositions", "spread"] and got.max_open_positions == 2
    rt.pybots.update_config("mm_hunter", {"risk": {"maxOpenPositions": 4}},
                            updated_by="t", reason="")
    rt.store.update_risk_limits(got.model_copy(update={"disabled_limits": []}))
    with pytest.raises(ConfigError, match="maxOpenPositions"):
        rt.pybots.update_config("mm_hunter", {"risk": {"maxOpenPositions": 5}},
                                updated_by="t", reason="")


@pytest.mark.asyncio
async def test_guard_skips_only_the_limit_that_is_off(tmp_path: Path) -> None:
    from app.schemas.trading import TradingOpenPositionRequest

    rt = _rt(tmp_path)
    base = rt.store.get_risk_limits().model_copy(
        update={"max_lot_per_trade": "0.01", "max_total_lots": "0.01"}
    )
    await rt.market_data.publish_tick(_tick("3650.000"))

    async def reasons(off: list[str]) -> str:
        rt.store.update_risk_limits(base.model_copy(update={"disabled_limits": off}))
        decision, _ = await rt.open_position_guarded(
            TradingOpenPositionRequest(side="buy", volume="0.02", stopLoss="3649.000"),
            source="autopilot",
        )
        return " ".join(decision.reasons)

    both = await reasons([])
    assert "0.02" in both
    only_total = await reasons(["lotPerTrade"])
    assert only_total and only_total != both
    assert await reasons(["lotPerTrade", "totalLots", "spread"]) == ""
