"""Live multi-instrument execution (Exness live adapter per symbol) and simulated parity.

Every Exness call goes to an in-process ``httpx.MockTransport`` (no broker is contacted). The
doc page names cited below are the official Exness Trading API pages (exness-api.com):
``open-position``, ``close-position``, ``place-pending-order``, ``modify-order``,
``get-instrument-condition``, ``get-ws-ticks``, ``runtime-semantics`` and ``troubleshooting``
(Trading Error Codes), plus the OpenAPI schemas named in each test.

Nothing here proves behavior on a real Exness account; it proves what the engine SENDS and
what it REFUSES to send.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from app.domain import InstrumentSpec, TickSnapshot
from app.exness.client import (
    ExnessRealAdapter,
    ExnessRestClient,
    ExnessWsClient,
    commission_roundtrip_from_settings,
    quantize_request_price,
)
from app.runtime import TradingRuntime
from app.schemas.trading import TradingModifyOrderRequest, TradingOpenPositionRequest
from tests.sim_broker import SimRuntime, sim_app
from tests.test_execution_and_momentum_hardening import _settings, _tick
from tests.test_pybots import _rt

BASE = "/v1/trading/python-bots"

XAU_SPEC = InstrumentSpec(
    instrument="XAUUSDm",
    point_digits=3,
    contract_size=Decimal("100"),
    volume_min=Decimal("0.01"),
    volume_max=Decimal("200"),
    volume_step=Decimal("0.01"),
    exec_mode="market",
)
BTC_SPEC = InstrumentSpec(
    instrument="BTCUSDm",
    point_digits=2,
    contract_size=Decimal("1"),
    volume_min=Decimal("0.01"),
    volume_max=Decimal("100"),
    volume_step=Decimal("0.01"),
    exec_mode="market",
)
ETH_SPEC = InstrumentSpec(
    instrument="ETHUSDm",
    point_digits=2,
    contract_size=Decimal("1"),
    volume_min=Decimal("0.10"),
    volume_max=Decimal("1000"),
    volume_step=Decimal("0.10"),
    exec_mode="market",
)
# getInstrumentCondition response for BTCUSDm (InstrumentConditionResponse field names)
BTC_COND = {
    "instrument": "BTCUSDm",
    "point_digits": 2,
    "contract_size": "1",
    "volume_min": "0.01",
    "volume_max": "100",
    "volume_step": "0.01",
    "trade_mode": "enabled",
    "exec_mode": "market",
    "calc_mode": "cfd_leverage",
}


def _q(inst: str, bid: str, ask: str, digits: int = 2, *, age_s: float = 0.0) -> TickSnapshot:
    now = datetime.now(UTC) - timedelta(seconds=age_s)
    return TickSnapshot(
        instrument=inst,
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=digits,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


class FakeBroker:
    """Per-symbol fake of the Exness REST endpoints the adapter uses."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any], dict[str, str], str]] = []
        self.positions: list[dict[str, Any]] = []
        self.orders: list[dict[str, Any]] = []
        self.conditions: dict[str, dict[str, Any]] = {"BTCUSDm": dict(BTC_COND)}
        self.open_responses: list[httpx.Response | Exception] = []
        self.close_responses: list[httpx.Response] = []

    def mutations(self) -> list[tuple[str, str, dict[str, Any], dict[str, str], str]]:
        return [c for c in self.calls if c[0] != "GET"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        self.calls.append(
            (
                request.method,
                path,
                body,
                dict(request.url.params),
                request.headers.get("EXN-IDEMPOTENCY-KEY", ""),
            )
        )
        if path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {"balance": "1000.00", "equity": "1000.00"},
                    "positions": self.positions,
                    "orders": self.orders,
                },
            )
        if path.endswith("/conditions"):
            sym = path.strip("/").split("/")[-2]
            cond = self.conditions.get(sym)
            if cond is None:
                return httpx.Response(
                    404, json={"code": 4000, "error_message": "MARKET_INSTRUMENT_NOT_FOUND"}
                )
            return httpx.Response(200, json=cond)
        if path.endswith("/deals"):
            return httpx.Response(200, json={"items": [], "has_more": False})
        if request.method == "POST" and path.endswith("/positions"):
            if self.open_responses:
                nxt = self.open_responses.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt
            return httpx.Response(202, json={"operation_id": "op-1", "status": "accepted"})
        if request.method == "DELETE" and "/positions/" in path:
            if self.close_responses:
                return self.close_responses.pop(0)
            return httpx.Response(202, json={"operation_id": "op-c", "status": "accepted"})
        if request.method in ("POST", "PATCH", "DELETE"):
            return httpx.Response(202, json={"operation_id": "op-o", "status": "accepted"})
        return httpx.Response(500, json={"code": 3, "error_message": f"unexpected {path}"})


