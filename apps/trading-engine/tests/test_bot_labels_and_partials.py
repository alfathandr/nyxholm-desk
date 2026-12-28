"""Every notification names the bot or AI that acted, with the real lot size, and a partial close
says what is still running. Broker answers are mocked; nothing leaves the process."""

from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.domain import utc_now
from app.pybots.strategies import manage_actions, sl_safe
from app.runtime import CloseIntent, TradingRuntime, final_close_deals, first_lot
from app.runtime import bot_fields as _bot_fields
from app.schemas.trading import TradingPosition
from tests.test_autopilot_guard import _setup as guard_setup
from tests.test_exit_plan import _context, _pos
from tests.test_notifications import _make_real_test_runtime, _tick
from tests.test_pybots_recovery import _live_row

PID = "ex-1"


class Broker:
    """One BUY 0.02 @ 3650 on a mocked Exness account."""

    def __init__(self) -> None:
        self.volume = "0.02"
        self.deals: list[dict[str, Any]] = []

    def close(self, volume: str, price: str, profit: str, left: str = "0", **more: Any) -> None:
        self.volume = left
        self.deals.append(
            {
                "deal_id": f"d{len(self.deals)}",
                "position_id": PID,
                "type": "close",
                "instrument": "XAUUSD",
                "direction": "buy",
                "volume": volume,
                "price": price,
                "profit": profit,
                "commission": "0",
                "swap": "0",
                "event_time": utc_now().isoformat(),
                **more,
            }
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            positions = [
                {
                    "position_id": PID,
                    "instrument": "XAUUSD",
                    "direction": "buy",
                    "volume": self.volume,
                    "open_price": "3650.00",
                    "commission": "0",
                    "swap": "0",
                }
            ]
            state = {"balance": "1000.00", "equity": "1000.00", "used_margin": "0"}
            return httpx.Response(
                200,
                json={
                    "account_state": state,
                    "positions": positions if self.volume != "0" else [],
                    "orders": [],
                },
            )
        if "/deals" in request.url.path or "/history" in request.url.path:
            return httpx.Response(200, json={"items": self.deals})
        return httpx.Response(200, json={})


async def _real(tmp_path: Path) -> tuple[TradingRuntime, list[dict[str, Any]], Broker]:
    broker = Broker()
    rt, sent = await _make_real_test_runtime(tmp_path, broker)
    rt.notifier.bot_fields_fn = rt._notification_bot_fields  # the helper replaced the notifier
    await _poll(rt)
    row = _live_row(rt, PID)
    rt.pybots.store.update_position(
        row["id"], account_key=rt._origin_account_key(), volume=0.02, initial_volume=0.02
    )
    assert sent == []
    return rt, sent, broker


async def _poll(rt: TradingRuntime, bid: str = "3654.00") -> None:
    assert rt.real is not None
    rt._last_real_position_poll_at = 0.0
    rt.real.invalidate_cache()
    await rt._on_tick(_tick(bid, f"{Decimal(bid) + Decimal('0.2')}"))
    await rt.notifier.drain()


async def _event(rt: TradingRuntime, **ev: Any) -> None:
    await rt._on_exness_event({"event_type": "position_event", "position_id": PID, **ev})
    await rt.notifier.drain()


def _intent(partial: bool = False, volume: str = "0.02", actor: str = "") -> CloseIntent:
    return CloseIntent(
        source="python_bot",
        trigger="ai_close" if actor else "bot_close",
        reason="MM Hunter: time-decay",
        partial=partial,
        volume=Decimal(volume),
        cid="c1",
        actor=actor,
        at=time.monotonic(),
    )


@pytest.mark.asyncio
async def test_poll_before_the_ledger_still_names_the_bot(tmp_path: Path) -> None:
    rt, sent, broker = await _real(tmp_path)
    # the poll saw the position first and wrote the EXTERNAL placeholder
    with rt.store.connect() as conn:
        [stored] = conn.execute("SELECT origin FROM position_origins").fetchall()
    assert stored["origin"] == "EXTERNAL"
    assert rt.origins.get_origin(PID) == "PYTHON_BOT"
    assert rt.origins.origin_map()[PID] == "PYTHON_BOT"
    assert _bot_fields(rt, PID, "EXTERNAL")["bot_id"] == "mm_hunter"
    await _poll(rt)  # and the row is corrected
    with rt.store.connect() as conn:
        [stored] = conn.execute("SELECT origin FROM position_origins").fetchall()
    assert stored["origin"] == "PYTHON_BOT"
    broker.close("0.02", "3654.00", "8.00")
    await _poll(rt)
    assert [(e["botId"], e["botName"], e["volume"]) for e in sent] == [
        ("mm_hunter", "MM Hunter", "0.02")
    ]


@pytest.mark.asyncio
async def test_unbooked_bot_position_is_not_manual(tmp_path: Path) -> None:
    rt, _, _ = await _real(tmp_path)
    assert _bot_fields(rt, "new", "PYTHON_BOT")["bot_name"] == "Bot Python"
    assert _bot_fields(rt, "new", "MANUAL")["bot_id"] == "manual"


@pytest.mark.asyncio
async def test_parked_origin_replaces_the_external_placeholder(tmp_path: Path) -> None:
    rt, _, _ = await _real(tmp_path)
    org = rt.origins
    org.register(None, "AI_AUTOPILOT", client_order_id="abc")
    org.register("p2", "EXTERNAL")
    assert org.bind_parked("cid:abc", "p2") is True
    assert org.get_origin("p2") == "AI_AUTOPILOT"
    org.register(None, "MANUAL", client_order_id="def")
    assert org.bind_parked("cid:def", "p2") is False  # a known origin is never replaced
    assert org.get_origin("p2") == "AI_AUTOPILOT"


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", ["", "ai_autopilot"])
async def test_closed_event_with_zero_volume_reports_lots_and_who_closed(
    tmp_path: Path, actor: str
) -> None:
    rt, sent, broker = await _real(tmp_path)
    rt._close_intents[PID] = _intent(actor=actor)
    broker.volume = "0"
    # the broker event arrives before the answer to our own close request
    await _event(rt, state="closed", direction="buy", volume="0", close_price="3654.00", profit="8")
    [ev] = sent
    assert ev["volume"] == "0.02"
    assert ev["source"] == "python_bot" and ev["reason"] == "MM Hunter: time-decay"
    assert ev["closeTrigger"] == ("ai_close" if actor else "bot_close")
    assert ev.get("actor", "") == actor


@pytest.mark.asyncio
async def test_broker_stop_wins_over_our_own_close(tmp_path: Path) -> None:
    rt, sent, broker = await _real(tmp_path)
    rt._close_intents[PID] = _intent()
    broker.volume = "0"
    await _event(
        rt, state="closed", volume="0", close_price="3648.00", profit="-4", reason="sl_triggered"
    )
    assert [e["closeTrigger"] for e in sent] == ["sl"]


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [True, False])
async def test_partial_then_final_close(tmp_path: Path, own: bool) -> None:
    rt, sent, broker = await _real(tmp_path)
    if own:
        rt._close_intents[PID] = _intent(partial=True, volume="0.01")
    broker.close("0.01", "3654.10", "4.10", left="0.01")
    await rt._on_exness_event(
        {
            "event_type": "transaction_event",
            "transaction": {"deal": broker.deals[0]},
            **broker.deals[0],
        }
    )
    await _poll(rt)
    await _poll(rt)
    [part] = sent
    assert part["partial"] is True and part["botId"] == "mm_hunter"
    assert (part["volume"], part["remainingVolume"]) == ("0.01", "0.01")
    assert (part["netPnl"], part["floatingPnl"]) == ("4.10", "4.00")
    assert part["exitPrice"] == "3654.10"  # the broker's fill
    assert part["source"] == ("python_bot" if own else "broker")
    # the rest closes later: only its own lots and result
    broker.close("0.01", "3656.00", "6.00")
    await _poll(rt, "3656.00")
    final = sent[-1]
    assert len(sent) == 2 and not final.get("partial")
    assert (final["volume"], final["netPnl"]) == ("0.01", "6.00")


