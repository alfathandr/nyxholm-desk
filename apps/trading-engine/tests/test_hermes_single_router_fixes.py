"""Regression tests: gateway router config shape, account-scoped candle cache, USDJPY risk."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import instruments
from app.ai import client as ai_client
from app.risk.guard import compute_committed_risk_usd
from app.schemas.trading import TradingCandle, TradingPosition
from tests.test_xau_pro_optimizations import SimRuntime, _settings


def test_router_config_path_matches_gateway_route() -> None:
    assert ai_client.ROUTER_CONFIG_PATH == "/internal/trading/ai-router/config"


def test_set_router_timeouts_is_single_attempt() -> None:
    try:
        ai_client.set_router_timeouts(
            {"deep_audit_and_reeval": {"timeoutSeconds": 180, "fallback1Model": "x"}}
        )
        assert ai_client.role_router_timeout("deep_audit_and_reeval") == (180.0, 1)
    finally:
        ai_client.set_router_timeouts({})


@pytest.mark.asyncio
async def test_refresh_router_timeouts_reads_nested_gateway_payload(tmp_path: Path) -> None:
    payload = {
        "config": {"roles": {"fast_scanner_and_guard": {"timeoutSeconds": 33}}},
        "catalog": [],
    }
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=payload)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    old_clients = dict(ai_client._SHARED_CLIENTS)
    ai_client._SHARED_CLIENTS.clear()
    ai_client._SHARED_CLIENTS[("bridge", "")] = client
    ai_client._router_timeouts_fetched_at = None
    try:
        settings = replace(_settings(tmp_path), gateway_ai_bridge_url="http://gateway.test")
        await ai_client.refresh_router_timeouts(settings, force=True)
        assert seen == ["/internal/trading/ai-router/config"]
        assert ai_client.role_router_timeout("fast_scanner_and_guard") == (33.0, 1)
    finally:
        await client.aclose()
        ai_client._SHARED_CLIENTS.clear()
        ai_client._SHARED_CLIENTS.update(old_clients)
        ai_client._router_timeouts_fetched_at = None
        ai_client.set_router_timeouts({})


@pytest.mark.asyncio
async def test_candle_cache_is_scoped_per_account(tmp_path: Path) -> None:
    from app.bot.autopilot_context import _CANDLE_CACHE, _candles

    _CANDLE_CACHE.clear()
    rt = SimRuntime(_settings(tmp_path))
    base_ts = int((datetime.now(UTC) - timedelta(hours=12)).timestamp())

    def bars(close: str) -> list[TradingCandle]:
        return [
            TradingCandle(
                time=base_ts + i * 14400, open=close, high=close, low=close, close=close
            )
            for i in range(3)
        ]

    class _Adapter:
        mode = "real"
        fail = False
        close = "3605.00"

        async def get_candles(self, tf: str, count: int = 50) -> Any:
            if self.fail:
                raise RuntimeError("transient broker timeout")
            return type("Res", (), {"items": bars(self.close)})()

    adapter = _Adapter()
    rt.active_adapter = lambda: adapter  # type: ignore[method-assign]
    rt._origin_account_key = lambda: "acct-a"  # type: ignore[method-assign]
    assert (await _candles(rt, "H4", 20))[-1].close == "3605.00"

    # Another account fails its first fetch: it must not inherit account A's cached candles.
    rt._origin_account_key = lambda: "acct-b"  # type: ignore[method-assign]
    adapter.fail = True
    other = await _candles(rt, "H4", 20)
    assert all(c.close != "3605.00" for c in other)

    # Account A still gets its own cache on a transient failure.
    rt._origin_account_key = lambda: "acct-a"  # type: ignore[method-assign]
    assert (await _candles(rt, "H4", 20))[-1].close == "3605.00"


def test_usdjpy_committed_risk_uses_position_price_without_live_quote() -> None:
    instruments._QUOTED_AT.pop("USDJPY", None)
    pos = TradingPosition(
        id="p-jpy",
        mode="real",
        instrument="USDJPYm",
        side="buy",
        volume="1.00",
        openPrice="200.00",
        currentPrice="200.00",
        stopLoss="199.00",
        floatingPnl="0.00",
        commission="0.00",
        swap="0.00",
        usedMargin="0.00",
        openedAt=datetime.now(UTC),
    )
    risk = compute_committed_risk_usd(
        open_positions=[pos], contract_size=Decimal("100"), active_instrument="XAUUSD"
    )
    # 1 lot = 100000 units, 1.00 yen move at 200 = 100000 / 200 = $500.
    # The static reference price (150) would give about $667.
    assert risk == Decimal("500.000000")