def _adapter(
    broker: FakeBroker,
    *,
    specs: dict[str, InstrumentSpec] | None = None,
    quotes: dict[str, TickSnapshot] | None = None,
    active_quote: TickSnapshot | None = None,
) -> tuple[ExnessRealAdapter, ExnessRestClient]:
    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.test",
        api_key="k",
        private_key=Ed25519PrivateKey.generate(),
        account_id="777",
        transport=httpx.MockTransport(broker.handler),
    )
    rest.access_point = "https://ap.exness.test"
    rest._account_settings = {"currency": "USD", "account_type": "standard"}  # noqa: SLF001
    rest._instrument_spec = XAU_SPEC  # noqa: SLF001
    adapter = ExnessRealAdapter(rest)
    table = {"BTCUSD": BTC_SPEC, "ETHUSD": ETH_SPEC} if specs is None else specs
    book = quotes or {}
    adapter.spec_provider = table.get
    adapter.instrument_quote_provider = book.get
    adapter.quote_provider = lambda: active_quote
    return adapter, rest


# ---------------------------------------------------------------------------------------------
# adapter: the order goes out with ITS symbol and spec (open-position)
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_btc_live_order_is_sent_as_btc_symbol_never_xau() -> None:
    """open-position: ``instrument`` is the broker symbol of the order, prices use that
    symbol's point_digits (InstrumentPriceString), the idempotency key is the client id."""
    broker = FakeBroker()
    adapter, rest = _adapter(broker)
    try:
        ack = await adapter.open_position(
            TradingOpenPositionRequest(
                instrument="BTCUSD",
                side="buy",
                volume="0.02",
                stopLoss="89900.126",
                takeProfit="91000.004",
            ),
            _q("BTCUSD", "90000.00", "90010.00"),
            "mm_hunter:BTCUSD:1:buy:1",
        )
        assert ack.status == "accepted"
        xau = await adapter.open_position(
            TradingOpenPositionRequest(
                instrument="XAUUSD", side="sell", volume="0.01", stopLoss="3660.0004"
            ),
            _q("XAUUSDm", "3650.000", "3650.300", 3),
            "mm_hunter:XAUUSD:1:sell:1",
        )
        assert xau.status == "accepted"
    finally:
        await rest.aclose()
    posts = [c for c in broker.mutations() if c[0] == "POST"]
    assert [p[2]["instrument"] for p in posts] == ["BTCUSDm", "XAUUSDm"]
    assert posts[0][2]["stop_loss_price"] == "89900.13"
    assert posts[0][2]["take_profit_price"] == "91000.00"
    assert posts[1][2]["stop_loss_price"] == "3660.000"
    assert posts[0][4] == "mm_hunter:BTCUSD:1:buy:1"
    assert posts[1][4] == "mm_hunter:XAUUSD:1:sell:1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("req", "quote", "reason"),
    [
        # a quote of another symbol never prices the order
        (
            dict(instrument="BTCUSD", volume="0.01", stopLoss="89000.00"),
            _q("XAUUSDm", "3650.000", "3650.300", 3),
            "QUOTE_SYMBOL_MISMATCH",
        ),
        # unsupported symbol is refused, never mapped to the default instrument (XAU)
        (
            dict(instrument="USDJPY", volume="0.01", stopLoss="150.000"),
            _q("USDJPY", "150.100", "150.120", 3),
            "SYMBOL_NOT_SUPPORTED",
        ),
        # supported, but no broker spec on this account
        (
            dict(instrument="EURUSD", volume="0.01", stopLoss="1.08000"),
            _q("EURUSD", "1.08500", "1.08510", 5),
            "SYMBOL_SPEC_MISSING",
        ),
        # troubleshooting 5001/5002/5003 checked locally against the symbol's own spec
        (
            dict(instrument="ETHUSD", volume="0.05", stopLoss="3000.00"),
            _q("ETHUSD", "3100.00", "3101.00"),
            "TRADING_RULE_VOLUME_TOO_SMALL",
        ),
        (
            dict(instrument="ETHUSD", volume="0.15", stopLoss="3000.00"),
            _q("ETHUSD", "3100.00", "3101.00"),
            "TRADING_RULE_INVALID_VOLUME_STEP",
        ),
        (
            dict(instrument="BTCUSD", volume="150", stopLoss="89000.00"),
            _q("BTCUSD", "90000.00", "90010.00"),
            "TRADING_RULE_VOLUME_TOO_LARGE",
        ),
        # SL is mandatory for a live order on a non-active symbol
        (
            dict(instrument="BTCUSD", volume="0.01"),
            _q("BTCUSD", "90000.00", "90010.00"),
            "STOP_LOSS_REQUIRED",
        ),
    ],
)
async def test_cross_symbol_order_refused_before_any_broker_call(
    req: dict[str, Any], quote: TickSnapshot, reason: str
) -> None:
    broker = FakeBroker()
    adapter, rest = _adapter(broker)
    try:
        order = (
            _req_without_sl(req)
            if "stopLoss" not in req
            else (TradingOpenPositionRequest(side="buy", **req))
        )
        with pytest.raises(ValueError, match=reason):
            await adapter.open_position(order, quote, "cid-x")
    finally:
        await rest.aclose()
    assert broker.mutations() == []


