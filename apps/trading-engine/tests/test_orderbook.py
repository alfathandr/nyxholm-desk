"""Unit tests for multi-exchange public Level 2 Crypto Order Book (BTCUSD & ETHUSD)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.router import router as trading_router
from app.bot.autopilot_context import build_context, build_prompts
from app.config import Settings
from app.domain import TickSnapshot
from app.orderbook import CryptoOrderBookClient, summary_for_ai
from app.schemas.trading import TradingAutopilotConfig
from tests.pg import db_url
from tests.sim_broker import SimRuntime


def _settings(tmp_path: Path, *, instrument: str = "BTCUSD") -> Settings:
    return Settings(
        env="test",
        log_level="INFO",
        http_host="127.0.0.1",
        http_port=8091,
        data_dir=tmp_path,
        database_url=db_url(tmp_path),
        instrument=instrument,
        exness_discovery_base_url="https://api.example.com",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="",
    )


def _tick(instrument: str, bid: str, ask: str, *, digits: int = 2) -> TickSnapshot:
    now = datetime.now(UTC)
    return TickSnapshot(
        instrument=instrument,
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=digits,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


def _sample_binance_btc() -> dict[str, object]:
    # 5 bids: total=14.0, avg=2.8, 2.5*avg=7.0 -> 10.0 is wall
    # 5 asks: total=10.0, avg=2.0, 2.5*avg=5.0 -> 6.0 is wall
    return {
        "lastUpdateId": 123456,
        "bids": [
            ["95000.00", "1.0"],
            ["94990.00", "1.0"],
            ["94980.00", "10.0"],
            ["94970.00", "1.0"],
            ["94960.00", "1.0"],
        ],
        "asks": [
            ["95010.00", "1.0"],
            ["95020.00", "1.0"],
            ["95030.00", "1.0"],
            ["95040.00", "6.0"],
            ["95050.00", "1.0"],
        ],
    }


def _sample_okx_btc() -> dict[str, object]:
    return {
        "code": "0",
        "msg": "",
        "data": [
            {
                "bids": [
                    ["95001.00", "2.5", "0", "4"],
                    ["94995.00", "1.5", "0", "2"],
                    ["94990.00", "1.0", "0", "1"],
                    ["94985.00", "1.0", "0", "1"],
                    ["94980.00", "1.0", "0", "1"],
                ],
                "asks": [
                    ["95009.00", "1.0", "0", "2"],
                    ["95015.00", "2.0", "0", "3"],
                    ["95020.00", "1.0", "0", "1"],
                    ["95025.00", "1.0", "0", "1"],
                    ["95030.00", "1.0", "0", "1"],
                ],
                "ts": "1700000000000",
            }
        ],
    }


def _sample_kraken_btc() -> dict[str, object]:
    return {
        "error": [],
        "result": {
            "XXBTZUSD": {
                "bids": [
                    ["94998.00", "1.2", 1700000000],
                    ["94992.00", "2.8", 1700000000],
                    ["94985.00", "1.0", 1700000000],
                    ["94980.00", "1.0", 1700000000],
                    ["94975.00", "1.0", 1700000000],
                ],
                "asks": [
                    ["95012.00", "3.0", 1700000000],
                    ["95018.00", "1.0", 1700000000],
                    ["95024.00", "1.0", 1700000000],
                    ["95030.00", "1.0", 1700000000],
                    ["95036.00", "1.0", 1700000000],
                ],
            }
        },
    }


@pytest.mark.asyncio
async def test_unsupported_instruments_return_false_with_zero_http_calls(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={})

    client = CryptoOrderBookClient(_settings(tmp_path), transport=httpx.MockTransport(handler))

    for sym in ("XAUUSD", "XAUUSDm", "EURUSD", "EURUSDc"):
        resp = await client.fetch(sym, depth=20)
        assert resp.supported is False
        assert resp.bids == []
        assert resp.asks == []
        assert resp.error is None
    assert calls == []


@pytest.mark.asyncio
async def test_btcusd_binance_parse_walls_imbalance_basis_and_cache(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert "fapi.binance.com/fapi/v1/depth" in str(request.url)
        assert "symbol=BTCUSDT" in str(request.url)
        return httpx.Response(200, json=_sample_binance_btc())

    client = CryptoOrderBookClient(_settings(tmp_path), transport=httpx.MockTransport(handler))
    # Exness mid = (95020 + 95030) / 2 = 95025.00; exchange mid = (95000 + 95010) / 2 = 95005.00
    # exnessBasis = 95025.00 - 95005.00 = 20.00
    quote = _tick("BTCUSDm", "95020.00", "95030.00")

    resp = await client.fetch("BTCUSDm", depth=5, quote=quote)
    assert resp.supported is True
    assert resp.instrument == "BTCUSD"
    assert resp.source == "binance_futures"
    assert resp.source_symbol == "BTCUSDT"
    assert resp.mid_price == "95005.00"
    assert resp.spread == "10.00"
    assert resp.exness_basis == "20.00"
    assert resp.bid_volume_total == "14.0000"
    assert resp.ask_volume_total == "10.0000"
    # imbalance = (14 - 10) / 24 * 100 = 16.7%
    assert resp.imbalance_pct == 16.7
    assert resp.error is None

    assert len(resp.bids) == 5
    assert len(resp.asks) == 5
    assert resp.bids[2].price == "94980.00"
    assert resp.bids[2].is_wall is True
    assert resp.bids[0].is_wall is False
    assert resp.asks[3].price == "95040.00"
    assert resp.asks[3].is_wall is True
    assert resp.bids[-1].depth_pct == 100.0
    assert resp.top_bid_wall is not None
    assert resp.top_bid_wall.price == "94980.00"
    assert resp.top_bid_wall.size == "10.0000"
    assert resp.top_bid_wall.notional_usd == "949800.00"
    assert resp.top_ask_wall is not None
    assert resp.top_ask_wall.price == "95040.00"
    assert resp.top_ask_wall.size == "6.0000"

    # AI summary shape
    ai_summary = summary_for_ai(resp)
    assert ai_summary["source"] == "binance_futures"
    assert ai_summary["midPrice"] == "95005.00"
    assert ai_summary["exnessBasis"] == "20.00"
    assert ai_summary["imbalancePct"] == 16.7
    assert len(ai_summary["topBidWalls"]) == 3
    assert ai_summary["topBidWalls"][0]["price"] == "94980.00"
    assert len(ai_summary["topAskWalls"]) == 3
    assert ai_summary["topAskWalls"][0]["price"] == "95040.00"

    # Cache hit within TTL: zero additional HTTP calls, but updates exnessBasis for new quote
    quote2 = _tick("BTCUSDm", "95000.00", "95002.00")  # mid = 95001.00 -> basis = -4.00
    cached_resp = await client.fetch("BTCUSD", depth=5, quote=quote2)
    assert len(calls) == 1
    assert cached_resp.exness_basis == "-4.00"


@pytest.mark.asyncio
async def test_failover_binance_451_to_okx_to_kraken_and_unavailable(tmp_path: Path) -> None:
    calls: list[str] = []
    mode = {"okx_ok": True, "kraken_ok": True}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "fapi.binance.com" in url:
            return httpx.Response(451, json={"code": 0, "msg": "Service unavailable from region"})
        if "www.okx.com" in url:
            if mode["okx_ok"]:
                return httpx.Response(200, json=_sample_okx_btc())
            return httpx.Response(403, json={"msg": "Forbidden"})
        if "api.kraken.com" in url:
            if mode["kraken_ok"]:
                return httpx.Response(200, json=_sample_kraken_btc())
            raise httpx.ConnectTimeout("timeout")
        return httpx.Response(404)

    client = CryptoOrderBookClient(
        _settings(tmp_path),
        transport=httpx.MockTransport(handler),
        cache_ttl_seconds=0.0,
        cooldown_seconds=120.0,
    )

    # 1. Binance 451 -> OKX succeeds
    r1 = await client.fetch("BTCUSD", depth=5)
    assert r1.supported is True
    assert r1.source == "okx_spot"
    assert r1.source_symbol == "BTC-USDT"
    assert r1.mid_price == "95005.00"
    assert len(calls) == 2  # binance then okx

    # 2. OKX now fails -> Binance is skipped (in cooldown), OKX fails, Kraken succeeds
    mode["okx_ok"] = False
    calls.clear()
    r2 = await client.fetch("BTCUSD", depth=5)
    assert r2.supported is True
    assert r2.source == "kraken"
    assert r2.source_symbol == "XBTUSD"
    assert r2.mid_price == "95005.00"
    assert len(calls) == 2  # okx then kraken (binance skipped!)
    assert all("fapi.binance.com" not in u for u in calls)

    # 3. Kraken also fails -> returns error="orderbook_unavailable", never crashes
    mode["kraken_ok"] = False
    calls.clear()
    r3 = await client.fetch("BTCUSD", depth=5)
    assert r3.supported is True
    assert r3.error == "orderbook_unavailable"
    assert r3.bids == []
    assert r3.asks == []
    assert len(calls) == 1  # only kraken attempted (binance & okx in cooldown)


def test_router_orderbook_endpoint_and_aliases(tmp_path: Path) -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_sample_binance_btc())

    rt = SimRuntime(_settings(tmp_path, instrument="BTCUSD"))
    rt.orderbook = CryptoOrderBookClient(
        rt.settings, transport=httpx.MockTransport(handler)
    )
    asyncio.run(rt.set_instrument("BTCUSD"))
    asyncio.run(rt.market_data.publish_tick(_tick("BTCUSD", "95015.00", "95025.00")))

    app = FastAPI()
    app.state.runtime = rt
    app.include_router(trading_router)
    client = TestClient(app)

    res = client.get("/v1/trading/orderbook?depth=5")
    assert res.status_code == 200
    body = res.json()
    assert body["supported"] is True
    assert body["instrument"] == "BTCUSD"
    assert body["source"] == "binance_futures"
    assert body["sourceSymbol"] == "BTCUSDT"
    assert body["midPrice"] == "95005.00"
    assert body["exnessBasis"] == "15.00"
    assert body["imbalancePct"] == 16.7
    assert body["topBidWall"]["price"] == "94980.00"
    assert body["topAskWall"]["price"] == "95040.00"
    assert len(body["bids"]) == 5
    assert body["bids"][2]["isWall"] is True

    # Out-of-range depth rejected by Query(ge=5, le=50)
    assert client.get("/v1/trading/orderbook?depth=2").status_code == 422
    assert client.get("/v1/trading/orderbook?depth=100").status_code == 422


@pytest.mark.asyncio
async def test_autopilot_context_injects_orderbook_for_btcusd_and_omits_for_xauusd(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_sample_binance_btc())

    cfg = TradingAutopilotConfig(enabled=True)

    # 1. BTCUSD runtime -> ctx["orderBook"] present & build_prompts mentions orderBook
    btc_rt = SimRuntime(_settings(tmp_path / "btc", instrument="BTCUSD"))
    btc_rt.orderbook = CryptoOrderBookClient(
        btc_rt.settings, transport=httpx.MockTransport(handler)
    )
    await btc_rt.set_instrument("BTCUSD")
    await btc_rt.market_data.publish_tick(_tick("BTCUSD", "95015.00", "95025.00"))

    btc_ctx = await build_context(
        btc_rt,
        cfg=cfg,
        tracks={},
        phase="active",
        wind_down_reason=None,
        effective_interval_seconds=60,
    )
    assert "orderBook" in btc_ctx
    assert btc_ctx["orderBook"]["source"] == "binance_futures"
    assert btc_ctx["orderBook"]["exnessBasis"] == "15.00"
    assert len(btc_ctx["orderBook"]["topBidWalls"]) == 3

    btc_sys, _ = build_prompts(btc_ctx, cfg)
    assert "ORDER BOOK CONFLUENCE (`orderBook`)" in btc_sys
    assert "exnessBasis" in btc_sys

    # 2. XAUUSD runtime -> ctx["orderBook"] omitted & build_prompts omits orderBook note
    xau_rt = SimRuntime(_settings(tmp_path / "xau", instrument="XAUUSD"))
    xau_rt.orderbook = CryptoOrderBookClient(
        xau_rt.settings, transport=httpx.MockTransport(handler)
    )
    await xau_rt.market_data.publish_tick(_tick("XAUUSD", "3100.00", "3100.20"))

    xau_ctx = await build_context(
        xau_rt,
        cfg=cfg,
        tracks={},
        phase="active",
        wind_down_reason=None,
        effective_interval_seconds=60,
    )
    assert "orderBook" not in xau_ctx

    xau_sys, _ = build_prompts(xau_ctx, cfg)
    assert "ORDER BOOK CONFLUENCE (`orderBook`)" not in xau_sys


@pytest.mark.asyncio
async def test_deep_whale_walls_aggregation_spacing_and_cache_basis_shift(
    tmp_path: Path,
) -> None:
    # Build deep BTCUSD book spanning multiple $25 buckets:
    # Bid buckets:
    #  - [94800..94825): 15.0 + 25.0 = 40.0 BTC -> ~$3.79M (jumbo wall #1)
    #  - [94700..94725): 30.0 BTC -> ~$2.84M (jumbo wall #2)
    #  - [94600..94625): 22.0 BTC -> ~$2.08M (jumbo wall #3)
    #  - [94500..94525): 18.0 BTC -> ~$1.70M (dropped because max 3 per side)
    #  - 5 shallow buckets @ 1.0 BTC each (below 2.0x average threshold)
    #  - [95000]: 0.5 BTC (small notional < $150k even if threshold met -> ignored)
    deep_btc = {
        "lastUpdateId": 999,
        "bids": [
            ["95000.00", "0.5"],
            ["94980.00", "0.5"],
            ["94960.00", "1.0"],
            ["94940.00", "0.5"],
            ["94930.00", "1.0"],
            ["94910.00", "1.0"],
            ["94890.00", "0.5"],
            ["94880.00", "1.0"],
            ["94860.00", "1.0"],
            ["94840.00", "0.5"],
            ["94820.00", "15.0"],
            ["94805.00", "25.0"],
            ["94710.00", "30.0"],
            ["94610.00", "22.0"],
            ["94510.00", "18.0"],
        ],
        "asks": [
            ["95010.00", "0.4"],
            ["95030.00", "0.5"],
            ["95050.00", "1.0"],
            ["95080.00", "1.0"],
            ["95110.00", "1.0"],
            ["95130.00", "1.0"],
            ["95160.00", "1.0"],
            # Close buckets (< 1.5 * $25 = $37.5 apart): [95200..95225) wins over [95225..95250)
            ["95210.00", "35.0"],
            ["95230.00", "28.0"],
            ["95410.00", "26.0"],
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert "limit=500" in str(request.url)
        return httpx.Response(200, json=deep_btc)

    client = CryptoOrderBookClient(_settings(tmp_path), transport=httpx.MockTransport(handler))
    # exchange mid = (95000 + 95010) / 2 = 95005.00
    # Exness mid = 95025.00 -> basis = +20.00
    q1 = _tick("BTCUSDm", "95020.00", "95030.00")
    resp = await client.fetch("BTCUSD", depth=5, quote=q1)

    # Normal L2 table still honors depth=5
    assert len(resp.bids) == 5
    assert len(resp.asks) == 5

    # Whale walls detected from full deep book, shifted by +20.00 Exness basis
    assert resp.exness_basis == "20.00"
    bid_walls = [w for w in resp.whale_walls if w.side == "bid"]
    ask_walls = [w for w in resp.whale_walls if w.side == "ask"]

    assert len(bid_walls) == 3  # max 3 per side
    assert len(ask_walls) == 2  # [95230] suppressed because too close (<$37.5)

    # Bid wall #1 VWAP = (94820*15 + 94805*25)/40 = 94810.625 (+20.00 = 94830.625)
    w1 = bid_walls[0]
    assert w1.size == "40.0000"
    assert w1.exchange_price == "94810.62"
    assert w1.price == "94830.62"
    assert w1.zone_low == "94820.00"  # 94800 + 20
    assert w1.zone_high == "94845.00"  # 94825 + 20
    assert w1.strength_ratio >= 2.0

    # AI summary includes whaleWalls
    ai = summary_for_ai(resp)
    assert len(ai["whaleWalls"]) == 5

    # Cache hit with shifted Exness quote: mid=95035.00 -> basis=+30.00 (delta +10.00)
    q2 = _tick("BTCUSDm", "95030.00", "95040.00")
    cached = await client.fetch("BTCUSD", depth=5, quote=q2)
    assert cached.exness_basis == "30.00"
    cached_bid1 = next(w for w in cached.whale_walls if w.side == "bid")
    assert cached_bid1.price == "94840.62"
    assert cached_bid1.zone_low == "94830.00"
    assert cached_bid1.zone_high == "94855.00"

    # ETHUSD small notional (< $75k) is filtered out
    small_eth = {
        "bids": [["3000.00", "1.0"], ["2997.50", "1.0"], ["2990.00", "10.0"]],
        "asks": [["3001.00", "1.0"], ["3003.50", "1.0"], ["3010.00", "10.0"]],
    }
    eth_client = CryptoOrderBookClient(
        _settings(tmp_path / "eth", instrument="ETHUSD"),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=small_eth)),
    )
    eth_resp = await eth_client.fetch("ETHUSD", depth=10)
    assert eth_resp.whale_walls == []
