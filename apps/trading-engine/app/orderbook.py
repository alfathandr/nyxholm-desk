"""Zero-config multi-exchange public Level 2 Crypto Order Book (BTCUSD & ETHUSD).

Failover order (zero API keys required):
1. Binance Futures (`binance_futures`)
2. OKX Spot (`okx_spot`)
3. Kraken (`kraken`)
"""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any, Literal

import httpx

from app.config import Settings
from app.domain import ZERO, TickSnapshot, utc_now
from app.instruments import get_instrument_profile, normalize_instrument
from app.schemas.trading import (
    TradingOrderBookLevel,
    TradingOrderBookResponse,
    TradingOrderBookWall,
    TradingOrderBookWhaleWall,
)

logger = logging.getLogger(__name__)

SUPPORTED_ORDERBOOK_INSTRUMENTS = frozenset({"BTCUSD", "ETHUSD"})
_CACHE_TTL_SECONDS = 2.0
_PROVIDER_COOLDOWN_SECONDS = 120.0
_PROVIDER_TIMEOUT_SECONDS = 4.0
_WALL_MULTIPLIER = Decimal("2.5")

_WHALE_BUCKET_SIZE: dict[str, Decimal] = {
    "BTCUSD": Decimal("25"),
    "ETHUSD": Decimal("2.5"),
}
_WHALE_MIN_NOTIONAL_USD: dict[str, Decimal] = {
    "BTCUSD": Decimal("150000"),
    "ETHUSD": Decimal("75000"),
}
_WHALE_STRENGTH_MIN = Decimal("2.0")
_WHALE_MAX_PER_SIDE = 3

_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

_BINANCE_SYMBOLS = {"BTCUSD": "BTCUSDT", "ETHUSD": "ETHUSDT"}
_OKX_SYMBOLS = {"BTCUSD": "BTC-USDT", "ETHUSD": "ETH-USDT"}
_KRAKEN_SYMBOLS = {"BTCUSD": "XBTUSD", "ETHUSD": "ETHUSD"}


def _parse_raw_levels(raw: Any, *, descending: bool) -> list[tuple[Decimal, Decimal]]:
    if not isinstance(raw, list):
        return []
    parsed: list[tuple[Decimal, Decimal]] = []
    for entry in raw:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        try:
            price = Decimal(str(entry[0]))
            size = Decimal(str(entry[1]))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if price > ZERO and size > ZERO:
            parsed.append((price, size))
    parsed.sort(key=lambda item: item[0], reverse=descending)
    return parsed


def _compute_exness_basis(
    mid_price_str: str | None,
    quote: TickSnapshot | None,
    *,
    digits: int,
) -> str | None:
    if not mid_price_str or quote is None:
        return None
    try:
        exchange_mid = Decimal(mid_price_str)
        exness_mid = (quote.bid + quote.ask) / Decimal("2")
        return f"{(exness_mid - exchange_mid):.{digits}f}"
    except (InvalidOperation, ValueError):
        return None


def _build_side_levels(
    raw_levels: list[tuple[Decimal, Decimal]],
    *,
    max_side_total: Decimal,
    price_digits: int,
) -> tuple[list[TradingOrderBookLevel], TradingOrderBookWall | None]:
    if not raw_levels:
        return [], None
    side_total = sum((sz for _, sz in raw_levels), ZERO)
    avg_size = side_total / Decimal(len(raw_levels)) if raw_levels else ZERO
    wall_threshold = avg_size * _WALL_MULTIPLIER

    levels: list[TradingOrderBookLevel] = []
    cum = ZERO
    top_pair = max(raw_levels, key=lambda item: item[1])
    for price, size in raw_levels:
        cum += size
        notional = price * size
        depth_pct = (
            round(float((cum / max_side_total) * Decimal("100")), 1)
            if max_side_total > ZERO
            else 0.0
        )
        is_wall = bool(size > ZERO and avg_size > ZERO and size >= wall_threshold)
        levels.append(
            TradingOrderBookLevel(
                price=f"{price:.{price_digits}f}",
                size=f"{size:.4f}",
                total=f"{cum:.4f}",
                notionalUsd=f"{notional:.2f}",
                depthPct=depth_pct,
                isWall=is_wall,
            )
        )

    top_wall = TradingOrderBookWall(
        price=f"{top_pair[0]:.{price_digits}f}",
        size=f"{top_pair[1]:.4f}",
        notionalUsd=f"{(top_pair[0] * top_pair[1]):.2f}",
    )
    return levels, top_wall