def _req_without_sl(req: dict[str, Any]) -> TradingOpenPositionRequest:
    """The request schema already requires stopLoss; bypass it to prove the adapter and the
    guard refuse an SL-less order on their own (defense in depth)."""
    full = TradingOpenPositionRequest(side="buy", stopLoss="1", **req)
    return full.model_copy(update={"stop_loss": None})


@pytest.mark.asyncio
async def test_timeout_is_not_retried_and_same_key_on_resubmit() -> None:
    """runtime-semantics: a request without a response is UNKNOWN; the adapter never resends
    on its own. A resubmit reuses EXN-IDEMPOTENCY-KEY, so the broker returns the original
    operation instead of executing twice."""
    broker = FakeBroker()
    broker.open_responses = [httpx.ReadTimeout("no response")]
    adapter, rest = _adapter(broker)
    req = TradingOpenPositionRequest(
        instrument="BTCUSD", side="buy", volume="0.01", stopLoss="89900.00"
    )
    quote = _q("BTCUSD", "90000.00", "90010.00")
    try:
        with pytest.raises(httpx.ReadTimeout):
            await adapter.open_position(req, quote, "cid-same")
        assert len(broker.mutations()) == 1
        await adapter.open_position(req, quote, "cid-same")
    finally:
        await rest.aclose()
    keys = [c[4] for c in broker.mutations()]
    assert keys == ["cid-same", "cid-same"]
    assert all(c[2]["instrument"] == "BTCUSDm" for c in broker.mutations())


# ---------------------------------------------------------------------------------------------
# adapter: close / SLTP / modify / list on the position's own symbol
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_eur_position_reprices_with_own_quote_and_own_deviation() -> None:
    """close-position: ``price`` (instant execution) and ``deviation`` come from the
    POSITION's symbol, also on a requote retry (the active XAU quote is never used)."""
    broker = FakeBroker()
    broker.positions = [
        {
            "position_id": "9001",
            "instrument": "EURUSDm",
            "direction": "buy",
            "volume": "0.02",
            "open_price": "1.08000",
        },
    ]
    broker.close_responses = [
        httpx.Response(409, json={"code": 6000, "error_message": "EXECUTION_REQUOTE"}),
        httpx.Response(202, json={"operation_id": "op-c2", "status": "accepted"}),
    ]
    eur = InstrumentSpec(
        instrument="EURUSDm",
        point_digits=5,
        contract_size=Decimal("100000"),
        volume_min=Decimal("0.01"),
        volume_max=Decimal("200"),
        volume_step=Decimal("0.01"),
        exec_mode="instant",
    )
    adapter, rest = _adapter(
        broker,
        specs={"EURUSD": eur},
        quotes={"EURUSD": _q("EURUSDm", "1.08110", "1.08120", 5)},
        active_quote=_q("XAUUSDm", "3650.000", "3650.300", 3),
    )
    rest._account_settings = {"currency": "USD", "account_type": "pro"}  # noqa: SLF001
    seen: list[str] = []

    def deviation(sym: str) -> int:
        seen.append(sym)
        return 50

    adapter.deviation_provider = deviation
    try:
        ack = await adapter.close_position(
            "9001", Decimal("0.01"), _q("EURUSDm", "1.08100", "1.08110", 5), "cid-close"
        )
    finally:
        await rest.aclose()
    assert ack.status == "accepted"
    deletes = [c for c in broker.mutations() if c[0] == "DELETE"]
    assert [d[3].get("price") for d in deletes] == ["1.08100", "1.08110"]
    assert all(d[3]["volume"] == "0.01" for d in deletes)
    assert seen == ["EURUSDm"]
    assert deletes[0][4] == "cid-close" and deletes[1][4] == "cid-close-rq1"