def test_lot_helpers() -> None:
    assert first_lot("0", None, "0.00", "x", "0.03") == "0.03"
    assert first_lot("0") == ""

    class Deal:
        def __init__(self, volume: str) -> None:
            self.volume = volume

    a, b, c = Deal("0.02"), Deal("0.01"), Deal("0.01")
    assert final_close_deals([a, b, c], "0.02") == [b, c]
    assert final_close_deals([a, b, c], "") == [a, b, c]


@pytest.mark.asyncio
async def test_demo_partial_close_reports_the_remainder(tmp_path: Path) -> None:
    rt, row, _ = await guard_setup(tmp_path, on=False, volume=0.03)
    sent: list[dict[str, Any]] = []
    rt.notifier.emit = lambda p, **kw: sent.append(p)  # type: ignore[method-assign,assignment]
    pid = row["position_id"]
    [before] = await rt.demo.list_positions(rt.market_data.latest_tick)
    assert isinstance(before, TradingPosition)
    ack = await rt.close_position_guarded(
        pid, volume=Decimal("0.01"), quote=rt.market_data.latest_tick, source="python_bot"
    )
    assert ack.status == "confirmed"
    [ev] = [p for p in sent if p["event"] == "position_closed"]
    assert ev["partial"] is True
    assert (ev["volume"], ev["remainingVolume"]) == ("0.01", "0.02")
    assert Decimal(ev["floatingPnl"]) == pytest.approx(Decimal(before.floating_pnl) * 2 / 3, abs=1)
    # the bot's own record follows, so its next partial TP is sized from what is open
    rt.pybots.store.update_state("mm_hunter", execution_mode="live")
    await rt.pybots._manage("mm_hunter", rt.pybots.store.get_state("mm_hunter"))
    assert (rt.pybots.store.position(row["id"]) or {})["volume"] == pytest.approx(0.02)