def _detect_whale_walls(
    raw_bids: list[tuple[Decimal, Decimal]],
    raw_asks: list[tuple[Decimal, Decimal]],
    *,
    canonical: str,
    exness_basis: str | None,
    price_digits: int,
) -> list[TradingOrderBookWhaleWall]:
    """Aggregate deep L2 book into disjoint price buckets and surface up to 3 jumbo walls/side."""
    bucket_size = _WHALE_BUCKET_SIZE.get(canonical, Decimal("25"))
    min_notional = _WHALE_MIN_NOTIONAL_USD.get(canonical, Decimal("150000"))
    try:
        basis = Decimal(exness_basis) if exness_basis is not None else ZERO
    except (InvalidOperation, ValueError):
        basis = ZERO

    def _collect_side(
        side: Literal["bid", "ask"],
        levels: list[tuple[Decimal, Decimal]],
    ) -> list[TradingOrderBookWhaleWall]:
        buckets: dict[Decimal, list[Decimal]] = {}
        for price, size in levels:
            if price <= ZERO or size <= ZERO:
                continue
            bucket_low = (price // bucket_size) * bucket_size
            acc = buckets.get(bucket_low)
            if acc is None:
                buckets[bucket_low] = [size, price * size]
            else:
                acc[0] += size
                acc[1] += price * size

        if len(buckets) < 2:
            return []

        total_bucket_size = sum((acc[0] for acc in buckets.values()), ZERO)
        avg_bucket_size = total_bucket_size / Decimal(len(buckets))
        if avg_bucket_size <= ZERO:
            return []

        candidates: list[tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]] = []
        for bucket_low, (total_size, total_notional) in buckets.items():
            if total_size <= ZERO or total_notional < min_notional:
                continue
            strength = total_size / avg_bucket_size
            if strength < _WHALE_STRENGTH_MIN:
                continue
            vwap_price = total_notional / total_size
            bucket_high = bucket_low + bucket_size
            candidates.append(
                (total_notional, vwap_price, bucket_low, bucket_high, total_size, strength)
            )

        candidates.sort(key=lambda item: item[0], reverse=True)
        min_spacing = bucket_size * Decimal("1.5")
        picked: list[tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]] = []
        for cand in candidates:
            if any(abs(cand[1] - p[1]) < min_spacing for p in picked):
                continue
            picked.append(cand)
            if len(picked) >= _WHALE_MAX_PER_SIDE:
                break

        picked.sort(key=lambda item: item[1], reverse=True)
        return [
            TradingOrderBookWhaleWall(
                side=side,
                price=f"{(vwap_price + basis):.{price_digits}f}",
                exchangePrice=f"{vwap_price:.{price_digits}f}",
                zoneLow=f"{(bucket_low + basis):.{price_digits}f}",
                zoneHigh=f"{(bucket_high + basis):.{price_digits}f}",
                size=f"{total_size:.4f}",
                notionalUsd=f"{total_notional:.2f}",
                strengthRatio=round(float(strength), 2),
            )
            for (
                total_notional,
                vwap_price,
                bucket_low,
                bucket_high,
                total_size,
                strength,
            ) in picked
        ]

    asks_walls = _collect_side("ask", raw_asks)
    bids_walls = _collect_side("bid", raw_bids)
    return [*asks_walls, *bids_walls]


def _shift_whale_walls_basis(
    walls: list[TradingOrderBookWhaleWall],
    *,
    old_basis: str | None,
    new_basis: str | None,
    price_digits: int,
) -> list[TradingOrderBookWhaleWall]:
    if not walls:
        return walls
    try:
        old_b = Decimal(old_basis) if old_basis is not None else ZERO
        new_b = Decimal(new_basis) if new_basis is not None else ZERO
    except (InvalidOperation, ValueError):
        return walls
    delta = new_b - old_b
    if delta == ZERO:
        return walls
    return [
        w.model_copy(
            update={
                "price": f"{(Decimal(w.price) + delta):.{price_digits}f}",
                "zone_low": f"{(Decimal(w.zone_low) + delta):.{price_digits}f}",
                "zone_high": f"{(Decimal(w.zone_high) + delta):.{price_digits}f}",
            }
        )
        for w in walls
    ]


