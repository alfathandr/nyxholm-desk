"""AI Autopilot watching Python bot positions. Mock LLM and the demo simulator only: nothing here
can reach a live account."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.ai.client import AIInvokeError
from app.domain import TickSnapshot, utc_now
from app.pybots import autopilot_guard
from app.pybots.config import config_schema, default_config, validate_config
from app.pybots.orchestrator import PyBotsEngine
from app.pybots.store import PyBotStore
from app.runtime import TradingRuntime
from tests.sim_broker import sim_app
from tests.test_execution_and_momentum_hardening import _tick
from tests.test_pybots import _flat_bars, _open_demo, _rt

BOT = "mm_hunter"
PRICE = 3652.2  # the bid after _setup
FRAMES = (("M1", 60), ("M5", 300), ("M15", 900), ("H1", 3600), ("H4", 14400))


class Llm:
    """Mock model behind the Autopilot's own decision seam."""

    def __init__(self) -> None:
        self.actions: list[dict[str, Any]] | Exception = []
        self.calls: list[tuple[str, str]] = []
        self.hook: Callable[[], Awaitable[None]] | None = None

    async def __call__(self, system: str, user: str) -> tuple[str, str]:
        self.calls.append((system, user))
        if self.hook is not None:
            await self.hook()
        if isinstance(self.actions, Exception):
            raise self.actions
        body = {
            "analysis": "**Kondisi Pasar:**\nTren M5 naik.\n\n---\n\n**Analisa:**\nmomentum",
            "actions": self.actions,
        }
        return "mock", json.dumps(body)


async def _setup(
    tmp_path: Path, on: bool = True, *, volume: float = 0.01, bot: str = BOT
) -> tuple[TradingRuntime, dict[str, Any], Llm]:
    """Demo position opened ten minutes ago, now in profit. The AI Autopilot engine is off."""
    rt = _rt(tmp_path)
    eng = rt.pybots
    for tf, sec in FRAMES:
        eng.hub.seed_candles("XAUUSD", tf, _flat_bars(200, 3650.0, sec, wiggle=0.3))
    row = await _open_demo(rt, bot)
    if volume != 0.01:
        with rt.store.transaction() as conn:
            conn.execute("UPDATE demo_positions SET volume = ?", (f"{volume:.2f}",))
        eng.store.update_position(row["id"], volume=volume, initial_volume=volume)
    held = timedelta(minutes=10)  # inside its time stop
    opened = (datetime.now(UTC) - held).isoformat()
    eng.store.update_position(row["id"], opened_at=opened, best_price=PRICE)
    await rt.market_data.publish_tick(_tick(f"{PRICE:.3f}"))
    eng.store.update_state(bot, execution_mode="live", enabled=True)
    llm = Llm()
    rt.autopilot.set_decision_fn(llm)
    eng.guard.readback_delay = 0.0
    if on:
        eng.set_ai_autopilot(bot, True, updated_by="t")
    assert rt.store.get_autopilot_config().enabled is False
    return rt, eng.store.position(row["id"]) or {}, llm


def _act(row: dict[str, Any], action: str, **fields: Any) -> dict[str, Any]:
    return {"action": action, "positionId": row["position_id"], "reason": "uji", **fields}


def _row(rt: TradingRuntime, row: dict[str, Any]) -> dict[str, Any]:
    return rt.pybots.store.position(row["id"]) or {}


async def _broker(rt: TradingRuntime, row: dict[str, Any]) -> Any:
    return await rt.pybots.bridge.fresh_position(row["position_id"])


async def _step(rt: TradingRuntime, *, due: bool = True, bot: str = BOT) -> None:
    if due:
        for w in rt.pybots.guard._watch.values():  # noqa: SLF001
            w.last_at = None
    await rt.pybots.guard._safe_step(bot, "XAUUSD")  # noqa: SLF001


def _chat(rt: TradingRuntime) -> list[str]:
    """Newest first."""
    logs = rt.store.list_autopilot_logs(limit=50, mode=rt.active_mode)
    return [lg.analysis for lg in logs if lg.provider_label == "autopilot-guard"]


async def _scripts(rt: TradingRuntime, bot: str = BOT) -> None:
    """One pass of the bot's own position management."""
    await rt.pybots._manage(bot, rt.pybots.store.get_state(bot))  # noqa: SLF001


def _be_on(rt: TradingRuntime) -> None:
    management = {"beEnabled": True, "beTriggerValue": 0.5}
    rt.pybots.update_config(BOT, {"management": management}, updated_by="t", reason="")