@pytest.mark.asyncio
async def test_sltp_and_modify_use_position_symbol_digits() -> None:
    """place-pending-order (type sltp, position_id only) and modify-order: price fields use the
    order's own symbol point_digits."""
    broker = FakeBroker()
    broker.positions = [
        {
            "position_id": "9001",
            "instrument": "BTCUSDm",
            "direction": "buy",
            "volume": "0.02",
            "open_price": "90000.00",
        },
    ]
    broker.orders = [
        {
            "order_id": "77",
            "position_id": "9001",
            "order_type": "sltp",
            "instrument": "BTCUSDm",
            "direction": "buy",
            "stop_loss_price": "89900.00",
        },
    ]
    adapter, rest = _adapter(broker)
    try:
        from app.schemas.trading import TradingPlaceOrderRequest

        await adapter.place_order(
            TradingPlaceOrderRequest(orderType="sltp", positionId="9001", stopLoss="89950.555"),
            _q("BTCUSDm", "90000.00", "90010.00"),
            "cid-sltp",
        )
        await adapter.modify_order("77", TradingModifyOrderRequest(stopLoss="89960.444"), "cid-mod")
    finally:
        await rest.aclose()
    muts = broker.mutations()
    assert muts[0][2] == {"type": "sltp", "position_id": "9001", "stop_loss_price": "89950.56"}
    assert muts[1][0] == "PATCH" and muts[1][2]["stop_loss_price"] == "89960.44"


@pytest.mark.asyncio
async def test_positions_valued_at_own_symbol_and_history_account_wide() -> None:
    broker = FakeBroker()
    broker.positions = [
        {
            "position_id": "1",
            "instrument": "XAUUSDm",
            "direction": "buy",
            "volume": "0.01",
            "open_price": "3640.000",
        },
        {
            "position_id": "2",
            "instrument": "BTCUSDm",
            "direction": "sell",
            "volume": "0.02",
            "open_price": "90200.00",
        },
    ]
    adapter, rest = _adapter(broker, quotes={"BTCUSD": _q("BTCUSD", "90090.00", "90100.00")})
    try:
        pos = {
            p.id: p for p in await adapter.list_positions(_q("XAUUSDm", "3650.000", "3650.300", 3))
        }
        await adapter.list_history(limit=20)
    finally:
        await rest.aclose()
    assert pos["1"].instrument == "XAUUSDm" and pos["1"].floating_pnl == "10.00"
    # BTC: sell closes at ask 90100.00, 0.02 lot x contract 1 => +2.00 at ITS quote
    assert pos["2"].instrument == "BTCUSDm"
    assert pos["2"].current_price == "90100.00" and pos["2"].floating_pnl == "2.00"
    deals = [c for c in broker.calls if c[1].endswith("/deals")]
    assert deals and "instrument" not in deals[0][3]


# ---------------------------------------------------------------------------------------------
# docs: instrument conditions, request price precision
# ---------------------------------------------------------------------------------------------


def test_commission_settings_follow_official_schema() -> None:
    """InstrumentConditionResponse.commission_settings = CommissionSettings
    {commission_type, commission_value: Money}. per_million_usd has no per-lot rule: None."""
    side = {
        "commission_type": "per_lot_per_side",
        "commission_value": {"amount": "3.50", "currency": "USD"},
    }
    trade = {
        "commission_type": "per_lot_per_trade",
        "commission_value": {"amount": "7.00", "currency": "USD"},
    }
    million = {
        "commission_type": "per_million_usd",
        "commission_value": {"amount": "25", "currency": "USD"},
    }
    assert commission_roundtrip_from_settings(side) == Decimal("7.00")
    assert commission_roundtrip_from_settings(trade) == Decimal("7.00")
    assert commission_roundtrip_from_settings(million) is None
    assert commission_roundtrip_from_settings(None) is None


def test_request_price_never_exceeds_point_digits() -> None:
    """InstrumentPriceString: at most point_digits fractional digits (same rounding the demo
    simulator stores with)."""
    assert quantize_request_price("1.085004", 5) == "1.08500"
    assert quantize_request_price("89900.125", 2) == "89900.13"
    assert quantize_request_price(None, 2) is None
    with pytest.raises(ValueError, match="REQUEST_INVALID_PRICE"):
        quantize_request_price("0", 2)


# ---------------------------------------------------------------------------------------------
# WebSocket ticks: one connection, many symbols (get-ws-ticks)
# ---------------------------------------------------------------------------------------------


class _FakeWs:
    def __init__(self, client: ExnessWsClient, frames: list[dict[str, Any]]) -> None:
        self.client = client
        self.frames = list(frames)
        self.sent: list[dict[str, Any]] = []

    async def __aenter__(self) -> _FakeWs:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    def __aiter__(self) -> _FakeWs:
        return self

    async def __anext__(self) -> str:
        if not self.frames:
            self.client._stop.set()  # noqa: SLF001
            raise StopAsyncIteration
        return json.dumps(self.frames.pop(0))