def summary_for_ai(resp: TradingOrderBookResponse) -> dict[str, Any]:
    """Compact Level 2 order book summary for AI Autopilot context."""

    def _top_walls(levels: list[TradingOrderBookLevel]) -> list[dict[str, str]]:
        ranked = sorted(levels, key=lambda lv: Decimal(lv.size), reverse=True)[:3]
        return [
            {
                "price": lv.price,
                "size": lv.size,
                "notionalUsd": lv.notional_usd,
            }
            for lv in ranked
        ]

    return {
        "source": resp.source,
        "midPrice": resp.mid_price,
        "exnessBasis": resp.exness_basis,
        "imbalancePct": resp.imbalance_pct,
        "bidVolumeTotal": resp.bid_volume_total,
        "askVolumeTotal": resp.ask_volume_total,
        "topBidWalls": _top_walls(resp.bids),
        "topAskWalls": _top_walls(resp.asks),
        "whaleWalls": [
            {
                "side": w.side,
                "price": w.price,
                "exchangePrice": w.exchange_price,
                "size": w.size,
                "notionalUsd": w.notional_usd,
                "strengthRatio": w.strength_ratio,
            }
            for w in resp.whale_walls
        ],
    }


class CryptoOrderBookClient:
    """Multi-exchange public Level 2 order book client with short cache and provider cooldowns."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        cache_ttl_seconds: float = _CACHE_TTL_SECONDS,
        cooldown_seconds: float = _PROVIDER_COOLDOWN_SECONDS,
    ) -> None:
        self._proxy = settings.egress_proxy_url or None
        self._transport = transport
        self._cache_ttl = cache_ttl_seconds
        self._cooldown_seconds = cooldown_seconds
        self._lock = asyncio.Lock()
        self._cache: dict[tuple[str, int], tuple[float, TradingOrderBookResponse]] = {}
        self._cooldowns: dict[str, float] = {}
        self._http: httpx.AsyncClient | None = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            client_kwargs: dict[str, Any] = {
                "proxy": self._proxy,
                "trust_env": False,
                "timeout": _PROVIDER_TIMEOUT_SECONDS,
                "headers": _HTTP_HEADERS,
                "follow_redirects": True,
                "limits": httpx.Limits(
                    max_connections=16,
                    max_keepalive_connections=8,
                    keepalive_expiry=60.0,
                ),
            }
            if self._transport is not None:
                client_kwargs["transport"] = self._transport
            self._http = httpx.AsyncClient(**client_kwargs)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()

    def _is_in_cooldown(self, provider: str, now_mono: float) -> bool:
        return now_mono < self._cooldowns.get(provider, 0.0)

    def _mark_cooldown(self, provider: str, reason: str) -> None:
        self._cooldowns[provider] = monotonic() + self._cooldown_seconds
        logger.warning(
            "Order book provider %s placed on %.0fs cooldown (%s)",
            provider,
            self._cooldown_seconds,
            reason,
        )

    async def fetch(
        self,
        instrument: str,
        *,
        depth: int = 20,
        quote: TickSnapshot | None = None,
    ) -> TradingOrderBookResponse:
        canonical = normalize_instrument(instrument)
        clamped_depth = max(5, min(50, int(depth)))
        now_iso = utc_now().isoformat()

        if canonical not in SUPPORTED_ORDERBOOK_INSTRUMENTS:
            return TradingOrderBookResponse(
                supported=False,
                instrument=canonical,
                timestamp=now_iso,
            )

        profile = get_instrument_profile(canonical)
        digits = profile.point_digits
        cache_key = (canonical, clamped_depth)

        async with self._lock:
            now_mono = monotonic()
            cached = self._cache.get(cache_key)
            if cached is not None and now_mono < cached[0]:
                cached_resp = cached[1]
                basis = _compute_exness_basis(cached_resp.mid_price, quote, digits=digits)
                if basis != cached_resp.exness_basis:
                    shifted_walls = _shift_whale_walls_basis(
                        cached_resp.whale_walls,
                        old_basis=cached_resp.exness_basis,
                        new_basis=basis,
                        price_digits=digits,
                    )
                    return cached_resp.model_copy(
                        update={"exness_basis": basis, "whale_walls": shifted_walls}
                    )
                return cached_resp

            providers = (
                ("binance_futures", _BINANCE_SYMBOLS[canonical], self._fetch_binance),
                ("okx_spot", _OKX_SYMBOLS[canonical], self._fetch_okx),
                ("kraken", _KRAKEN_SYMBOLS[canonical], self._fetch_kraken),
            )

            client = self._client()
            for source, source_symbol, fetcher in providers:
                if self._is_in_cooldown(source, monotonic()):
                    continue
                try:
                    raw_bids, raw_asks = await fetcher(client, source_symbol)
                except httpx.HTTPStatusError as exc:
                    self._mark_cooldown(source, f"HTTP {exc.response.status_code}")
                    continue
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    self._mark_cooldown(source, type(exc).__name__)
                    continue

                bids_sliced = raw_bids[:clamped_depth]
                asks_sliced = raw_asks[:clamped_depth]
                if not bids_sliced or not asks_sliced:
                    self._mark_cooldown(source, "empty_book")
                    continue

                resp = self._assemble_response(
                    canonical=canonical,
                    source=source,
                    source_symbol=source_symbol,
                    raw_bids=bids_sliced,
                    raw_asks=asks_sliced,
                    full_bids=raw_bids,
                    full_asks=raw_asks,
                    quote=quote,
                    price_digits=digits,
                    timestamp=utc_now().isoformat(),
                )
                self._cache[cache_key] = (monotonic() + self._cache_ttl, resp)
                return resp

            return TradingOrderBookResponse(
                supported=True,
                instrument=canonical,
                timestamp=utc_now().isoformat(),
                error="orderbook_unavailable",
            )

    def _assemble_response(
        self,
        *,
        canonical: str,
        source: str,
        source_symbol: str,
        raw_bids: list[tuple[Decimal, Decimal]],
        raw_asks: list[tuple[Decimal, Decimal]],
        full_bids: list[tuple[Decimal, Decimal]] | None = None,
        full_asks: list[tuple[Decimal, Decimal]] | None = None,
        quote: TickSnapshot | None,
        price_digits: int,
        timestamp: str,
    ) -> TradingOrderBookResponse:
        bid_total = sum((sz for _, sz in raw_bids), ZERO)
        ask_total = sum((sz for _, sz in raw_asks), ZERO)
        max_side_total = max(bid_total, ask_total)

        bids, top_bid_wall = _build_side_levels(
            raw_bids, max_side_total=max_side_total, price_digits=price_digits
        )
        asks, top_ask_wall = _build_side_levels(
            raw_asks, max_side_total=max_side_total, price_digits=price_digits
        )

        best_bid = raw_bids[0][0]
        best_ask = raw_asks[0][0]
        mid_price = (best_bid + best_ask) / Decimal("2")
        spread = best_ask - best_bid
        mid_price_str = f"{mid_price:.{price_digits}f}"
        spread_str = f"{spread:.{price_digits}f}"
        exness_basis = _compute_exness_basis(mid_price_str, quote, digits=price_digits)

        whale_walls = _detect_whale_walls(
            full_bids if full_bids is not None else raw_bids,
            full_asks if full_asks is not None else raw_asks,
            canonical=canonical,
            exness_basis=exness_basis,
            price_digits=price_digits,
        )

        total_vol = bid_total + ask_total
        imbalance_pct = (
            round(float(((bid_total - ask_total) / total_vol) * Decimal("100")), 1)
            if total_vol > ZERO
            else 0.0
        )

        return TradingOrderBookResponse(
            supported=True,
            instrument=canonical,
            source=source,
            sourceSymbol=source_symbol,
            timestamp=timestamp,
            midPrice=mid_price_str,
            spread=spread_str,
            exnessBasis=exness_basis,
            bidVolumeTotal=f"{bid_total:.4f}",
            askVolumeTotal=f"{ask_total:.4f}",
            imbalancePct=imbalance_pct,
            topBidWall=top_bid_wall,
            topAskWall=top_ask_wall,
            whaleWalls=whale_walls,
            bids=bids,
            asks=asks,
            error=None,
        )

    async def _fetch_binance(
        self, client: httpx.AsyncClient, symbol: str
    ) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
        url = f"https://fapi.binance.com/fapi/v1/depth?symbol={symbol}&limit=500"
        response = await client.get(url)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid Binance order book payload")
        return (
            _parse_raw_levels(payload.get("bids"), descending=True),
            _parse_raw_levels(payload.get("asks"), descending=False),
        )

    async def _fetch_okx(
        self, client: httpx.AsyncClient, symbol: str
    ) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
        url = f"https://www.okx.com/api/v5/market/books?instId={symbol}&sz=400"
        response = await client.get(url)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid OKX order book payload")
        data = payload.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise ValueError("Missing OKX order book data")
        book = data[0]
        return (
            _parse_raw_levels(book.get("bids"), descending=True),
            _parse_raw_levels(book.get("asks"), descending=False),
        )

    async def _fetch_kraken(
        self, client: httpx.AsyncClient, symbol: str
    ) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
        url = f"https://api.kraken.com/0/public/Depth?pair={symbol}&count=500"
        response = await client.get(url)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid Kraken order book payload")
        if payload.get("error"):
            raise ValueError(f"Kraken error: {payload['error']}")
        result = payload.get("result")
        if not isinstance(result, dict) or not result:
            raise ValueError("Missing Kraken order book result")
        first_book = next(iter(result.values()))
        if not isinstance(first_book, dict):
            raise ValueError("Invalid Kraken book entry")
        return (
            _parse_raw_levels(first_book.get("bids"), descending=True),
            _parse_raw_levels(first_book.get("asks"), descending=False),
        )
