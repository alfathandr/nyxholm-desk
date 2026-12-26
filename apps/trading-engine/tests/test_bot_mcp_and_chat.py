"""Comprehensive Milestone 4 tests: Layer 1 Quant, Hermes SSE Chat & Auto-Stop."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.bot.quant import (
    QuantPreFilter,
    analyze_timeframe,
    compute_atr,
    compute_ema,
    compute_rsi,
    detect_candle_structure,
)
from app.chat.hermes import HermesTradingChat, TradingChatRequest
from app.config import Settings
from app.domain import TickSnapshot
from app.exness.client import ExnessRestClient
from app.schemas.trading import (
    TradingAutopilotConfig,
    TradingAutopilotState,
    TradingCandle,
    TradingOpenPositionRequest,
)
from tests.pg import db_url
from tests.sim_broker import sim_app


def _make_settings(tmp_path: Path, *, hermes_base_url: str = "") -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=tmp_path,
        database_url=db_url(tmp_path),
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url=hermes_base_url,
        hermes_api_key="hermes-test-secret" if hermes_base_url else "",
        hermes_model="hermes-agent",
        bot_eval_cooldown_seconds=120,
        bot_loop_interval_seconds=60,
    )


def _bullish_candles(
    *,
    count: int = 60,
    start_price: Decimal = Decimal("2600.00"),
    step_sec: int = 900,
    base_ts: int = 1764000000,
) -> list[TradingCandle]:
    """Build a realistic uptrend with mild pullback so EMA20 > EMA50 and RSI sits in 50-65."""
    candles: list[TradingCandle] = []
    price = start_price
    for i in range(count):
        # Gentle uptrend with periodic 1-bar pullbacks so RSI doesn't saturate at 100
        if i % 4 == 3 and i < count - 2:
            o = price
            c = price - Decimal("1.35")
            h = o + Decimal("0.50")
            low = c - Decimal("0.60")
        elif i == count - 2:
            # Bearish pullback bar before bullish engulfing
            o = price
            c = price - Decimal("1.50")
            h = o + Decimal("0.30")
            low = c - Decimal("0.30")
        elif i == count - 1:
            # Strong bullish engulfing bar
            o = price - Decimal("0.10")
            c = price + Decimal("2.40")
            h = c + Decimal("0.40")
            low = o - Decimal("0.30")
        else:
            o = price
            c = price + Decimal("0.90")
            h = c + Decimal("0.50")
            low = o - Decimal("0.40")
        candles.append(
            TradingCandle(
                time=base_ts + i * step_sec,
                open=f"{o:.2f}",
                high=f"{h:.2f}",
                low=f"{low:.2f}",
                close=f"{c:.2f}",
                volume="10",
            )
        )
        price = c
    return candles


async def _seed_market_bars(
    rt, m15_bars: list[TradingCandle], h1_bars: list[TradingCandle]
) -> None:
    """Seed live MarketDataGateway bars + latest tick cleanly."""
    from app.market_data.gateway import _Bar

    rt.market_data._bars["M15"].clear()
    rt.market_data._bars["H1"].clear()
    for b in m15_bars:
        rt.market_data._bars["M15"].append(
            _Bar(
                bucket=b.time,
                open=Decimal(b.open),
                high=Decimal(b.high),
                low=Decimal(b.low),
                close=Decimal(b.close),
                ticks=10,
            )
        )
    for b in h1_bars:
        rt.market_data._bars["H1"].append(
            _Bar(
                bucket=b.time,
                open=Decimal(b.open),
                high=Decimal(b.high),
                low=Decimal(b.low),
                close=Decimal(b.close),
                ticks=10,
            )
        )
    last_close = Decimal(m15_bars[-1].close)
    now = datetime.now(UTC)
    tick = TickSnapshot(
        instrument="XAUUSD",
        bid=last_close,
        ask=last_close + Decimal("0.20"),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )
    rt.market_data._latest = tick


def test_layer1_quant_indicators_and_prefilter_gates():
    bars = _bullish_candles(count=210)
    closes = [Decimal(c.close) for c in bars]
    ema20 = compute_ema(closes, 20)
    ema50 = compute_ema(closes, 50)
    ema200 = compute_ema(closes, 200)
    rsi14 = compute_rsi(closes, 14)
    atr14 = compute_atr(bars, 14)

    assert ema20 is not None and ema50 is not None and ema200 is not None
    assert ema20 > ema50 > ema200
    assert rsi14 is not None and Decimal("40") <= rsi14 <= Decimal("68")
    assert atr14 is not None and atr14 > Decimal("0")
    assert detect_candle_structure(bars) == "bullish_engulfing"

    tf_info = analyze_timeframe("M15", bars)
    assert tf_info.trend_bias == "bullish"

    now = datetime.now(UTC)
    last_close = Decimal(bars[-1].close)
    fresh_quote = TickSnapshot(
        instrument="XAUUSD",
        bid=last_close,
        ask=last_close + Decimal("0.20"),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )

    pf = QuantPreFilter()
    sig = pf.evaluate(
        m15_candles=bars,
        h1_candles=bars,
        quote=fresh_quote,
        max_spread_points=Decimal("35"),
        max_quote_age_ms=5000,
    )
    assert sig.triggered is True
    assert sig.direction == "buy"
    assert sig.suggested_sl is not None and sig.suggested_entry is not None
    assert sig.suggested_sl < sig.suggested_entry
    assert sig.suggested_tp is not None and sig.suggested_tp > sig.suggested_entry

    # Wide spread blocks Layer 1 trigger
    wide_quote = TickSnapshot(
        instrument="XAUUSD",
        bid=last_close,
        ask=last_close + Decimal("0.80"),  # 80 points > 35
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )
    blocked = pf.evaluate(
        m15_candles=bars,
        h1_candles=bars,
        quote=wide_quote,
        max_spread_points=Decimal("35"),
        max_quote_age_ms=5000,
    )
    assert blocked.triggered is False
    assert any("spread_too_wide" in r for r in blocked.reasons)


@pytest.mark.asyncio
async def test_hermes_sse_live_chat_streams_with_live_xauusd_context(tmp_path: Path):
    captured_payload: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer hermes-test-secret"
        captured_payload.update(json.loads(request.content.decode("utf-8")))
        sse = (
            'data: {"choices":[{"delta":{"content":"XAU/USD bullish "}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"above EMA20."}}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    app = sim_app(
        _make_settings(tmp_path, hermes_base_url="https://hermes.example.com/v1"),
        auto_connect_exness=False,
    )
    rt = app.state.runtime
    bars = _bullish_candles(count=60)
    await _seed_market_bars(rt, bars, bars)
    rt.chat = HermesTradingChat(rt, transport=httpx.MockTransport(handler))

    chunks: list[str] = []
    async for line in rt.chat.stream_reply(TradingChatRequest(message="Analisa XAUUSD sekarang")):
        chunks.append(line)

    joined = "".join(chunks)
    assert "XAU/USD bullish " in joined
    assert "above EMA20." in joined
    assert "data: [DONE]" in joined
    # Ensure live XAU/USD context was injected into Hermes system prompt
    sys_msg = captured_payload["messages"][0]["content"]
    assert "LIVE_XAUUSD_CONTEXT" in sys_msg
    assert "XAUUSD" in sys_msg
    assert '"ema20"' in sys_msg


@pytest.mark.asyncio
async def test_ai_chat_direct_execution_open_modify_sltp_close_and_guard(tmp_path: Path):
    bars = _bullish_candles(count=60)
    last_close = Decimal(bars[-1].close)
    sl1 = f"{last_close - Decimal('4.00'):.2f}"
    tp1 = f"{last_close + Decimal('8.00'):.2f}"
    sl2 = f"{last_close - Decimal('3.00'):.2f}"
    tp2 = f"{last_close + Decimal('10.00'):.2f}"

    replies: list[str] = [
        # Turn 1: AI CLI / Hermes emits fenced nyxholm-trade-action to open Buy 0.01 with SL/TP
        "Siap, saya buka posisi BUY 0.01 lot.\n```nyxholm-trade-action\n"
        + json.dumps(
            {
                "action": "open_position",
                "side": "buy",
                "volume": "0.01",
                "stopLoss": sl1,
                "takeProfit": tp1,
                "comment": "CLI Buy",
            }
        )
        + "\n```",
        # Turn 2: Missing SL must still be blocked by HardRiskGuard
        "Mencoba buka tanpa SL.\n```nyxholm-trade-action\n"
        + json.dumps({"action": "open_position", "side": "sell", "volume": "0.01"})
        + "\n```",
    ]
    call_idx = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        text = replies[call_idx["n"]]
        call_idx["n"] += 1
        sse = f"data: {json.dumps({'delta': text})}\n\ndata: [DONE]\n\n"
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    settings = Settings.from_env(
        {
            "TRADING_DATA_DIR": str(tmp_path),
            "TRADING_DATABASE_URL": db_url(tmp_path),
            "NYX_TRADING_AI_BRIDGE_URL": "http://gateway:8091",
        }
    )
    app = sim_app(settings, auto_connect_exness=False)
    rt = app.state.runtime
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_daily_loss_usd": "10"})
    )
    await _seed_market_bars(rt, bars, bars)
    rt.chat = HermesTradingChat(rt, transport=httpx.MockTransport(handler))

    # 1. Execute direct BUY via AI chat
    out1 = "".join(
        [c async for c in rt.chat.stream_reply(TradingChatRequest(message="Buy 0.01 lot sekarang"))]
    )
    assert "Eksekusi Berhasil" in out1
    positions = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
    assert len(positions) == 1
    pos = positions[0]
    assert pos.side == "buy"
    assert pos.stop_loss == sl1
    assert pos.take_profit == tp1

    # 2. Missing SL is strictly blocked by HardRiskGuard
    out2 = "".join(
        [c async for c in rt.chat.stream_reply(TradingChatRequest(message="Sell tanpa SL"))]
    )
    assert "Safety Belt" in out2
    assert len(await rt.active_adapter().list_positions(rt.market_data.latest_tick)) == 1

    # 3. Modify SL/TP and close via native <nyxholm-action> tag too
    replies.append(
        "Update SL/TP sekarang.\n<nyxholm-action>"
        + json.dumps(
            {
                "module": "trading",
                "action": "trading_modify_sltp",
                "params": {"positionId": pos.id, "stopLoss": sl2, "takeProfit": tp2},
            }
        )
        + "</nyxholm-action>"
    )
    out3 = "".join(
        [c async for c in rt.chat.stream_reply(TradingChatRequest(message="Geser SL/TP"))]
    )
    assert "SL/TP Diperbarui" in out3
    updated = (await rt.active_adapter().list_positions(rt.market_data.latest_tick))[0]
    assert updated.stop_loss == sl2
    assert updated.take_profit == tp2

    replies.append(
        "Cabut TP.\n```nyxholm-trade-action\n"
        + json.dumps({"action": "remove_tp", "positionId": pos.id, "reason": "let profit run"})
        + "\n```"
    )
    out_rm = "".join(
        [c async for c in rt.chat.stream_reply(TradingChatRequest(message="Cabut TP"))]
    )
    assert "TP Dicabut" in out_rm
    assert (await rt.active_adapter().list_positions(rt.market_data.latest_tick))[
        0
    ].take_profit is None

    replies.append(
        "Menutup semua posisi.\n```nyxholm-trade-action\n"
        '{"action":"close_position","positionId":"all"}\n```'
    )
    out4 = "".join(
        [c async for c in rt.chat.stream_reply(TradingChatRequest(message="Tutup semua posisi"))]
    )
    assert "Semua Posisi Ditutup" in out4
    assert len(await rt.active_adapter().list_positions(rt.market_data.latest_tick)) == 0


@pytest.mark.asyncio
async def test_chat_null_tp_preservation_be_clearance_drift_guard_no_stepup_and_interval_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        NoEncryption,
        PrivateFormat,
    )
    from pydantic import ValidationError

    # 1. TradingAutopilotState.effective_interval_seconds allows up to 3600 (matches Config)
    st_ok = TradingAutopilotState(
        config=TradingAutopilotConfig(intervalSeconds=3600),
        effectiveIntervalSeconds=3600,
    )
    assert st_ok.effective_interval_seconds == 3600
    with pytest.raises(ValidationError):
        TradingAutopilotState(
            config=TradingAutopilotConfig(),
            effectiveIntervalSeconds=3601,
        )

    bars = _bullish_candles(count=60)
    last_close = Decimal(bars[-1].close)
    sl1 = f"{last_close - Decimal('4.00'):.2f}"
    tp1 = f"{last_close + Decimal('8.00'):.2f}"

    settings = Settings.from_env(
        {
            "TRADING_DATA_DIR": str(tmp_path / "demo"),
            "TRADING_DATABASE_URL": db_url(tmp_path / "demo"),
            "NYX_TRADING_AI_BRIDGE_URL": "http://gateway:8091",
        }
    )
    app = sim_app(settings, auto_connect_exness=False)
    rt = app.state.runtime
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"max_daily_loss_usd": "10.00", "max_entry_drift_usd": "0.60"}
        )
    )
    await _seed_market_bars(rt, bars, bars)

    # Open a BUY @ last_close + 0.20 with TP=tp1
    _, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss=sl1, takeProfit=tp1),
        source="ai_agent",
    )
    assert ack is not None and ack.position_id is not None
    pos_id = ack.position_id

    # 2. A Bid only $0.10 above the BE+ level requires deferring the edit.
    entry_px = last_close + Decimal("0.20")
    tight_bid = entry_px + Decimal("0.25")
    rt.market_data._latest = TickSnapshot(
        instrument="XAUUSD",
        bid=tight_bid,
        ask=tight_bid + Decimal("0.20"),
        point_digits=2,
        source_timestamp=datetime.now(UTC),
        observed_at=datetime.now(UTC),
        source="exness_ws",
    )
    receipt_deferred = await rt.chat._run_single_trade_action(
        {
            "action": "modify_sltp",
            "positionId": pos_id,
            "stopLoss": f"{entry_px - Decimal('0.10'):.2f}",
            "takeProfit": None,
            "reason": "Move to BE",
        }
    )
    assert "ditunda" in receipt_deferred
    pos_after_defer = (await rt.active_adapter().list_positions(rt.market_data.latest_tick))[0]
    assert pos_after_defer.take_profit == tp1
    assert pos_after_defer.stop_loss == sl1

    # 3. A successful stop-only change preserves the existing TP when takeProfit is null.
    tightened_sl = f"{entry_px - Decimal('1.00'):.2f}"
    receipt_tightened = await rt.chat._run_single_trade_action(
        {
            "action": "modify_sltp",
            "positionId": pos_id,
            "stopLoss": tightened_sl,
            "takeProfit": None,
            "reason": "Tighten stop loss",
        }
    )
    assert "SL/TP Diperbarui" in receipt_tightened
    pos_tightened = (await rt.active_adapter().list_positions(rt.market_data.latest_tick))[0]
    assert pos_tightened.take_profit == tp1
    assert pos_tightened.stop_loss == tightened_sl

    # When clearance >= max(0.20, spread + 0.08) = 0.28 -> auto BE+ bump engages
    wide_bid = entry_px + Decimal("0.50")
    rt.market_data._latest = TickSnapshot(
        instrument="XAUUSD",
        bid=wide_bid,
        ask=wide_bid + Decimal("0.20"),
        point_digits=2,
        source_timestamp=datetime.now(UTC),
        observed_at=datetime.now(UTC),
        source="exness_ws",
    )
    receipt_bump = await rt.chat._run_single_trade_action(
        {
            "action": "modify_sltp",
            "positionId": pos_id,
            "stopLoss": f"{entry_px:.2f}",
            "takeProfit": None,
            "reason": "Geser ke BE",
        }
    )
    assert "auto BE+ fee buffer" in receipt_bump
    pos_bumped = (await rt.active_adapter().list_positions(rt.market_data.latest_tick))[0]
    assert pos_bumped.stop_loss == f"{entry_px + Decimal('0.15'):.2f}"
    assert pos_bumped.take_profit == tp1

    # Close position so slot frees up for drift guard test
    await rt.close_position_guarded(pos_id, quote=rt.market_data.latest_tick)  # type: ignore[arg-type]

    # 4. Live Chat Drift Guard: price jumps +$2.20 while AI is streaming -> blocked by drift guard!
    def drift_handler(_request: httpx.Request) -> httpx.Response:
        jumped_bid = wide_bid + Decimal("2.20")
        rt.market_data._latest = TickSnapshot(
            instrument="XAUUSD",
            bid=jumped_bid,
            ask=jumped_bid + Decimal("0.20"),
            point_digits=2,
            source_timestamp=datetime.now(UTC),
            observed_at=datetime.now(UTC),
            source="exness_ws",
        )
        text = (
            "Opening BUY.\n```nyxholm-trade-action\n"
            + json.dumps(
                {
                    "action": "open_position",
                    "side": "buy",
                    "volume": "0.01",
                    "stopLoss": f"{wide_bid - Decimal('2.00'):.2f}",
                }
            )
            + "\n```"
        )
        sse = f"data: {json.dumps({'delta': text})}\n\ndata: [DONE]\n\n"
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    rt.chat = HermesTradingChat(rt, transport=httpx.MockTransport(drift_handler))
    drift_out = "".join(
        [c async for c in rt.chat.stream_reply(TradingChatRequest(message="Buy sekarang"))]
    )
    assert "ENTRY_PRICE_DRIFT_EXCEEDED" in drift_out
    assert await rt.active_adapter().list_positions(rt.market_data.latest_tick) == []

    # 5. POST /v1/trading/chat/stream executes mutating trade actions in real mode with a plain
    # session (owner decision: no Passkey / step-up for trading), and kill_switch also works.
    sec_dir = tmp_path / "secrets"
    sec_dir.mkdir(parents=True, exist_ok=True)
    key_f = sec_dir / "exness_api_key"
    sec_f = sec_dir / "exness_api_secret"
    acc_f = sec_dir / "exness_account_id"
    key_f.write_text("key-chat-sec", encoding="utf-8")
    pk = Ed25519PrivateKey.generate()
    sec_f.write_text(
        pk.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode("ascii"),
        encoding="utf-8",
    )
    acc_f.write_text("55667788", encoding="utf-8")
    real_cfg = Settings.from_env(
        {
            "TRADING_DATA_DIR": str(tmp_path / "real_data"),
            "TRADING_DATABASE_URL": db_url(tmp_path / "real_data"),
            "EXN_DISCOVERY_BASE_URL": "https://api.exness.com",
            "EXN_API_KEY_FILE": str(key_f),
            "EXN_API_SECRET_FILE": str(sec_f),
            "EXN_ACCOUNT_ID_FILE": str(acc_f),
            "NYX_TRADING_AI_BRIDGE_URL": "http://gateway:8091",
        }
    )
    # Deterministic market hours: this test must not depend on the wall clock (weekends).
    import app.risk.guard as guard_mod
    from app.instruments import evaluate_market_hours as _real_market_hours

    monkeypatch.setattr(
        guard_mod,
        "evaluate_market_hours",
        lambda symbol, now=None: _real_market_hours(
            symbol, datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
        ),
    )
    real_app = sim_app(real_cfg, auto_connect_exness=False)
    real_rt = real_app.state.runtime
    real_rt.store.update_risk_limits(
        real_rt.store.get_risk_limits().model_copy(update={"max_daily_loss_usd": "10.00"})
    )
    await _seed_market_bars(real_rt, bars, bars)

    real_open_calls = {"n": 0}

    def mock_real_broker(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/account"):
            return httpx.Response(200, json={"settings": {"currency": "USD"}})
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "2000.00",
                        "equity": "2000.00",
                        "used_margin": "0",
                    },
                    "positions": [],
                    "orders": [],
                },
            )
        if request.url.path.endswith("/positions") and request.method == "POST":
            real_open_calls["n"] += 1
            return httpx.Response(
                202,
                json={"operation_id": f"op-chat-{real_open_calls['n']}", "status": "accepted"},
            )
        return httpx.Response(200, json={})

    assert real_rt.real is not None
    await real_rt.real.rest.aclose()
    real_rt.real._rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="key-chat-sec",
        private_key=pk,
        account_id="55667788",
        transport=httpx.MockTransport(mock_real_broker),
    )
    real_rt.real.rest.access_point = "https://ap-real-chat.exness.com"
    await real_rt.real.rest.get_account_details()

    chat_reply_mode = {"kind": "open"}

    def chat_bridge_handler(_request: httpx.Request) -> httpx.Response:
        if chat_reply_mode["kind"] == "kill_switch":
            action_json = json.dumps({"action": "kill_switch", "reason": "emergency_chat"})
        else:
            action_json = json.dumps(
                {
                    "action": "open_position",
                    "side": "buy",
                    "volume": "0.01",
                    "stopLoss": sl1,
                }
            )
        text = f"Executing.\n```nyxholm-trade-action\n{action_json}\n```"
        sse = f"data: {json.dumps({'delta': text})}\n\ndata: [DONE]\n\n"
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    real_rt.chat = HermesTradingChat(real_rt, transport=httpx.MockTransport(chat_bridge_handler))

    with TestClient(real_app) as client:
        # Real mode chat action executes without any step-up header
        r_open = client.post(
            "/v1/trading/chat/stream",
            json={"message": "Buy 0.01 lot"},
        )
        assert r_open.status_code == 200
        assert "step_up_required" not in r_open.text
        assert "Eksekusi Berhasil" in r_open.text
        assert real_open_calls["n"] == 1

        # Emergency kill_switch via chat also needs no step-up
        chat_reply_mode["kind"] = "kill_switch"
        r_ks = client.post(
            "/v1/trading/chat/stream",
            json={"message": "Kill switch now"},
        )
        assert r_ks.status_code == 200
        assert "Kill Switch Aktif" in r_ks.text
        assert real_rt.kill_switch.is_halted() is True