@pytest.mark.asyncio
async def test_ws_ticks_routes_each_symbol_and_drops_unknown() -> None:
    """get-ws-ticks: ``instruments`` is a list on one connection; each tick names its
    instrument. Extra symbols are requested with send-last-ticks-on-subscribe; a fallback tick
    keeps its own (old) timestamp as freshness; unknown or unnamed ticks are dropped."""
    broker = FakeBroker()
    _, rest = _adapter(broker)
    active: list[TickSnapshot] = []
    extra: list[TickSnapshot] = []

    async def on_tick(t: TickSnapshot) -> None:
        active.append(t)

    async def on_extra(t: TickSnapshot) -> None:
        extra.append(t)

    old = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
    frames = [
        {"instrument": "BTCUSDm", "bid": 90000.0, "ask": 90010.0, "timestamp": old},
        {"instrument": "XAUUSDm", "bid": 3650.0, "ask": 3650.3},
        {"instrument": "USDJPYm", "bid": 150.1, "ask": 150.2},
        {"bid": 1.0, "ask": 1.1},
        {"instrument": "BTCUSDm", "bid": 90020.0, "ask": 90030.0},
    ]
    holder: dict[str, _FakeWs] = {}
    client = ExnessWsClient(rest_client=rest, on_tick=on_tick)

    def connect(_url: str, **_kw: Any) -> _FakeWs:
        holder["ws"] = _FakeWs(client, frames)
        return holder["ws"]

    client._ws_connect = connect  # noqa: SLF001
    client.on_extra_tick = on_extra
    client.digits_provider = lambda sym: 2 if sym == "BTCUSDm" else None
    await client.set_extra_symbols(["BTCUSDm"])
    try:
        await client._run_ticks_loop("XAUUSDm")  # noqa: SLF001
    finally:
        await rest.aclose()
    sent = holder["ws"].sent
    assert sent[0]["subscribe"] == {
        "event": "ticks",
        "instruments": ["XAUUSDm", "BTCUSDm"],
        "send-last-ticks-on-subscribe": True,
    }
    assert [t.instrument for t in active] == ["XAUUSDm"]
    assert [t.instrument for t in extra] == ["BTCUSDm", "BTCUSDm"]
    assert extra[0].age_ms() >= 29_000  # fallback tick reads as 30 s old, not fresh
    assert extra[1].age_ms() < 5_000 and extra[1].point_digits == 2


# ---------------------------------------------------------------------------------------------
# runtime: guard, switch, spec verification, kill switch
# ---------------------------------------------------------------------------------------------


async def _live_rt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broker: FakeBroker
) -> TradingRuntime:
    rt = _rt(tmp_path)
    await rt.market_data.publish_tick(_tick("3650.000"))
    adapter, _rest = _adapter(broker, specs={})
    adapter.spec_provider = rt.broker_spec
    adapter.instrument_quote_provider = rt.quote_for_instrument
    adapter.quote_provider = lambda: rt.market_data.latest_tick
    rt.real = adapter
    rt._symbol_map = {"XAUUSD": "XAUUSDm", "BTCUSD": "BTCUSDm"}  # noqa: SLF001
    rt._symbol_specs = {"XAUUSD": XAU_SPEC, "BTCUSD": BTC_SPEC}  # noqa: SLF001
    rt.ws_client = SimpleNamespace(  # type: ignore[assignment]
        extra_streamed=lambda sym: sym == "BTCUSDm",
        stop=_noop,
    )
    rt._instrument_quotes["BTCUSD"] = _q("BTCUSD", "90000.00", "90010.00")  # noqa: SLF001
    monkeypatch.setattr(TradingRuntime, "active_mode", property(lambda self: "real"))
    rt.set_live_multi_instrument(True, by="uji", reason="uji")
    return rt


async def _noop() -> None:
    return None


def _btc_req(volume: str = "0.01") -> TradingOpenPositionRequest:
    return TradingOpenPositionRequest(
        instrument="BTCUSD", side="buy", volume=volume, stopLoss="89500.00"
    )


