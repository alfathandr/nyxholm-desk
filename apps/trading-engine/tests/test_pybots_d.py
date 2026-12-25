"""Python bots, part D: strategy.reverseSignal."""

from __future__ import annotations

import pytest

from app.pybots.config import BOT_IDS, default_config, validate_config
from app.pybots.strategies import EntrySignal, reverse_signal


def _buy() -> EntrySignal:
    return EntrySignal("buy", 3650.20, 3649.60, 3651.80, "sweep", 100)


def _sell() -> EntrySignal:
    return EntrySignal("sell", 3650.00, 3650.60, 3648.40, "sweep", 100)


def test_reverse_buy_becomes_sell_with_same_distances() -> None:
    out = reverse_signal(_buy(), spread=0.20)
    assert out.side == "sell"
    assert out.entry == pytest.approx(3650.00)  # ask -> bid
    assert out.entry - out.stop_loss == pytest.approx(-0.60)  # SL above entry
    assert out.take_profit == pytest.approx(3650.00 - 1.60)
    assert out.risk_distance == pytest.approx(_buy().risk_distance)
    assert out.rr == pytest.approx(_buy().rr)
    assert out.meta["reversed"] is True and out.meta["originalSide"] == "buy"
    assert out.reason.startswith("[REVERSE]")


def test_reverse_sell_becomes_buy_and_keeps_stop_loss() -> None:
    out = reverse_signal(_sell(), spread=0.20)
    assert out.side == "buy"
    assert out.entry == pytest.approx(3650.20)  # bid -> ask
    assert out.stop_loss < out.entry < out.take_profit  # SL below, TP above
    assert out.stop_loss is not None


def test_reverse_without_tp_and_without_spread() -> None:
    sig = EntrySignal("buy", 100.0, 99.0, None, "x", 1)
    out = reverse_signal(sig, None)
    assert out.side == "sell" and out.take_profit is None
    assert out.entry == 100.0 and out.stop_loss == pytest.approx(101.0)


def test_reverse_twice_returns_original_geometry() -> None:
    once = reverse_signal(_buy(), 0.2)
    twice = reverse_signal(once, 0.2)
    assert twice.side == "buy"
    assert twice.entry == pytest.approx(_buy().entry)
    assert twice.stop_loss == pytest.approx(_buy().stop_loss)
    assert twice.take_profit == pytest.approx(_buy().take_profit)


@pytest.mark.parametrize("bot", sorted(BOT_IDS))
def test_reverse_signal_config_default_off_and_settable(bot: str) -> None:
    cfg = default_config(bot)
    assert cfg["strategy"]["reverseSignal"] is False
    cfg["strategy"]["reverseSignal"] = True
    assert validate_config(bot, cfg).strategy["reverseSignal"] is True


def test_effective_strategy_exposes_reverse_signal() -> None:
    from app.pybots.config import effective_config

    cfg = default_config("mm_hunter")
    cfg["strategy"]["reverseSignal"] = True
    eff = effective_config(validate_config("mm_hunter", cfg), "XAUUSD", None)
    assert eff.strategy.reverseSignal is True
    off = effective_config(
        validate_config("mm_hunter", default_config("mm_hunter")), "XAUUSD", None
    )
    assert off.strategy.reverseSignal is False
