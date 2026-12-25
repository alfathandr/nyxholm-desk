"""Unit tests for Exness Ed25519 signing, 2-step host discovery, /limits, WS & TradingAdapter."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.config import Settings
from app.domain import TickSnapshot, TradingAdapter
from app.exness.client import (
    USER_AGENT,
    ExnessRealAdapter,
    ExnessRestClient,
    ExnessWsClient,
    _ExnessClientConnection,
    _extract_tick_entries,
)
from app.exness.errors import ExnessRateLimitError
from app.exness.signing import (
    EMPTY_BODY_SHA256_B64URL,
    build_signed_headers,
    load_ed25519_private_key,
)
from app.runtime import TradingRuntime
from app.schemas.trading import (
    TradingCandle,
    TradingCandlesResponse,
    TradingOpenPositionRequest,
)


def _b64url_decode(val: str) -> bytes:
    pad = "=" * ((4 - len(val) % 4) % 4)
    return base64.urlsafe_b64decode(val + pad)


def _generate_keys() -> tuple[Ed25519PrivateKey, str, str]:
    pk = Ed25519PrivateKey.generate()
    seed = pk.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub = pk.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    hex_128 = (seed + pub).hex()
    pem = pk.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return pk, hex_128, pem


def test_ed25519_key_loading_128hex_and_pem_and_signature_verification() -> None:
    pk, hex_128, pem = _generate_keys()
    loaded_hex = load_ed25519_private_key(hex_128)
    loaded_pem = load_ed25519_private_key(pem)

    # Corrupted public half in 128-hex must be rejected
    bad_hex = hex_128[:64] + ("ff" * 32)
    with pytest.raises(ValueError, match="public half does not match"):
        load_ed25519_private_key(bad_hex)

    # Verify signed GET request headers
    path = "/v1/configuration/accounts/123456/account"
    hdrs = build_signed_headers(
        api_key="exnsk-live-test",
        private_key=loaded_hex,
        method="GET",
        path_with_query=path,
        body=b"",
        idempotency_key="",
        timestamp_ms=1773656070123,
    )
    assert hdrs["EXN-API-KEY"] == "exnsk-live-test"
    assert hdrs["EXN-IDEMPOTENCY-KEY"] == ""
    assert hdrs["EXN-TIMESTAMP"] == "1773656070123"
    assert hdrs["EXN-SIGN-VERSION"] == "1"
    assert "=" not in hdrs["EXN-DATA"]
    assert "=" not in hdrs["EXN-SIGN"]

    decoded_bytes = _b64url_decode(hdrs["EXN-DATA"])
    sig_bytes = _b64url_decode(hdrs["EXN-SIGN"])
    # Official rule: EXN-SIGN signs decoded EXN-DATA bytes (raises InvalidSignature if wrong)
    pk.public_key().verify(sig_bytes, decoded_bytes)

    payload = json.loads(decoded_bytes.decode("utf-8"))
    assert payload["body_hash"] == EMPTY_BODY_SHA256_B64URL
    assert payload["method"] == "GET"
    assert payload["path"] == path
    assert payload["sign_version"] == 1

    # Duplicate query params must fail before signing
    with pytest.raises(ValueError, match="Duplicate query parameter"):
        build_signed_headers(
            api_key="exnsk-live-test",
            private_key=loaded_pem,
            method="GET",
            path_with_query="/v1/trading/access-point?account_id=1&account_id=2",
        )

    # Mutating POST requires non-empty idempotency key
    with pytest.raises(ValueError, match="non-empty EXN-IDEMPOTENCY-KEY"):
        build_signed_headers(
            api_key="exnsk-live-test",
            private_key=loaded_pem,
            method="POST",
            path_with_query="/v1/trading/accounts/123456/positions",
            body=b'{"instrument":"XAUUSD"}',
            idempotency_key="",
        )


@pytest.mark.asyncio
async def test_exness_discovery_limits_gold_detection_and_202_open() -> None:
    pk, _, _ = _generate_keys()
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(f"{request.method} {request.url.host}{request.url.raw_path.decode()}")
        # Verify signed headers are always present
        assert request.headers["EXN-API-KEY"] == "exnsk-live-test"
        assert request.headers["EXN-SIGN-VERSION"] == "1"
        decoded = _b64url_decode(request.headers["EXN-DATA"])
        pk.public_key().verify(_b64url_decode(request.headers["EXN-SIGN"]), decoded)

        path = request.url.path
        if path == "/v1/trading/access-point":
            assert request.url.params["account_id"] == "987654"
            return httpx.Response(
                200,
                json={"access_point": "https://ap-eu1.exness.com", "account_id": "987654"},
            )
        if path == "/v1/configuration/accounts/987654/limits":
            return httpx.Response(
                200,
                json={
                    "limits": {
                        "rest": {
                            "global_account_rate": {"limit": 20, "window_seconds": 60},
                            "methods": [
                                {
                                    "api_operation_id": "openPosition",
                                    "rate_limit": {"limit": 1, "window_seconds": 60},
                                },
                                {
                                    "api_operation_id": "getCandleHistory",
                                    "rate_limit": {"limit": 10, "window_seconds": 60},
                                    "limits": {"max_candles_per_request": 500},
                                },
                            ],
                        }
                    }
                },
            )
        if path == "/v1/configuration/accounts/987654/account":
            return httpx.Response(
                200,
                json={
                    "account_id": "987654",
                    "settings": {
                        "currency": "USD",
                        "leverage": "1:500",
                        "margin_call_level": "60",
                        "stopout_level": "0",
                        "trade_mode": "enabled",
                        "account_status": "active",
                    },
                },
            )
        if path == "/v1/configuration/accounts/987654/instruments":
            return httpx.Response(200, json={"instruments": ["EURUSDm", "XAUUSDm"]})
        if path == "/v1/configuration/accounts/987654/instruments/XAUUSDm/conditions":
            return httpx.Response(
                200,
                json={
                    "instrument": "XAUUSDm",
                    "point_digits": 3,
                    "contract_size": "100",
                    "volume_min": "0.01",
                    "volume_max": "200",
                    "volume_step": "0.01",
                    "calc_mode": "cfd_leverage",
                    "trade_mode": "enabled",
                },
            )
        if path == "/v1/trading/accounts/987654/positions" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            assert body["instrument"] == "XAUUSDm"
            assert request.headers["EXN-IDEMPOTENCY-KEY"] == "req-open-1"
            return httpx.Response(
                202,
                json={
                    "operation_id": "op-789",
                    "client_request_id": "req-open-1",
                    "status": "accepted",
                },
            )
        return httpx.Response(404, json={"code": 2000, "error_message": "ACCOUNT_NOT_FOUND"})

    client = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="exnsk-live-test",
        private_key=pk,
        account_id="987654",
        proxy_url="http://gateway:8091",
        transport=httpx.MockTransport(handler),
    )
    try:
        spec = await client.bootstrap("XAUUSD")
        assert client.access_point == "https://ap-eu1.exness.com"
        assert spec.instrument == "XAUUSDm"
        assert spec.point_digits == 3
        assert client.rate_limiter.loaded is True
        assert (
            client.rate_limiter.get_operation_constant(
                "getCandleHistory", "max_candles_per_request"
            )
            == 500
        )

        # Verify TradingAdapter protocol parity & 202 Accepted handling
        adapter = ExnessRealAdapter(client)
        assert isinstance(adapter, TradingAdapter)

        tick = TickSnapshot(
            instrument="XAUUSDm",
            bid=Decimal("2650.000"),
            ask=Decimal("2650.200"),
            point_digits=3,
            source_timestamp=datetime.now(UTC),
            observed_at=datetime.now(UTC),
            source="exness_ws",
        )
        ack = await adapter.open_position(
            TradingOpenPositionRequest(
                instrument="XAUUSDm",
                side="buy",
                volume="0.05",
                stopLoss="2645.000",
                takeProfit="2660.000",
            ),
            tick,
            client_request_id="req-open-1",
        )
        assert ack.status == "accepted"
        assert ack.operation_id == "op-789"
        assert ack.client_request_id == "req-open-1"

        # Second openPosition within 60s hits dynamic local rate limit (limit=1)
        with pytest.raises(ExnessRateLimitError):
            await adapter.open_position(
                TradingOpenPositionRequest(
                    instrument="XAUUSDm", side="buy", volume="0.05", stopLoss="2645.000"
                ),
                tick,
                client_request_id="req-open-2",
            )

        # Check WebSocket connect kwargs carry signed GET handshake, subprotocol handler & proxy URL
        ws_client = ExnessWsClient(rest_client=client)
        kwargs = ws_client._connect_kwargs("/v1/server-events/accounts/987654/ws/ticks")
        assert kwargs["proxy"] == "http://gateway:8091"
        assert kwargs["additional_headers"]["EXN-IDEMPOTENCY-KEY"] == ""
        assert "User-Agent" not in kwargs["additional_headers"]
        assert kwargs["user_agent_header"] == USER_AGENT
        assert kwargs["create_connection"] is _ExnessClientConnection
        sub = ws_client.build_ticks_subscription("XAUUSDm")
        assert sub["subscribe"] == {"event": "ticks", "instruments": ["XAUUSDm"]}
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_exness_ws_client_connection_accepts_server_subprotocol() -> None:
    from websockets.client import ClientProtocol
    from websockets.datastructures import Headers
    from websockets.uri import parse_uri

    protocol = ClientProtocol(parse_uri("wss://ap-eu1.exness.com/v1/server-events/ws/ticks"))
    _ExnessClientConnection(protocol)

    # Server returning a Sec-WebSocket-Protocol header must not raise NegotiationError
    assert protocol.process_subprotocol(Headers({"Sec-WebSocket-Protocol": "json"})) == "json"
    assert protocol.process_subprotocol(Headers({"Sec-WebSocket-Protocol": "exness-v1"})) == (
        "exness-v1"
    )
    assert protocol.process_subprotocol(Headers()) is None


def test_extract_tick_entries_handles_flat_and_wrapped_envelopes() -> None:
    flat = _extract_tick_entries(
        {
            "instrument": "XAUUSD",
            "bid": "2650.10",
            "ask": "2650.30",
            "timestamp": "2026-11-27T01:00:00Z",
        }
    )
    assert len(flat) == 1
    assert flat[0]["bid"] == "2650.10"

    wrapped_data = _extract_tick_entries(
        {
            "event": "ticks",
            "instrument": "XAUUSD",
            "timestamp": 1764205200,
            "data": {"bid": "2651.00", "ask": "2651.20"},
        }
    )
    assert len(wrapped_data) == 1
    assert wrapped_data[0]["instrument"] == "XAUUSD"
    assert wrapped_data[0]["timestamp"] == 1764205200
    assert wrapped_data[0]["bid"] == "2651.00"

    wrapped_list = _extract_tick_entries(
        {
            "event": "ticks",
            "ticks": [
                {"instrument": "XAUUSD", "bid": "2652.00", "ask": "2652.20"},
                {"instrument": "XAUUSD", "bid": "2652.50", "ask": "2652.70"},
            ],
        }
    )
    assert len(wrapped_list) == 2
    assert wrapped_list[1]["ask"] == "2652.70"

    # Subscription ACK without bid/ask yields empty list
    assert _extract_tick_entries({"id": "ticks-xauusd-1", "status": "subscribed"}) == []


@pytest.mark.asyncio
async def test_exness_real_adapter_get_candles_parses_iso_and_epoch_sorted() -> None:
    pk, _, _ = _generate_keys()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/market-data/accounts/987654/candles":
            return httpx.Response(
                200,
                json={
                    "candles": [
                        {
                            "time": 1764206100,  # 2025-11-27T01:15:00Z
                            "open": "2651.00",
                            "high": "2653.00",
                            "low": "2650.50",
                            "close": "2652.00",
                            "volume": 120,
                        },
                        {
                            "time": "2025-11-27T01:00:00Z",
                            "open": "2650.00",
                            "high": "2651.50",
                            "low": "2649.50",
                            "close": "2651.00",
                            "volume": 95,
                        },
                    ]
                },
            )
        return httpx.Response(404)

    client = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="exnsk-live-test",
        private_key=pk,
        account_id="987654",
        transport=httpx.MockTransport(handler),
    )
    client.access_point = "https://ap-eu1.exness.com"
    try:
        adapter = ExnessRealAdapter(client)
        res = await adapter.get_candles("M15", count=200)
        assert res.source == "exness_rest"
        assert len(res.items) == 2
        assert res.items[0].time < res.items[1].time
        assert res.items[0].open == "2650.00"
        assert res.items[1].close == "2652.00"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_demo_sim_backfills_historical_candles_and_merges_live_ticks(
    tmp_path: Path,
) -> None:
    cfg = Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)})
    rt = TradingRuntime(cfg)

    bucket_prev = 1764204300
    bucket_cur = 1764205200  # 2025-11-27T01:00:00Z (multiple of 900s)
    bucket_next = bucket_cur + 900
    calls = 0

    async def fake_provider(
        timeframe: str,
        count: int,
        start: datetime | None,
        end: datetime | None,
    ) -> TradingCandlesResponse:
        nonlocal calls
        calls += 1
        return TradingCandlesResponse(
            instrument="XAUUSD",
            timeframe="M15",
            source="exness_rest",
            items=[
                TradingCandle(
                    time=bucket_prev,
                    open="2648.00",
                    high="2650.00",
                    low="2647.50",
                    close="2649.50",
                    volume="80",
                ),
                TradingCandle(
                    time=bucket_cur,
                    open="2649.50",
                    high="2651.00",
                    low="2649.00",
                    close="2650.20",
                    volume="40",
                ),
            ],
        )

    rt.demo.set_historical_candles_provider(fake_provider)

    # Push one live tick inside bucket_cur (new high, live close) and one in bucket_next
    await rt.market_data.publish_tick(
        TickSnapshot(
            instrument="XAUUSD",
            bid=Decimal("2652.40"),
            ask=Decimal("2652.60"),
            point_digits=2,
            source_timestamp=datetime.fromtimestamp(bucket_cur + 120, tz=UTC),
            observed_at=datetime.now(UTC),
            source="exness_ws",
        )
    )
    await rt.market_data.publish_tick(
        TickSnapshot(
            instrument="XAUUSD",
            bid=Decimal("2653.10"),
            ask=Decimal("2653.30"),
            point_digits=2,
            source_timestamp=datetime.fromtimestamp(bucket_next + 10, tz=UTC),
            observed_at=datetime.now(UTC),
            source="exness_ws",
        )
    )

    candles = await rt.demo.get_candles("M15", count=200)
    assert candles.source == "exness_rest"
    assert [c.time for c in candles.items] == [bucket_prev, bucket_cur, bucket_next]
    # Overlapping bucket preserves historical open while incorporating live high & close
    assert candles.items[1].open == "2649.50"
    assert candles.items[1].high == "2652.40"
    assert candles.items[1].low == "2649.00"
    assert candles.items[1].close == "2652.40"
    assert candles.items[2].close == "2653.10"

    # Second call within TTL hits cache without calling upstream provider again
    await rt.demo.get_candles("M15", count=200)
    assert calls == 1

    # Upstream failure falls back smoothly to live MarketDataGateway bars
    async def broken_provider(
        timeframe: str,
        count: int,
        start: datetime | None,
        end: datetime | None,
    ) -> TradingCandlesResponse:
        raise RuntimeError("exness rest temporary 503")

    rt.demo.set_historical_candles_provider(broken_provider)
    fallback = await rt.demo.get_candles("M15", count=200)
    assert fallback.source == "exness_ws"
    assert [c.time for c in fallback.items] == [bucket_cur, bucket_next]


def test_demo_sim_runs_cleanly_without_exness_secrets_and_blocks_real_switch(
    tmp_path: Path,
) -> None:
    cfg = Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)})
    rt = TradingRuntime(cfg)
    status = rt.get_status()
    assert status.mode == "demo_sim"
    assert status.real_account_configured is False
    assert status.exness_connected is False

    with pytest.raises(ValueError, match="not configured"):
        rt.set_mode("real")


@pytest.mark.asyncio
async def test_exness_real_adapter_cache_boundary_swap_history_account_type_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pk, _, _ = _generate_keys()
    candle_calls = {"n": 0}
    close_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/configuration/accounts/987654/account":
            return httpx.Response(
                200,
                json={
                    "account_id": "987654",
                    "settings": {
                        "account_type": "raw_spread",
                        "currency": "USD",
                        "leverage": "1:500",
                        "margin_call_level": "30",
                        "stopout_level": "0",
                    },
                },
            )
        if path == "/v1/market-data/accounts/987654/candles":
            candle_calls["n"] += 1
            return httpx.Response(
                200,
                json={
                    "candles": [
                        {
                            "time": "2026-05-01T10:00:00Z",
                            "open": "2650.00",
                            "high": "2652.00",
                            "low": "2649.50",
                            "close": "2651.00",
                            "volume": 50 + candle_calls["n"],
                        }
                    ]
                },
            )
        if path == "/v1/trading/accounts/987654/snapshot":
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "1000.00",
                        "equity": "1000.00",
                        "used_margin": "0",
                    },
                    "positions": [
                        {
                            "position_id": "pos-swap-1",
                            "instrument": "XAUUSD",
                            "direction": "buy",
                            "volume": "0.10",
                            "open_price": "2650.00",
                            "commission": "-0.70",
                            "swap": "-1.25",
                            "create_time": "2026-05-01T00:00:00Z",
                        }
                    ],
                    "orders": [],
                },
            )
        if path == "/v1/history/accounts/987654/deals":
            return httpx.Response(
                200,
                json={
                    "deals": [
                        {
                            "deal_id": "deal-open-1",
                            "position_id": "pos-1",
                            "type": "open",
                            "instrument": "XAUUSD",
                            "direction": "buy",
                            "volume": "0.10",
                            "price": "2650.00",
                            "commission": "-0.35",
                            "swap": "0.00",
                            "profit": "0.00",
                            "event_time": "2026-05-01T09:00:00Z",
                        },
                        {
                            "deal_id": "deal-close-1",
                            "position_id": "pos-1",
                            "type": "close",
                            "instrument": "XAUUSD",
                            "direction": "buy",
                            "volume": "0.10",
                            "price": "2655.00",
                            "commission": "-0.35",
                            "swap": "-1.15",
                            "profit": "50.00",
                            "event_time": "2026-05-01T10:00:00Z",
                        },
                    ]
                },
            )
        if (
            path == "/v1/trading/accounts/987654/positions/pos-swap-1"
            and request.method == "DELETE"
        ):
            close_calls.append(request.headers["EXN-IDEMPOTENCY-KEY"])
            return httpx.Response(
                202,
                json={"operation_id": "op-close-1", "status": "accepted"},
            )
        return httpx.Response(404)

    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="exnsk-live-test",
        private_key=pk,
        account_id="987654",
        transport=httpx.MockTransport(handler),
    )
    rest.access_point = "https://ap-eu1.exness.com"
    try:
        await rest.get_account_details()
        adapter = ExnessRealAdapter(rest)

        # 1. accountType inferred from _account_settings
        tick = TickSnapshot(
            instrument="XAUUSD",
            bid=Decimal("2652.00"),
            ask=Decimal("2652.20"),
            point_digits=2,
            source_timestamp=datetime.now(UTC),
            observed_at=datetime.now(UTC),
            source="exness_ws",
        )
        acct = await adapter.get_account(tick)
        assert acct.account_type == "raw_spread"

        # 2. list_positions floatingPnl includes + swap matching get_account
        positions = await adapter.list_positions(tick)
        assert len(positions) == 1
        # 0.10 * (2652.00 - 2650.00) * 100 + (-1.25) = 20.00 - 1.25 = 18.75
        assert positions[0].floating_pnl == "18.75"
        assert acct.floating_pnl == "18.75"

        # 3. _fetch_history_uncached: netPnl = profit + commission + swap, close entryPrice=None
        hist = await adapter.list_history(limit=20)
        by_id = {h.id: h for h in hist.items}
        assert by_id["deal-open-1"].entry_price == "2650.00"
        assert by_id["deal-open-1"].exit_price is None
        assert by_id["deal-open-1"].net_pnl == "-0.35"
        assert by_id["deal-close-1"].entry_price is None
        assert by_id["deal-close-1"].exit_price == "2655.00"
        assert by_id["deal-close-1"].net_pnl == "48.50"

        # 4. get_candles invalidates cache when UTC candle boundary is crossed even within TTL
        t_before = datetime(2026, 5, 1, 10, 4, 55, tzinfo=UTC)
        t_after = t_before + timedelta(seconds=10)  # 10:05:05Z -> new M5 bucket, <20s TTL
        monkeypatch.setattr("app.exness.client.utc_now", lambda: t_before)
        await adapter.get_candles("M5", count=50)
        await adapter.get_candles("M5", count=50)
        assert candle_calls["n"] == 1

        monkeypatch.setattr("app.exness.client.utc_now", lambda: t_after)
        await adapter.get_candles("M5", count=50)
        assert candle_calls["n"] == 2

        # 5. close_position accepts quote=None safely
        ack = await adapter.close_position("pos-swap-1", None, None, "close-none-quote")
        assert ack.status == "accepted"
        assert close_calls == ["close-none-quote"]
    finally:
        await rest.aclose()


@pytest.mark.asyncio
async def test_real_idr_uses_broker_equity_and_reads_today_realized_pnl() -> None:
    def mock_broker(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/account"):
            return httpx.Response(
                200, json={"account_type": "Raw Spread", "settings": {"currency": "IDR"}}
            )
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "1000000.00",
                        "equity": "992000.00",
                        "used_margin": "20000.00",
                    },
                    "positions": [
                        {
                            "position_id": "pos-1",
                            "instrument": "XAUUSD",
                            "direction": "buy",
                            "volume": "0.01",
                            "open_price": "2500.00",
                            "create_time": datetime.now(UTC).isoformat(),
                        }
                    ],
                },
            )
        if request.url.path.endswith("/deals"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "event_time": datetime.now(UTC).isoformat(),
                            "deal": {
                                "type": "close",
                                "deal_id": "123",
                                "profit": {"amount": "-28000", "currency": "IDR"},
                                "commission": "-4000",
                            },
                        },
                        {
                            "type": "balance",
                            "profit": "1000000",
                            "profit_currency": "IDR",
                        },
                    ]
                },
            )
        return httpx.Response(404)

    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="test-key",
        private_key=Ed25519PrivateKey.generate(),
        account_id="12345678",
        transport=httpx.MockTransport(mock_broker),
    )
    rest.access_point = "https://ap.exness.com"
    now = datetime.now(UTC)
    tick = TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal("2499.50"),
        ask=Decimal("2499.70"),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )
    try:
        await rest.get_account_details()
        adapter = ExnessRealAdapter(rest, account_units_per_usd="16000")
        snapshot = await adapter.get_account(tick)
        assert snapshot.account_type == "raw_spread"
        assert snapshot.currency == "IDR"
        assert snapshot.equity == "992000.00"
        assert snapshot.floating_pnl == "-8000.00"
        assert snapshot.realized_pnl_today == "-32000.00"
        (closed,) = (await adapter.list_history(kind="close")).items
        assert closed.kind == "close"
        assert closed.id == "123"
        assert closed.net_pnl == "-32000.00"
        (position,) = await adapter.list_positions(tick)
        assert position.current_price == "2499.50"
        assert position.floating_pnl == "-8000.00"

        adapter_without_rate = ExnessRealAdapter(rest)
        assert (await adapter_without_rate.get_account(tick)).account_units_per_usd is None
        (position_without_rate,) = await adapter_without_rate.list_positions(tick)
        assert position_without_rate.floating_pnl is None
    finally:
        await rest.aclose()


@pytest.mark.asyncio
async def test_demo_guard_uses_profile_contract_instead_of_connected_real_contract(
    tmp_path: Path,
) -> None:
    from app.domain import InstrumentSpec
    from app.schemas.trading import TradingDemoProfileUpdate

    rt = TradingRuntime(Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)}))
    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="test-key",
        private_key=Ed25519PrivateKey.generate(),
        account_id="12345678",
    )
    rt.real = ExnessRealAdapter(rest)
    rest._instrument_spec = InstrumentSpec(instrument="XAUUSDc", contract_size=Decimal(1))
    rt.market_data.instrument = "XAUUSDc"
    now = datetime.now(UTC)
    await rt.market_data.publish_tick(
        TickSnapshot(
            instrument="XAUUSDc",
            bid=Decimal("2500.00"),
            ask=Decimal("2500.20"),
            point_digits=2,
            source_timestamp=now,
            observed_at=now,
            source="exness_ws",
        )
    )
    req = TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2490.00")
    profile = TradingDemoProfileUpdate(
        initialBalance="0.50", accountType="standard", leverage=2000, swapFree=True
    )
    try:
        rt.demo.update_profile(profile)
        decision, ack = await rt.open_position_guarded(req)
        assert not decision.allowed
        assert any(reason.startswith("INSUFFICIENT_FREE_MARGIN") for reason in decision.reasons)
        assert ack is None

        rt.demo.update_profile(
            profile.model_copy(
                update={
                    "account_type": "standard_cent",
                    "currency": "USC",
                    "initial_balance": "50.00",
                }
            )
        )
        decision, ack = await rt.open_position_guarded(req)
        assert decision.allowed
        assert ack is not None and ack.status == "confirmed"
    finally:
        await rest.aclose()


@pytest.mark.asyncio
async def test_instant_execution_sends_quote_side_for_open_and_close() -> None:
    from app.domain import InstrumentSpec

    def mock_broker(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "positions": [
                        {
                            "position_id": "12345",
                            "instrument": "XAUUSD",
                            "direction": "buy",
                        }
                    ],
                },
            )
        if request.method == "POST":
            assert json.loads(request.content)["price"] == "2500.20"
        elif request.method == "DELETE":
            assert request.url.params["price"] == "2500.00"
        else:
            raise AssertionError(f"Unexpected {request.method} request")
        return httpx.Response(202, json={"operation_id": "54321"})

    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="test-key",
        private_key=Ed25519PrivateKey.generate(),
        account_id="12345678",
        transport=httpx.MockTransport(mock_broker),
    )
    rest.access_point = "https://ap.exness.com"
    rest._instrument_spec = InstrumentSpec(exec_mode="instant")
    adapter = ExnessRealAdapter(rest)
    adapter.await_async_operations = False
    now = datetime.now(UTC)
    quote = TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal("2500.00"),
        ask=Decimal("2500.20"),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )
    try:
        await adapter.open_position(
            TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2490.00"),
            quote,
            "instant-open",
        )
        await adapter.close_position("12345", None, quote, "instant-close")
    finally:
        await rest.aclose()