@pytest.mark.asyncio
async def test_runtime_live_btc_order_sent_without_conditions_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = FakeBroker()
    rt = await _live_rt(tmp_path, monkeypatch, broker)
    try:
        decision, ack = await rt.open_position_guarded(_btc_req(), source="python_bot")
        assert decision.allowed and ack is not None, decision.reasons
        decision2, ack2 = await rt.open_position_guarded(_btc_req(), source="python_bot")
        assert decision2.allowed and ack2 is not None
    finally:
        await rt.real.rest.aclose()
    posts = [c for c in broker.mutations() if c[0] == "POST"]
    assert [p[2]["instrument"] for p in posts] == ["BTCUSDm", "BTCUSDm"]
    assert len({p[4] for p in posts}) == 2  # distinct idempotency keys per order
    assert [c for c in broker.calls if c[1].endswith("/conditions")] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda c: c.update(contract_size="100"), "SYMBOL_SPEC_MISMATCH:BTCUSD:contract_size"),
        (lambda c: c.update(volume_step="0.10"), "SYMBOL_SPEC_MISMATCH:BTCUSD:volume_step"),
        (lambda c: c.update(trade_mode="trading_disabled"), "SYMBOL_TRADE_DISABLED"),
        (lambda c: c.pop("trade_mode"), "SYMBOL_TRADE_DISABLED:BTCUSD:trade_mode=missing"),
        (lambda c: c.pop("contract_size"), "SYMBOL_SPEC_INCOMPLETE:BTCUSD:contract_size"),
        (lambda c: c.update(instrument="XAUUSDm"), "SYMBOL_SPEC_MISMATCH:BTCUSD:instrument"),
    ],
)
async def test_runtime_live_spec_mismatch_detected_but_does_not_block_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutate: Any, reason: str
) -> None:
    """verify_live_symbol still reports mismatches, while lastVerification no longer blocks
    live orders on non-active symbols."""
    broker = FakeBroker()
    mutate(broker.conditions["BTCUSDm"])
    rt = await _live_rt(tmp_path, monkeypatch, broker)
    try:
        why = await rt.verify_live_symbol("BTCUSD", force=True)
        assert why is not None and why.startswith(reason)
        decision, ack = await rt.open_position_guarded(_btc_req(), source="python_bot")
    finally:
        await rt.real.rest.aclose()
    assert decision.allowed and ack is not None


@pytest.mark.asyncio
async def test_runtime_live_refusals_switch_stream_stale_and_unmapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = FakeBroker()
    rt = await _live_rt(tmp_path, monkeypatch, broker)
    try:
        # simulated fallback quote is refused
        rt._instrument_quotes["BTCUSD"] = dataclasses.replace(  # noqa: SLF001
            _q("BTCUSD", "90000.00", "90010.00"), source="simulated_fallback"
        )
        d, a = await rt.open_position_guarded(_btc_req(), source="python_bot")
        assert a is None and d.reasons[0].startswith("QUOTE_NOT_STREAMED:BTCUSD")
        # stale streamed quote: the Hard Risk Guard refuses it
        rt._instrument_quotes["BTCUSD"] = _q("BTCUSD", "90000.00", "90010.00", age_s=60)  # noqa: SLF001
        d, a = await rt.open_position_guarded(_btc_req(), source="python_bot")
        assert a is None and any("STALE" in r for r in d.reasons)
        # stale quote + not on WS ticks stream: within the grace window the order is still
        # refused (stale quote), but the stream is not declared gone yet (no flapping)
        rt.ws_client = SimpleNamespace(extra_streamed=lambda _s: False, stop=_noop)  # type: ignore[assignment]
        d, a = await rt.open_position_guarded(_btc_req(), source="python_bot")
        assert a is None and any("STALE" in r for r in d.reasons), d.reasons
        # ... once the gap outlasts the grace window -> NO_LIVE_STREAM
        rt._no_stream_since["BTCUSD"] -= 60  # noqa: SLF001
        d, a = await rt.open_position_guarded(_btc_req(), source="python_bot")
        assert a is None and d.reasons[0] == "NO_LIVE_STREAM:BTCUSD"
        # fresh exness_rest quote is allowed even when WS extra_streamed is False
        rt._instrument_quotes["BTCUSD"] = dataclasses.replace(  # noqa: SLF001
            _q("BTCUSD", "90000.00", "90010.00"), source="exness_rest"
        )
        d, a = await rt.open_position_guarded(_btc_req(), source="python_bot")
        assert d.allowed and a is not None, d.reasons
        # account close_only (AccountTradingStatus): no new positions
        rt.ws_client = SimpleNamespace(extra_streamed=lambda _s: True, stop=_noop)  # type: ignore[assignment]
        rt.real.rest._account_settings["account_status"] = "close_only"  # noqa: SLF001
        d, a = await rt.open_position_guarded(_btc_req(), source="python_bot")
        assert a is None and d.reasons == ["ACCOUNT_CLOSE_ONLY"]
        rt.real.rest._account_settings.pop("account_status")  # noqa: SLF001
        # SL is mandatory (Hard Risk Guard), also off the active instrument
        d, a = await rt.open_position_guarded(
            _req_without_sl(dict(instrument="BTCUSD", volume="0.01")), source="python_bot"
        )
        assert a is None and any("STOP_LOSS_REQUIRED" in r for r in d.reasons)
    finally:
        await rt.real.rest.aclose()
    assert len([c for c in broker.mutations() if c[0] == "POST"]) == 1