def _count_sends(rt: TradingRuntime, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    for name in (
        "open_position_guarded",
        "place_order_guarded",
        "cancel_order_guarded",
        "modify_order_guarded",
        "close_position_guarded",
    ):
        real = getattr(rt, name)

        async def spy(*a: Any, _n: str = name, _real: Any = real, **k: Any) -> Any:
            calls.append(_n)
            return await _real(*a, **k)

        monkeypatch.setattr(rt, name, spy)
    return calls


# -- the switch and the Autopilot's settings --------------------------------------------------


@pytest.mark.asyncio
async def test_off_by_default_and_persisted(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path, on=False)
    eng = rt.pybots
    off = {
        "enabled": False, "watching": 0, "lastReviewAt": None, "waiting": None,
        "autoSlPlus": False, "blockedBy": None, "lastError": None,
    }
    assert eng.summary(BOT)["aiAutopilot"] == off
    llm.actions = [_act(row, "close_position")]
    await _step(rt)
    assert llm.calls == [] and _row(rt, row)["status"] == "open"
    eng.set_ai_autopilot(BOT, True, updated_by="t")
    again = PyBotsEngine(rt)
    assert again.guard.enabled(BOT) and not again.guard.enabled("trend_runner")
    assert again.config(BOT)[1] == 1  # the switch is not a config revision


@pytest.mark.asyncio
async def test_watches_while_the_autopilot_engine_is_off(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    cfg = rt.store.get_autopilot_config().model_copy(update={"strategy_prompt": "ATURAN-SAYA"})
    rt.store.get_autopilot_config = lambda: cfg  # type: ignore[method-assign]
    rt.pybots.store.update_position(row["id"], entry_reason="sweep low ditolak")
    llm.actions = [_act(row, "modify_sltp", stopLoss="3651.000")]
    await _step(rt)
    assert float((await _broker(rt, row)).stop_loss) == _row(rt, row)["stop_loss"] == 3651.0
    [(system, user)] = llm.calls
    assert "ATURAN-SAYA" in system + user  # the owner's Autopilot strategy text
    assert '"fastProfitGuardEnabled":false' in user  # the tick engine is not on this position
    # the bot's trading plan travels with the position
    assert "sweep low ditolak" in user and "Trading plan bot: Mean reversion" in user
    assert f'"initialStopLoss": {row["initial_sl"]}' in user


@pytest.mark.asyncio
async def test_autopilot_cadence_and_price_wake_up(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    llm.actions = [_act(row, "remove_tp")]  # so the prices below do not close it
    await _step(rt)
    await _step(rt, due=False)
    assert len(llm.calls) == 1
    [w] = rt.pybots.guard._watch.values()  # noqa: SLF001
    cfg = rt.store.get_autopilot_config()
    interval = min(cfg.interval_seconds, cfg.active_position_interval_seconds)
    w.last_at = utc_now() - timedelta(seconds=interval - 5)
    await _step(rt, due=False)
    assert len(llm.calls) == 1
    w.last_at = utc_now() - timedelta(seconds=interval)
    await _step(rt, due=False)
    assert len(llm.calls) == 2
    await rt.market_data.publish_tick(_tick("3690.000"))  # the Autopilot's own fast-move wake
    w._last_urgent_wake_at = None  # noqa: SLF001
    await _step(rt, due=False)
    assert len(llm.calls) == 3
    for bid in ("3730.000", "3770.000"):  # and its own cooldown between wakes
        await rt.market_data.publish_tick(_tick(bid))
        await _step(rt, due=False)
    assert len(llm.calls) == 3


@pytest.mark.asyncio
async def test_no_call_without_a_position_or_a_fresh_quote(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    tick = rt.market_data.latest_tick
    assert tick is not None
    old = utc_now() - timedelta(minutes=2)
    rt.market_data._latest = replace(tick, source_timestamp=old, observed_at=old)  # noqa: SLF001
    await _step(rt)
    assert llm.calls == []
    await rt.market_data.publish_tick(_tick("3652.200"))
    assert (await rt.pybots.close_bot_positions(BOT, reason="owner"))["closed"] == 1
    await _step(rt)
    assert llm.calls == []


@pytest.mark.asyncio
async def test_autopilot_permissions_are_respected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, row, llm = await _setup(tmp_path)
    cfg = rt.store.get_autopilot_config().model_copy(
        update={"allow_modify_sltp": False, "allow_close_position": False}
    )
    rt.store.get_autopilot_config = lambda: cfg  # type: ignore[method-assign]
    sends = _count_sends(rt, monkeypatch)
    llm.actions = [
        _act(row, "modify_sltp", stopLoss="3651.000"),
        _act(row, "remove_tp"),
        _act(row, "close_position"),
    ]
    await _step(rt)
    assert sends == [] and "dimatikan di setelan AI Autopilot" in _chat(rt)[0]


# -- what the AI may do -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_never_opens_or_touches_anything_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, row, llm = await _setup(tmp_path)
    sends = _count_sends(rt, monkeypatch)
    llm.actions = [
        {"action": "open_position", "side": "sell", "volume": "0.05", "stopLoss": "3660"},
        {"action": "place_order", "side": "buy", "orderType": "limit", "price": "3640"},
        {"action": "cancel_order", "orderId": "1"},
        {"action": "close_position", "positionId": "someone-else"},
    ]
    await _step(rt)
    assert len(llm.calls) == 1 and sends == []
    assert len(rt.pybots.store.open_positions(bot_id=BOT)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("sl", ["3640.000", "3600", "abc", "3660.000"])
async def test_never_moves_the_stop_away_or_past_the_price(tmp_path: Path, sl: str) -> None:
    rt, row, llm = await _setup(tmp_path)
    llm.actions = [_act(row, "modify_sltp", stopLoss=sl)]
    await _step(rt)
    assert float((await _broker(rt, row)).stop_loss) == _row(rt, row)["stop_loss"]
    assert _row(rt, row)["stop_loss"] == row["stop_loss"]
    # a looser stop is dropped, the TP in the same action still counts
    llm.actions = [_act(row, "modify_sltp", stopLoss="3600.000", takeProfit="3658.000")]
    await _step(rt)
    pos = await _broker(rt, row)
    assert (float(pos.stop_loss), float(pos.take_profit)) == (row["stop_loss"], 3658.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("bot", ["mm_hunter", "trend_runner"])
async def test_take_profit_changes_stick_next_to_the_scripts(tmp_path: Path, bot: str) -> None:
    rt, row, llm = await _setup(tmp_path, bot=bot)

    async def tp(**fields: Any) -> float | None:
        llm.actions = [_act(row, **fields)]
        await _step(rt, bot=bot)
        for _ in range(2):
            await _scripts(rt, bot)
        pos, stored = await _broker(rt, row), _row(rt, row)
        live = float(pos.take_profit) if pos.take_profit else None
        assert stored["take_profit"] == live and stored["broker_tp"] == live
        assert float(pos.stop_loss) == stored["stop_loss"] >= row["stop_loss"]
        return live

    assert await tp(action="modify_sltp", takeProfit="3653.500") == 3653.5  # closer
    assert await tp(action="modify_sltp", takeProfit="3670.000") == 3670.0  # farther
    assert await tp(action="modify_sltp", takeProfit=None) == 3670.0  # null = keep
    assert await tp(action="remove_tp") is None
    assert await tp(action="modify_sltp", takeProfit="3668.000") == 3668.0  # set again
    actors = {h["actor"] for h in rt.pybots.store.sltp_history(row["id"])}
    assert actors <= {f"bot:{bot}", f"autopilot:{bot}"}


@pytest.mark.asyncio
async def test_partial_and_full_close(tmp_path: Path) -> None:
    from app.pybots.insights import exit_category

    rt, row, llm = await _setup(tmp_path, volume=0.04)
    llm.actions = [_act(row, "close_position", volume="0.02")]
    await _step(rt)
    await _scripts(rt)  # the scripts go on with the remaining volume
    stored = _row(rt, row)
    assert (stored["volume"], stored["partial_done"]) == (0.02, 0)
    assert float((await _broker(rt, row)).volume) == 0.02
    llm.actions = [_act(row, "close_position")]
    await _step(rt)
    done = _row(rt, row)
    assert done["status"] == "closed" and exit_category(done) == "AUTOPILOT_CLOSE"
    assert await _broker(rt, row) is None


@pytest.mark.asyncio
async def test_ai_partial_keeps_the_bots_own_partial_and_be(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path, volume=0.04, bot="trend_runner")
    llm.actions = [_act(row, "close_position", volume="0.01")]
    await _step(rt, bot="trend_runner")
    assert _row(rt, row)["volume"] == 0.03
    risk = abs(row["open_price"] - row["initial_sl"])
    await rt.market_data.publish_tick(_tick(f"{row['open_price'] + 1.6 * risk:.3f}"))
    await _scripts(rt, "trend_runner")
    stored = _row(rt, row)
    assert stored["volume"] < 0.03 and stored["partial_done"] == 1
    assert stored["stop_loss"] > row["open_price"]


@pytest.mark.asyncio
async def test_ai_tp_change_does_not_postpone_the_bots_rules(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path, bot="mm_hunter")
    dist = row["take_profit"] - row["open_price"]
    llm.actions = [_act(row, "modify_sltp", takeProfit=f"{row['open_price'] + 4 * dist:.3f}")]
    await _step(rt, bot="mm_hunter")
    assert _row(rt, row)["take_profit"] > row["take_profit"]
    await rt.market_data.publish_tick(_tick(f"{row['open_price'] + 0.9 * dist:.3f}"))
    await _scripts(rt, "mm_hunter")
    assert _row(rt, row)["stop_loss"] > row["open_price"]


@pytest.mark.asyncio
async def test_ai_stop_at_entry_is_still_raised_to_be_plus(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    _be_on(rt)
    llm.actions = [_act(row, "modify_sltp", stopLoss=f"{row['open_price']:.3f}")]
    await _step(rt)
    stored = _row(rt, row)
    assert (stored["stop_loss"], stored["sl_state"]) == (row["open_price"], "initial")
    await _scripts(rt)
    stored = _row(rt, row)
    assert stored["stop_loss"] > row["open_price"] and stored["sl_state"] == "be_plus"


@pytest.mark.asyncio
async def test_price_near_the_stop_wakes_the_ai_with_default_settings(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    assert rt.store.get_autopilot_config().fast_profit_guard is True
    await _step(rt)
    calls = len(llm.calls)
    [w] = rt.pybots.guard._watch.values()  # noqa: SLF001
    w._last_urgent_wake_at = None  # noqa: SLF001
    await rt.market_data.publish_tick(_tick(f"{row['stop_loss'] + 0.3:.3f}"))
    await _step(rt, due=False)
    assert len(llm.calls) == calls + 1


@pytest.mark.asyncio
async def test_manual_partial_close_is_adopted(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path, volume=0.04)
    with rt.store.transaction() as conn:
        conn.execute("UPDATE demo_positions SET volume = '0.03'")
    llm.actions = [_act(row, "modify_sltp", stopLoss=f"{row['open_price'] + 0.6:.3f}")]
    await _step(rt)
    stored = _row(rt, row)
    assert stored["volume"] == 0.03 and stored["realized_partial_usd"] > 0
    assert stored["stop_loss"] == pytest.approx(row["open_price"] + 0.6)


@pytest.mark.asyncio
async def test_minimum_lot_has_no_partial(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    llm.actions = [_act(row, "close_position", volume="0.005")]
    await _step(rt)
    assert _row(rt, row)["status"] == "open" and "minimum" in _chat(rt)[0]


# -- next to the bot's own scripts ------------------------------------------------------------


@pytest.mark.asyncio
async def test_scripts_keep_running_and_adopt_the_ai_stop(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    _be_on(rt)
    await _scripts(rt)  # with the switch on, the bot still moves its own stop to BE+
    assert _row(rt, row)["stop_loss"] > row["stop_loss"]
    assert _row(rt, row)["sl_state"] == "be_plus"
    llm.actions = [_act(row, "modify_sltp", stopLoss="3651.000")]
    await asyncio.gather(_step(rt), _scripts(rt))
    for _ in range(3):
        await _scripts(rt)
    assert float((await _broker(rt, row)).stop_loss) == _row(rt, row)["stop_loss"] == 3651.0


@pytest.mark.asyncio
async def test_script_waiting_on_the_lock_uses_the_new_stop(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    _be_on(rt)
    lock = rt.pybots.bridge.lock(BOT, "XAUUSD")
    llm.actions = [_act(row, "modify_sltp", stopLoss="3651.000")]
    await lock.acquire()
    ai = asyncio.create_task(_step(rt))
    while not llm.calls:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    script = asyncio.create_task(_scripts(rt))  # it read the old row and now waits
    await asyncio.sleep(0.05)
    lock.release()
    await asyncio.gather(ai, script)
    assert float((await _broker(rt, row)).stop_loss) == 3651.0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["off", "kill", "closed", "tighter"])
async def test_changes_while_the_model_thinks_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rt, row, llm = await _setup(tmp_path)
    eng = rt.pybots
    sends: list[str] = []

    async def change() -> None:
        assert not eng.bridge.lock(BOT, "XAUUSD").locked()  # never held during the AI call
        if case == "off":
            eng.set_ai_autopilot(BOT, False, updated_by="t")
        elif case == "kill":
            rt.kill_switch.trip(by="t", reason="uji")
        elif case == "closed":
            await eng.close_bot_positions(BOT, reason="owner")
        else:
            assert (await eng.bridge.modify_sl(BOT, dict(row), 3651.1, "script")).ok
        nonlocal sends
        sends = _count_sends(rt, monkeypatch)

    llm.hook = change
    llm.actions = [_act(row, "modify_sltp", stopLoss="3651.000")]
    await _step(rt)
    assert len(llm.calls) == 1 and sends == []
    if case == "kill":
        assert eng.guard.status(BOT)["blockedBy"] == "kill_switch"
        await _step(rt)
        assert len(llm.calls) == 1


@pytest.mark.asyncio
async def test_loop_runs_a_slow_model_without_delaying_the_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, row, llm = await _setup(tmp_path)
    monkeypatch.setattr(autopilot_guard, "LOOP_SECONDS", 0.01)
    asked = asyncio.Event()

    async def slow() -> None:
        asked.set()
        await asyncio.sleep(60)

    llm.hook = slow
    _be_on(rt)
    rt.pybots._running = True  # noqa: SLF001
    loop = asyncio.create_task(rt.pybots.guard.run())
    await asyncio.wait_for(asked.wait(), 5)
    await asyncio.wait_for(_scripts(rt), 5)
    assert _row(rt, row)["stop_loss"] > row["stop_loss"] and len(llm.calls) == 1
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)
    await asyncio.sleep(0)
    assert all(t.done() or t.cancelling() for t in rt.pybots.guard._steps.values())  # noqa: SLF001


# -- unknown outcomes -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lost_request_is_settled_and_never_resent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, row, llm = await _setup(tmp_path)
    guard, sends = rt.pybots.guard, []

    async def lost(*a: Any, **k: Any) -> Any:
        sends.append(1)
        raise TimeoutError

    monkeypatch.setattr(rt, "modify_order_guarded", lost)
    llm.actions = [_act(row, "modify_sltp", stopLoss="3651.000")]
    await _step(rt)
    assert "BELUM DIKETAHUI" in _chat(rt)[0]
    assert guard.conflicts(row, "modify_sl", 3650.5) and not guard.conflicts(row, "close", None)
    assert not guard.conflicts(row, "modify_sl", 3651.5)
    await _step(rt)
    assert len(sends) == len(llm.calls) == 1
    rt.pybots.set_ai_autopilot(BOT, False, updated_by="t")
    guard._pending[row["id"]].at -= 61  # noqa: SLF001
    await _step(rt)  # settled with the switch off too
    assert guard._pending == {} and len(sends) == 1  # noqa: SLF001
    assert "tidak diterapkan broker" in _chat(rt)[0]


@pytest.mark.asyncio
async def test_unknown_partial_that_was_applied_is_booked_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, row, llm = await _setup(tmp_path, volume=0.04)
    bridge, sends = rt.pybots.bridge, []
    real, read = rt.close_position_guarded, bridge.fresh_position

    async def offline(_: str) -> Any:
        raise ConnectionError("offline")

    async def applied_but_lost(*a: Any, **k: Any) -> Any:
        sends.append(1)
        await real(*a, **k)
        monkeypatch.setattr(bridge, "fresh_position", offline)
        raise TimeoutError

    monkeypatch.setattr(rt, "close_position_guarded", applied_but_lost)
    llm.actions = [_act(row, "close_position", volume="0.02")]
    await _step(rt)
    assert _row(rt, row)["volume"] == 0.04
    assert rt.pybots.guard.conflicts(row, "partial_close", None)
    monkeypatch.setattr(bridge, "fresh_position", read)
    llm.actions = []
    for _ in range(2):
        await _step(rt)
    assert _row(rt, row)["volume"] == 0.02 and len(sends) == 1


@pytest.mark.asyncio
async def test_hanging_broker_frees_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, row, llm = await _setup(tmp_path)
    monkeypatch.setattr(autopilot_guard, "DEADLINE_SECONDS", 0.2)

    async def hang(*a: Any, **k: Any) -> Any:
        await asyncio.sleep(60)

    monkeypatch.setattr(rt, "modify_order_guarded", hang)
    llm.actions = [_act(row, "modify_sltp", stopLoss="3651.000")]
    await asyncio.wait_for(_step(rt), 5)
    assert row["id"] in rt.pybots.guard._pending  # noqa: SLF001
    assert not rt.pybots.bridge.lock(BOT, "XAUUSD").locked()


# -- failures and chat ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ai_failure_is_reported_once_and_recovers(tmp_path: Path) -> None:
    rt, _, llm = await _setup(tmp_path)
    guard = rt.pybots.guard
    llm.actions = AIInvokeError("429 limit", category="quota_exhausted")
    await _step(rt)
    await _step(rt)
    assert len(llm.calls) == 1  # waits for the quota like the Autopilot itself
    [w] = guard._watch.values()  # noqa: SLF001
    w.retry_at = None
    await _step(rt)
    assert len(llm.calls) == 2 and "429" in guard.status(BOT)["lastError"]
    assert len(_chat(rt)) == 1
    llm.actions, w.retry_at = [], None
    await _step(rt)
    assert guard.status(BOT)["lastError"] is None and len(_chat(rt)) == 2


@pytest.mark.asyncio
async def test_hold_is_posted_as_three_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, _, _ = await _setup(tmp_path)
    before = rt.autopilot.get_state(log_limit=1).model_dump(exclude={"logs"})
    await _step(rt)
    logs = rt.store.list_autopilot_logs(limit=5, mode=rt.active_mode)
    [msg] = [lg for lg in logs if lg.provider_label == "autopilot-guard"]
    assert msg.engine_type == "system" and msg.receipts == []
    lines = msg.analysis.splitlines()
    assert [ln.split(":")[0] for ln in lines] == ["Kondisi Pasar", "Status Posisi", "Keputusan"]
    assert "Tren M5 naik" in lines[0] and "MM Hunter BUY" in lines[1] and "Tahan" in lines[2]
    after = rt.autopilot.get_state(log_limit=1).model_dump(exclude={"logs"})
    assert after["cycles_count"] == before["cycles_count"]
    assert after["last_cycle_at"] == before["last_cycle_at"]

    def boom(**_: Any) -> None:
        raise RuntimeError("chat down")

    monkeypatch.setattr(rt.store, "record_autopilot_cycle", boom)
    await _step(rt)
    assert rt.pybots.guard.status(BOT)["lastError"] is None


@pytest.mark.asyncio
async def test_position_on_an_instrument_that_is_not_the_desks(tmp_path: Path) -> None:
    """Prompt and prices are those of the position's own instrument, not the active one."""
    rt, row, llm = await _setup(tmp_path)
    eng = rt.pybots
    for tf, sec in FRAMES:
        eng.hub.seed_candles("BTCUSD", tf, _flat_bars(200, 90000.0, sec, wiggle=20))
    eng.store.update_position(
        row["id"], instrument="BTCUSD", open_price=90000.0, initial_sl=89000.0,
        stop_loss=89000.0, take_profit=95000.0, broker_sl=None, broker_tp=None,
    )
    with rt.store.transaction() as conn:
        conn.execute(
            "UPDATE demo_positions SET instrument = 'BTCUSD', open_price = '90000.00',"
            " stop_loss = '89000.00', take_profit = '95000.00'"
        )
        conn.execute("UPDATE demo_orders SET instrument = 'BTCUSD'")
    now = utc_now()
    await rt.ingest_instrument_quote(
        TickSnapshot(
            instrument="BTCUSD", bid=Decimal("90100.00"), ask=Decimal("90110.00"), point_digits=2,
            source_timestamp=now, observed_at=now, source="exness_ws",
        ),
        streamed=True,
    )
    llm.actions = [_act(row, "modify_sltp", stopLoss="89500.00", takeProfit="94000.00")]
    await eng.guard._safe_step(BOT, "BTCUSD")  # noqa: SLF001
    [(_, user)] = llm.calls
    payload = user[user.index("kirim actions kosong.") :]
    ctx, _ = json.JSONDecoder().raw_decode(payload[payload.index("{") :])
    assert ctx["instrument"] == "BTCUSD" and ctx["quote"]["bid"].startswith("90100")
    assert [p["id"] for p in ctx["openPositions"]] == [row["position_id"]]
    stored = _row(rt, row)
    assert (stored["stop_loss"], stored["take_profit"]) == (89500.0, 94000.0)


# -- configs saved by older versions, HTTP ----------------------------------------------------


def test_old_guardian_block_is_dropped_and_the_config_kept(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    raw, _ = PyBotStore(rt.store).get_config(BOT)  # type: ignore[misc]
    old = {"mode": "active", "limits": {"maxCallsPerHour": 7}}
    raw["risk"]["riskPerTradeUsd"] = 0.77
    raw["aiGuardian"] = old
    raw["instrumentOverrides"] = {"XAUUSD": {"aiGuardian": old, "riskPerTradeUsd": 0.66}}
    raw["accountProfileOverrides"] = {"pro": {"aiGuardian": old, "riskPerTradeUsd": 0.55}}
    with rt.store.transaction() as conn:
        for table in ("python_bot_configs", "python_bot_config_revisions"):
            conn.execute(
                f"UPDATE {table} SET config_json = ? WHERE bot_id = ?",  # noqa: S608
                (json.dumps(raw), BOT),
            )
    eng = PyBotsEngine(rt)
    cfg = eng.config(BOT)[0]
    assert cfg.risk.riskPerTradeUsd == 0.77
    assert cfg.instrumentOverrides == {"XAUUSD": {"riskPerTradeUsd": 0.66}}
    assert cfg.accountProfileOverrides == {"pro": {"riskPerTradeUsd": 0.55}}
    assert eng.guard.enabled(BOT) is False  # the old mode does not switch the AI on
    assert "uardian" not in json.dumps(config_schema(BOT))
    assert validate_config(BOT, {**default_config(BOT), "aiGuardian": 5})


def test_http_contract(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from tests.test_execution_and_momentum_hardening import _settings

    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    base = "/v1/trading/python-bots"
    off = {
        "enabled": False, "watching": 0, "lastReviewAt": None, "waiting": None,
        "autoSlPlus": False, "blockedBy": None, "lastError": None,
    }
    with TestClient(app) as client:
        bots = client.get(base).json()
        items = bots["items"] if isinstance(bots, dict) else bots
        assert [b["aiAutopilot"] for b in items] == [off] * 2
        r = client.put(f"{base}/{BOT}/ai-autopilot", json={"enabled": True})
        assert r.status_code == 200 and r.json()["botId"] == BOT
        assert r.json()["aiAutopilot"] == {**off, "enabled": True, "autoSlPlus": True}
        assert client.get(f"{base}/{BOT}").json()["aiAutopilot"]["enabled"] is True
        r = client.put(f"{base}/{BOT}/ai-autopilot", json={"enabled": False, "updatedBy": "web"})
        assert r.json()["aiAutopilot"] == off
        assert client.put(f"{base}/{BOT}/ai-autopilot", json={}).status_code == 422
        assert client.put(f"{base}/nope/ai-autopilot", json={"enabled": True}).status_code == 404
        assert client.get(f"{base}/guardian/decisions").status_code == 404
        # no endpoint asks for a typed reason
        r = client.post(f"{base}/{BOT}/release-unknown-orders", json={"confirm": True})
        assert r.status_code == 200, r.text
        eng = app.state.runtime.pybots
        eng.store.update_state(BOT, execution_mode="live")  # state only: nothing can trade here
        risk = {"risk": {"riskPerTradeUsd": eng.config(BOT)[0].risk.riskPerTradeUsd * 2}}
        r = client.put(f"{base}/{BOT}/config", json={"config": risk})
        assert r.status_code == 409, r.text
        r = client.put(f"{base}/{BOT}/config", json={"config": risk, "confirmLive": True})
        assert r.status_code == 200, r.text


# -- automatic SL+ ----------------------------------------------------------------------------


async def _price(rt: TradingRuntime, bid: float) -> None:
    await rt.market_data.publish_tick(_tick(f"{bid:.3f}"))


def _r(row: dict[str, Any], price: float) -> float:
    return (price - row["open_price"]) / (row["open_price"] - row["initial_sl"])


@pytest.mark.asyncio
async def test_auto_sl_plus_follows_the_profit_without_the_model(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    guard, risk = rt.pybots.guard, row["open_price"] - row["initial_sl"]
    rt.pybots.store.update_position(row["id"], take_profit=None, best_price=row["open_price"])
    with rt.store.transaction() as conn:
        conn.execute("UPDATE demo_positions SET take_profit = NULL")
        conn.execute("UPDATE demo_orders SET take_profit = NULL")
    await _price(rt, row["open_price"] + 0.9 * risk)
    await guard.trail(BOT, "XAUUSD")
    assert _row(rt, row)["stop_loss"] == row["initial_sl"]  # still below 1R
    stops = []
    for at_r in (1.6, 2.6, 5.0):
        guard._trail_after.clear()  # noqa: SLF001
        await _price(rt, row["open_price"] + at_r * risk)
        await guard.trail(BOT, "XAUUSD")
        now = _row(rt, row)
        assert float((await _broker(rt, row)).stop_loss) == pytest.approx(now["stop_loss"])
        stops.append(_r(row, now["stop_loss"]))
    assert 0.5 <= stops[0] < stops[1] < stops[2] and stops[2] >= 4.0
    guard._trail_after.clear()  # noqa: SLF001
    await _price(rt, row["open_price"] + 4.6 * risk)
    await guard.trail(BOT, "XAUUSD")
    assert _r(row, _row(rt, row)["stop_loss"]) == stops[2]  # never loosened
    assert llm.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("off", ["switch", "setting", "permission", "kill"])
async def test_auto_sl_plus_respects_every_switch(tmp_path: Path, off: str) -> None:
    rt, row, _ = await _setup(tmp_path, on=off != "switch")
    if off == "kill":
        rt.kill_switch.trip(by="t", reason="uji")
    if off in ("setting", "permission"):
        column = "fast_profit_guard" if off == "setting" else "allow_modify_sltp"
        with rt.store.transaction() as conn:
            conn.execute(f"UPDATE autopilot_config SET {column} = 0")  # noqa: S608
    await _price(rt, row["open_price"] + 2 * (row["open_price"] - row["initial_sl"]))
    await rt.pybots.guard.trail(BOT, "XAUUSD")
    assert _row(rt, row)["stop_loss"] == row["initial_sl"]
    assert rt.pybots.guard.exit_levels(row, 0.2, 3) == []


@pytest.mark.asyncio
async def test_slow_model_does_not_hold_up_auto_sl_plus(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    gate, thinking = asyncio.Event(), asyncio.Event()

    async def think() -> None:
        thinking.set()
        await gate.wait()

    llm.hook = think
    review = asyncio.create_task(_step(rt))
    await asyncio.wait_for(thinking.wait(), 5)
    await _price(rt, row["open_price"] + 1.6 * (row["open_price"] - row["initial_sl"]))
    await rt.pybots.guard.trail(BOT, "XAUUSD")
    assert _r(row, _row(rt, row)["stop_loss"]) >= 0.5
    gate.set()
    await review


def test_auto_sl_plus_steps() -> None:
    from app.pybots.autopilot_trail import trail_levels, trail_stop
    from app.risk.ratchet import RatchetCurve

    curve = RatchetCurve.usd_sandbox()
    sell = {
        "side": "sell", "open_price": 100.0, "initial_sl": 102.0, "stop_loss": 102.0,
        "take_profit": 95.5, "best_price": 97.0,
    }
    kw: dict[str, Any] = {"digits": 2, "min_stop": 0.1, "commission": 0.0, "curve": curve}
    # peak 1.5R locks 0.5R on top of true break-even (one spread)
    got = trail_stop(sell, bid=96.9, ask=97.0, **kw)
    assert got is not None and got[0] == pytest.approx(98.9) and got[2] == 0.5
    # price already fell back past that lock: follow the profit left, not right under the price
    assert trail_stop(sell, bid=99.4, ask=99.5, **kw) is None
    held = {**sell, "stop_loss": 98.9}
    assert trail_stop(held, bid=96.9, ask=97.0, **kw) is None
    levels = trail_levels(held, spread=0.1, digits=2, commission=0.0, curve=curve)
    done = [(lv["price"], lv["done"]) for lv in levels]
    assert done == [(98.0, True), (97.0, True), (96.0, False)]


@pytest.mark.asyncio
async def test_status_tells_what_the_autopilot_is_doing(tmp_path: Path) -> None:
    rt, row, _ = await _setup(tmp_path)
    guard = rt.pybots.guard
    assert guard.status(BOT)["watching"] == 1 and guard.status(BOT)["lastReviewAt"] is None
    await _step(rt)
    assert guard.status(BOT)["lastReviewAt"] and guard.status(BOT)["waiting"] is None
    tick, old = rt.market_data.latest_tick, utc_now() - timedelta(minutes=5)
    assert tick is not None
    rt.market_data._latest = replace(tick, source_timestamp=old, observed_at=old)  # noqa: SLF001
    await _step(rt)
    assert "XAUUSD" in guard.status(BOT)["waiting"]


# -- bot-adaptive strategy guarding -----------------------------------------------------------


def _extract_ctx(user: str) -> dict[str, Any]:
    payload = user[user.index("kirim actions kosong.") :]
    ctx, _ = json.JSONDecoder().raw_decode(payload[payload.index("{") :])
    return ctx


@pytest.mark.asyncio
async def test_prompt_adapts_to_bot_strategy_and_isolates_autopilot_bias(tmp_path: Path) -> None:
    rt, _, llm = await _setup(tmp_path)
    # Seed an opposing AI Autopilot cycle log and trade journal entry on the same instrument.
    rt.store.record_autopilot_cycle(
        instrument="XAUUSD",
        mode=rt.active_mode,
        provider_label="hermes:test",
        engine_type="hermes",
        session_id=rt.store.get_active_autopilot_session_id(rt.active_mode),
        status="ok",
        price_bid="3652.00",
        price_ask="3652.20",
        analysis="**Planning:**\nSell jika harga naik ke 3653.00.\n**STATUS:** tunggu",
        actions=[],
        receipts=[],
    )
    rt.store.record_trade_journal_entry(
        {
            "mode": rt.active_mode,
            "dealId": "ai-old-1",
            "positionId": "ai-old-pos-1",
            "instrument": "XAUUSD",
            "side": "buy",
            "entrySource": "ai_autopilot",
            "entryPrice": "3650.00",
            "exitPrice": "3648.00",
            "pnlUsd": -2.0,
            "strategy": "trend_pullback",
        }
    )
    assert len(rt.store.list_trade_journal(rt.active_mode, limit=5)) == 1
    await _step(rt)
    [(system, user)] = llm.calls
    assert "BOT POSITION GUARD MODE" in system
    assert "counter-trend" in system.lower() and "NONAKTIF" in system
    assert "EARLY CUT-LOSS RULE" not in system
    assert "PHASE = ACTIVE" not in system
    assert "A+ Setups" not in system
    ctx = _extract_ctx(user)
    assert ctx["recentAutopilotMemory"] == []
    assert "tradeJournalFeedback" not in ctx


@pytest.mark.asyncio
async def test_prompt_reflects_reverse_signal_and_management_config(tmp_path: Path) -> None:
    rt, row, llm = await _setup(tmp_path)
    rt.pybots.update_config(
        BOT,
        {
            "strategy": {"reverseSignal": True},
            "management": {"beEnabled": True, "beTriggerValue": 0.75},
        },
        updated_by="t",
        reason="uji adaptasi",
    )
    await _step(rt)
    [(system, user)] = llm.calls
    assert "reverseSignal=true" in system
    assert "Script BE+ bot aktif" in system and "0.75" in system
    assert '"botTimeframe": "M5"' in user
    assert '"reverseSignal": true' in user
    assert '"currentR":' in user


@pytest.mark.asyncio
async def test_prompt_includes_custom_imported_bot_rules_and_timeframe(tmp_path: Path) -> None:
    from app.pybots import rules

    rt, _, llm = await _setup(tmp_path, on=False)
    definition = {
        "versi": 1,
        "nama": "Swing H1 Uji",
        "keterangan": "Strategi swing H1 tahan koreksi minor.",
        "instrumen": ["XAUUSD"],
        "timeframe": "H1",
        "buy": [{"kiri": "ema(20)", "op": ">", "kanan": "ema(50)"}],
        "stopLoss": {"atr": 2.0},
        "takeProfit": {"rr": 2.5},
        "keluar": {"buy": [{"kiri": "close", "op": "<", "kanan": "ema(50)"}]},
    }
    program = rules.parse(definition)
    created = rt.pybots.import_bot(program, replace_bot=None, by="t")
    custom_id = created["botId"]
    row = await _open_demo(rt, custom_id, bar_ts=2)
    rt.pybots.store.update_position(
        row["id"],
        opened_at=(datetime.now(UTC) - timedelta(minutes=10)).isoformat(),
        best_price=PRICE,
    )
    rt.pybots.store.update_state(custom_id, execution_mode="live", enabled=True)
    rt.pybots.set_ai_autopilot(custom_id, True, updated_by="t")
    await _step(rt, bot=custom_id)
    [(system, user)] = llm.calls
    assert "Swing H1 Uji" in system and "H1" in system
    assert "Strategi swing H1 tahan koreksi minor." in system + user
    assert "keluar BUY" in system and "EMA 50" in system
    assert '"botTimeframe": "H1"' in user


@pytest.mark.asyncio
async def test_fresh_losing_position_blocks_premature_close_but_allows_others(
    tmp_path: Path,
) -> None:
    rt, row, llm = await _setup(tmp_path)
    risk = row["open_price"] - row["initial_sl"]
    # 30 seconds old, moderate loss (-0.25R): close blocked, modify_sltp allowed.
    rt.pybots.store.update_position(
        row["id"],
        opened_at=(datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
    )
    await rt.market_data.publish_tick(_tick(f"{row['open_price'] - 0.25 * risk:.3f}"))
    llm.actions = [
        _act(row, "close_position", reason="tidak sesuai strategi AI"),
        _act(row, "modify_sltp", takeProfit=f"{row['open_price'] + 2.5 * risk:.3f}"),
    ]
    await _step(rt)
    stored = _row(rt, row)
    assert stored["status"] == "open"
    assert stored["take_profit"] == pytest.approx(row["open_price"] + 2.5 * risk, abs=1e-3)
    assert "tunggu minimal 300d" in _chat(rt)[0]
    [w] = rt.pybots.guard._watch.values()  # noqa: SLF001
    assert any("tunggu minimal 300d" in fb for fb in w.feedback)

    # Still 30 seconds old, but now in profit (+0.30R): close allowed.
    await rt.market_data.publish_tick(_tick(f"{row['open_price'] + 0.30 * risk:.3f}"))
    llm.actions = [_act(row, "close_position", reason="amankan profit")]
    await _step(rt)
    assert _row(rt, row)["status"] == "closed"

    # Fresh position at extreme shock loss (-0.90R): close allowed.
    row2 = await _open_demo(rt, BOT, bar_ts=3)
    risk2 = row2["open_price"] - row2["initial_sl"]
    rt.pybots.store.update_position(
        row2["id"],
        opened_at=(datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
    )
    await rt.market_data.publish_tick(_tick(f"{row2['open_price'] - 0.90 * risk2:.3f}"))
    llm.actions = [_act(row2, "close_position", reason="shock mendekati SL")]
    await _step(rt)
    assert _row(rt, row2)["status"] == "closed"

    # Position older than M5 grace window (6 minutes) at -0.25R: close allowed.
    row3 = await _open_demo(rt, BOT, bar_ts=4)
    risk3 = row3["open_price"] - row3["initial_sl"]
    rt.pybots.store.update_position(
        row3["id"],
        opened_at=(datetime.now(UTC) - timedelta(minutes=6)).isoformat(),
    )
    await rt.market_data.publish_tick(_tick(f"{row3['open_price'] - 0.25 * risk3:.3f}"))
    llm.actions = [_act(row3, "close_position", reason="invalidation M5")]
    await _step(rt)
    assert _row(rt, row3)["status"] == "closed"

