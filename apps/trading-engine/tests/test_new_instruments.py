"""XAGUSD, GBPUSD and USDJPY. USD/JPY moves in yen, so every amount of money is converted."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest

from app import instruments
from app.domain import InstrumentSpec, TickSnapshot, compute_hedged_used_margin
from app.instruments import (
    SUPPORTED_INSTRUMENTS,
    evaluate_market_hours,
    get_instrument_profile,
    note_price,
)
from app.ledger.store import TradingStore
from app.market_data.gateway import MarketDataGateway
from app.pybots.config import default_config
from app.risk.guard import MANUAL_SOURCE, HardRiskGuard, RiskEvaluationInput
from app.risk.halt import DualKillSwitch
from app.runtime import _live_spec_mismatch
from app.schemas.trading import TradingOpenPositionRequest, TradingRiskLimits
from tests.pg import db_url
from tests.test_pybots_f import FakeBroker, _adapter, _q
from tests.test_risk_guard_and_ledger import _account

JPY = InstrumentSpec(instrument="USDJPY", point_digits=3, contract_size=D("100000"))


@pytest.fixture(autouse=True)
def yen_at_160(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(instruments, "_QUOTED_AT", {"USDJPY": D("160")})
    yield


@pytest.mark.parametrize("symbol", SUPPORTED_INSTRUMENTS)
def test_profile_thresholds_make_sense_together(symbol: str) -> None:
    p = get_instrument_profile(symbol)
    assert p.symbol == symbol and p.point_digits in p.allowed_digits
    assert p.min_sl_distance <= p.default_sl_dist < p.default_tp_dist
    assert p.default_max_spread < p.min_sl_distance
    assert p.min_sl_floor < p.armed_stale_distance
    assert p.fvg_min_size["M1"] < p.fvg_min_size["M5"] < p.fvg_min_size["H4"]
    # The default spread caps in price and in USD agree about what is too wide.
    cost = p.spread_cost_usd(p.default_max_spread)
    assert D("0.5") <= cost / p.default_max_spread_cost_usd <= D("1.6")
    # Risk of the default stop at the smallest lot stays small on every instrument.
    assert D("1") <= p.pnl_usd(p.default_sl_dist, p.volume_min) <= D("4")


def test_usd_quotes_keep_the_contract_size_of_the_broker() -> None:
    for sym in SUPPORTED_INSTRUMENTS:
        p = get_instrument_profile(sym)
        spec = InstrumentSpec(instrument=sym, contract_size=p.lot_size)
        if sym == "USDJPY":
            assert spec.in_usd().contract_size == D("625")
        else:
            assert p.contract_size == p.lot_size and spec.in_usd() is spec


def test_a_yen_move_is_worth_its_dollars() -> None:
    p = get_instrument_profile("USDJPY")
    # 0.10 lot, 32 pips: 10,000 USD x 0.32 yen = 3,200 yen = 20 USD at 160.
    assert p.pnl_usd(D("0.32"), D("0.10")) == D("20")
    assert p.price_distance_for_usd(D("20"), D("0.10")) == D("0.320")
    # A dollar is the base of the pair, so its margin does not depend on the price.
    assert compute_hedged_used_margin(
        buy_vol=D("1"), buy_notional=D("160"), sell_vol=D(0), sell_notional=D(0),
        contract_size=p.contract_size, leverage=D("500"),
    ) == D("200")


@pytest.mark.asyncio
async def test_the_live_quote_sets_the_rate() -> None:
    note_price("EURUSD", D("1.1"))
    note_price("AUDUSD", D("0.6"))
    assert instruments._QUOTED_AT == {"USDJPY": D("160")}
    now = datetime.now(UTC)
    gateway = MarketDataGateway("USDJPYm")
    tick = TickSnapshot("USDJPYm", D("125.000"), D("125.010"), 3, now, now, "exness_ws")
    await gateway.publish_tick(tick)
    assert get_instrument_profile("USDJPY").contract_size == D("800")


@pytest.mark.asyncio
async def test_position_and_equity_of_a_yen_pair_are_in_usd() -> None:
    broker = FakeBroker()
    broker.positions = [
        {"position_id": "9", "instrument": "USDJPY", "direction": "sell", "volume": "0.10",
         "open_price": "160.320", "swap": "0"}
    ]
    quote = _q("USDJPY", "159.990", "160.000", 3)
    for active in (True, False):
        adapter, rest = _adapter(broker, specs={"USDJPY": JPY.in_usd()}, quotes={"USDJPY": quote},
                                 active_quote=quote if active else None)
        if active:
            rest._instrument_spec = JPY
        try:
            [pos] = await adapter.list_positions(quote if active else None)
            assert pos.floating_pnl == "20.00"
            account = await adapter.get_account(quote if active else None)
            assert D(account.equity) == D("1020")
            if active:
                assert D(account.contract_size) == D("625")
        finally:
            await rest.aclose()


@pytest.mark.asyncio
async def test_an_active_yen_order_is_not_taken_for_a_cross_symbol() -> None:
    broker = FakeBroker()
    broker.open_responses = [httpx.Response(202, json={"status": "accepted", "operation_id": "1"})]
    quote = _q("USDJPY", "159.990", "160.000", 3)
    adapter, rest = _adapter(broker, active_quote=quote)
    rest._instrument_spec = JPY
    adapter.async_op_timeout_seconds = 0.01
    try:
        await adapter.open_position(
            TradingOpenPositionRequest(side="buy", volume="0.10", stopLoss="159.6804"), quote, "c1"
        )
    finally:
        await rest.aclose()
    [call] = broker.mutations()
    assert call[2]["instrument"] == "USDJPY" and call[2]["stop_loss_price"] == "159.680"


@pytest.mark.parametrize(("lot", "ok"), [("0.10", True), ("0.12", False)])
def test_risk_per_trade_counts_dollars(tmp_path: Path, lot: str, ok: bool) -> None:
    """0.32 yen at 0.10 lot is 20 USD. Counted in yen it would be 3,200 and always refused."""
    store = TradingStore(db_url(tmp_path / "t.db"), audit_jsonl_path=tmp_path / "a.jsonl")
    limits = TradingRiskLimits(
        maxLotPerTrade="1.00", maxTotalLots="1.00", maxRiskPerTradeUsd="22.00"
    )
    decision = HardRiskGuard(store, DualKillSwitch(tmp_path / "HALT", store)).evaluate(
        RiskEvaluationInput(
            source=MANUAL_SOURCE, side="buy", volume=lot, instrument="USDJPY",
            stop_loss="159.680",
        ),
        account=_account(), quote=_q("USDJPY", "159.995", "160.000", 3), limits=limits,
        instrument_spec=JPY.in_usd(),
    )
    assert any("RISK" in r.upper() for r in decision.reasons) is not ok, decision.reasons


def test_the_broker_spec_check_compares_what_the_broker_states() -> None:
    raw = {"instrument": "USDJPY", "trade_mode": "enabled", "contract_size": "100000",
           "volume_min": "0.01", "volume_step": "0.01", "volume_max": "200", "point_digits": 3}
    assert _live_spec_mismatch("USDJPY", "USDJPY", JPY, JPY, raw) is None


def test_market_hours_of_the_new_instruments() -> None:
    # Wednesday 22:30 UTC in winter is the daily break of metals. Forex trades through it.
    at = datetime(2026, 1, 7, 22, 30, tzinfo=UTC)
    silver = evaluate_market_hours("XAGUSD", at)
    assert silver.status == "closed_daily_break" and silver.reason.startswith("XAG/USD")
    assert evaluate_market_hours("GBPUSD", at).is_open
    assert evaluate_market_hours("USDJPY", at).is_open
    assert not evaluate_market_hours("USDJPY", datetime(2026, 1, 10, 12, tzinfo=UTC)).is_open


@pytest.mark.parametrize("bot", ["mm_hunter", "trend_runner"])
def test_the_bots_trade_them_only_after_the_user_turns_them_on(bot: str) -> None:
    chosen = default_config(bot)["instruments"]
    assert chosen and not {"XAGUSD", "GBPUSD", "USDJPY"} & set(chosen)