@pytest.mark.asyncio
async def test_runtime_kill_switch_closes_every_instrument_at_own_quote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = FakeBroker()
    broker.positions = [
        {
            "position_id": "1",
            "instrument": "XAUUSDm",
            "direction": "buy",
            "volume": "0.01",
            "open_price": "3640.000",
        },
        {
            "position_id": "2",
            "instrument": "BTCUSDm",
            "direction": "sell",
            "volume": "0.02",
            "open_price": "90200.00",
        },
    ]
    rt = await _live_rt(tmp_path, monkeypatch, broker)
    rt.pybots.start_bot("mm_hunter", "live", confirm_live=True, by="t")
    try:
        res = await rt.trigger_kill_switch(by="t", reason="uji")
    finally:
        await rt.real.rest.aclose()
    deletes = sorted(c[1].rsplit("/", 1)[-1] for c in broker.mutations() if c[0] == "DELETE")
    assert deletes == ["1", "2"] and res.closed_positions == 2
    assert rt.pybots._state("mm_hunter")["enabled"] in (False, 0)  # noqa: SLF001


@pytest.mark.asyncio
async def test_sl_management_survives_switch_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch blocks NEW entries only: an open BTC position keeps its SL updates and can be
    closed while live multi-instrument is off."""
    broker = FakeBroker()
    broker.positions = [
        {
            "position_id": "2",
            "instrument": "BTCUSDm",
            "direction": "buy",
            "volume": "0.02",
            "open_price": "90000.00",
        },
    ]
    rt = await _live_rt(tmp_path, monkeypatch, broker)
    rt._register_origin("python_bot", "mm_hunter:BTCUSD:1:buy:1", None, position_id="2")  # noqa: SLF001
    rt.set_live_multi_instrument(False, by="t", reason="uji")
    from app.schemas.trading import TradingPlaceOrderRequest

    try:
        decision, ack = await rt.place_order_guarded(
            TradingPlaceOrderRequest(
                orderType="sltp", positionId="2", instrument="BTCUSD", stopLoss="89800.004"
            ),
            source="python_bot",
        )
        assert ack is not None, decision.reasons
        close = await rt.close_position_guarded(
            "2", quote=rt.quote_for_instrument("BTCUSD"), source="python_bot"
        )
        assert close.status == "accepted"
    finally:
        await rt.real.rest.aclose()
    muts = broker.mutations()
    assert muts[0][2] == {"type": "sltp", "position_id": "2", "stop_loss_price": "89800.00"}
    assert muts[1][0] == "DELETE" and muts[1][1].endswith("/positions/2")


def _btc_position() -> dict[str, Any]:
    return {
        "position_id": "2",
        "instrument": "BTCUSDm",
        "direction": "buy",
        "volume": "0.02",
        "open_price": "89900.00",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["manual", "ai_agent"])
async def test_position_off_the_active_instrument_uses_its_own_quote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """The active instrument is XAUUSD (3650). SL checks and the reported exit price of a BTC
    position follow the BTC quote, whichever quote the caller passes."""
    from app.schemas.trading import TradingPlaceOrderRequest

    broker = FakeBroker()
    broker.positions = [_btc_position()]
    rt = await _live_rt(tmp_path, monkeypatch, broker)
    rt._register_origin(source, "cid-open", None, position_id="2")  # noqa: SLF001
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(rt.notifier, "emit", lambda ev, **_kw: events.append(ev))
    active = rt.market_data.latest_tick
    assert active is not None and active.instrument.startswith("XAUUSD")

    def sltp(stop: str) -> TradingPlaceOrderRequest:
        return TradingPlaceOrderRequest(
            orderType="sltp", positionId="2", instrument="BTCUSD", stopLoss=stop
        )

    try:
        decision, ack = await rt.place_order_guarded(sltp("89800.00"), source=source)
        assert ack is not None, decision.reasons
        # Above the BTC bid: a wrong side for a buy.
        decision, ack = await rt.place_order_guarded(sltp("90500.00"), source=source)
        assert ack is None and decision.reasons
        close = await rt.close_position_guarded("2", quote=active, source=source)
        assert close.status == "accepted"
    finally:
        await rt.real.rest.aclose()
    closed = [e for e in events if e["event"] == "position_closed"]
    assert [e["exitPrice"] for e in closed] == ["90000.00"]


@pytest.mark.asyncio
async def test_close_without_any_quote_is_sent_and_reported_from_the_deal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No price here must not keep a position open. The result is not guessed either: the
    position poll reports it from the broker's deal."""
    broker = FakeBroker()
    broker.positions = [_btc_position()]
    rt = await _live_rt(tmp_path, monkeypatch, broker)
    rt._instrument_quotes.clear()  # noqa: SLF001
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(rt.notifier, "emit", lambda ev, **_kw: events.append(ev))
    try:
        close = await rt.close_position_guarded("2", quote=None)
        assert close.status == "accepted"
        assert rt._close_intents["2"].trigger == "manual_close"  # noqa: SLF001
    finally:
        await rt.real.rest.aclose()
    assert [c[0] for c in broker.mutations()] == ["DELETE"]
    assert [e for e in events if e["event"] == "position_closed"] == []