# -- trailing -------------------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_mm_hunter_trailing_follows_and_never_loosens(side: str) -> None:
    d = 1 if side == "buy" else -1
    pos = _pos(side=side, initial_sl=100 - d, stop_loss=100 - d, take_profit=100 + 2 * d)
    stops = []
    for move in (0.5, 1.2, 1.4, 1.8, 1.5):
        pos["best_price"] = 100 + d * max(move, abs((pos["best_price"] or 100) - 100))
        acts = manage_actions("mm_hunter", _context("mm_hunter", {}, 100 + d * move, side), pos)
        for act in acts:
            pos["stop_loss"], pos["sl_state"] = act.new_sl, act.sl_state
        stops.append(round((pos["stop_loss"] - 100) * d, 2))
    assert stops == [-1, -1, 0.77, 0.99, 0.99]


def test_own_trail_settings_replace_the_built_in_trailing() -> None:
    mg = {"trailEnabled": True, "trailArmValue": 5.0}
    pos = _pos(take_profit=102.0, best_price=101.6)
    assert manage_actions("mm_hunter", _context("mm_hunter", {"management": mg}, 101.6), pos) == []


def test_stop_at_exactly_one_spread_is_allowed() -> None:
    ctx = _context("mm_hunter", {}, 101.0)
    assert sl_safe(_pos(), ctx.bid - ctx.spread, ctx)
    assert not sl_safe(_pos(), ctx.bid - ctx.spread / 2, ctx)


def test_break_even_after_a_partial_is_retried() -> None:
    mg = {"partialEnabled": True, "partialMoveToBe": True}
    over = {"management": mg, "strategy": {"trailingEnabled": False}}
    pos = _pos(volume=0.01, partial_done=1)  # the partial was made, its SL move was refused
    [act] = manage_actions("mm_hunter", _context("mm_hunter", over, 101.0), pos)
    assert act.kind == "modify_sl" and act.sl_state == "be_plus" and act.new_sl > 100


@pytest.mark.asyncio
async def test_a_short_peak_between_cycles_moves_the_stop(tmp_path: Path) -> None:
    rt, row, _ = await guard_setup(tmp_path, on=False)
    eng = rt.pybots
    entry, tp = float(row["open_price"]), float(row["take_profit"])
    st = eng.store.get_state("mm_hunter")
    await eng._manage("mm_hunter", st)
    peak = entry + (tp - entry) * 0.95
    for px in (peak, entry + (tp - entry) * 0.75):  # both ticks inside one management step
        tick = _tick(f"{px:.3f}", f"{px + 0.2:.3f}")
        await rt.market_data.publish_tick(tick)
        eng.hub.on_tick(tick)
    await eng._manage("mm_hunter", st)
    got = eng.store.position(row["id"]) or {}
    assert got["best_price"] == pytest.approx(peak, abs=0.01)
    assert got["stop_loss"] == pytest.approx(entry + (peak - entry) * 0.55, abs=0.05)
    [pos] = await rt.demo.list_positions(rt.market_data.latest_tick)
    assert float(pos.stop_loss) == pytest.approx(got["stop_loss"], abs=0.01)