def test_lot_rules_follow_broker_spec_else_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _rt(tmp_path)
    rt._symbol_specs = {  # noqa: SLF001
        "ETHUSD": dataclasses.replace(ETH_SPEC, volume_step=Decimal("0.05"))
    }
    live = rt.lot_rules("ETHUSD")
    assert rt.lot_rules("BTCUSD")["volume_step"] == Decimal("0.01")  # no spec: the profile
    assert live["volume_step"] == Decimal("0.05") and live["volume_min"] == Decimal("0.10")


def test_live_multi_instrument_endpoint_rules(tmp_path: Path) -> None:
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as c:
        url = f"{BASE}/live-multi-instrument"
        g = c.get(url).json()
        # always enabled for active bot instruments (no separate runtime/env switch)
        assert g["enabled"] is True and g["envEnabled"] is True and g["runtimeEnabled"] is True
        assert g["env"] == "PYBOTS_LIVE_MULTI_INSTRUMENT"
        caps = c.get(f"{BASE}/capabilities").json()["features"]
        assert caps["multiInstrumentExecution"] == {"live": True}
        # backwards-compatible PUT stays enabled without 403/428 blocks
        off = c.put(url, json={"enabled": False, "viaAgent": True, "reason": "darurat"})
        assert off.status_code == 200 and off.json()["enabled"] is True
        on = c.put(url, json={"enabled": True, "reason": "uji"})
        assert on.status_code == 200 and on.json()["enabled"] is True
        feeds = c.get(f"{BASE}/health").json()["instrumentFeeds"]
        assert all("liveExecutable" in f and "maxQuoteAgeMs" in f for f in feeds)


def test_legacy_env_switch_no_longer_blocks_multi_instrument(tmp_path: Path) -> None:
    settings = dataclasses.replace(_settings(tmp_path), pybots_live_multi_instrument=False)
    rt = SimRuntime(settings)
    st = rt.live_multi_instrument_state()
    assert st["runtimeEnabled"] is True and st["enabled"] is True and st["envEnabled"] is True
    assert rt.live_cross_problem("BTCUSD") != "LIVE_MULTI_INSTRUMENT_OFF"


def test_all_four_instruments_live_executable_in_health_overview_and_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eur_spec = InstrumentSpec(
        instrument="EURUSDm",
        point_digits=5,
        contract_size=Decimal("100000"),
        volume_min=Decimal("0.01"),
        volume_max=Decimal("200"),
        volume_step=Decimal("0.01"),
        exec_mode="market",
    )
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as c:
        rt = app.state.runtime
        rt._symbol_map = {  # noqa: SLF001
            "XAUUSD": "XAUUSDm",
            "BTCUSD": "BTCUSDm",
            "ETHUSD": "ETHUSDm",
            "EURUSD": "EURUSDm",
        }
        rt._symbol_specs = {  # noqa: SLF001
            "XAUUSD": XAU_SPEC,
            "BTCUSD": BTC_SPEC,
            "ETHUSD": ETH_SPEC,
            "EURUSD": eur_spec,
        }
        monkeypatch.setattr(
            rt,
            "ws_client",
            SimpleNamespace(
                ticks_connected=True,
                events_connected=True,
                extra_streamed=lambda sym: sym in {"XAUUSDm", "BTCUSDm", "ETHUSDm"},
                stop=_noop,
            ),
        )
        # EURUSD uses fresh exness_rest fallback while WS isn't streamed yet
        rt._instrument_quotes["EURUSD"] = dataclasses.replace(  # noqa: SLF001
            _q("EURUSD", "1.08500", "1.08510", 5), source="exness_rest"
        )
        rt.pybots.start_bot("mm_hunter", "live", confirm_live=True, by="test")

        lm = c.get(f"{BASE}/live-multi-instrument").json()
        assert lm["enabled"] is True
        for sym in ("XAUUSD", "BTCUSD", "ETHUSD", "EURUSD"):
            assert lm["instruments"][sym]["liveExecutable"] is True

        h = c.get(f"{BASE}/health").json()
        feeds = {f["instrument"]: f for f in h["instrumentFeeds"]}
        for sym in ("XAUUSD", "BTCUSD", "ETHUSD", "EURUSD"):
            assert feeds[sym]["liveExecutable"] is True
            assert feeds[sym]["liveBlockReason"] is None

        ov = c.get(BASE).json()
        mm = next(i for i in ov["items"] if i["botId"] == "mm_hunter")
        assert mm["executableInstruments"] == ["XAUUSD", "BTCUSD", "ETHUSD", "EURUSD"]
        assert mm["nonExecutableReasons"] == {}
