"""Official Exness Trading API REST & Dual WebSocket client + ExnessRealAdapter.

Implements:
- 2-step host discovery (GET {EXN_DISCOVERY_BASE_URL}/v1/trading/access-point?account_id=...)
- Ed25519 request signing (EXN-* headers) for REST and WebSocket handshakes
- Dynamic startup rate-limit ingestion via GET /v1/configuration/accounts/{id}/limits
- Dynamic XAU/USD instrument resolution (XAUUSD / XAUUSDm / XAUUSDc)
- Async 202 Accepted trading operations with operation_id / client_request_id correlation
- Dual WebSocket streams (/ws/ticks and /ws/events) with exponential backoff reconnect
- Native HTTPS_PROXY / HTTP_PROXY support for Option A gateway allowlisted CONNECT proxy
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit

import httpx
import websockets
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.asyncio.client import ClientConnection

from app.config import Settings
from app.domain import (
    HUNDRED,
    ZERO,
    InstrumentSpec,
    TickSnapshot,
    fmt_lot,
    fmt_money,
    fmt_price,
    parse_decimal,
    utc_now,
    validate_resource_id,
)
from app.exness.errors import (
    AUTH_ERROR_CODES,
    RATE_LIMIT_ERROR_CODES,
    ExnessAuthError,
    ExnessError,
    ExnessRateLimitError,
    ExnessTradingRuleError,
)
from app.exness.rate_limit import ExnessRateLimiter
from app.exness.requote import (
    REQUOTE_REASON_CODE,
    close_retry_deviations,
    is_requote_ack,
    is_requote_error,
    is_requote_execution_symbol,
)
from app.exness.signing import build_signed_headers, load_ed25519_private_key
from app.instruments import (
    get_instrument_profile,
    is_supported_instrument,
    normalize_instrument,
)
from app.ledger.pairing import CloseHint, annotate_history
from app.schemas.trading import (
    CENT_ACCOUNT_CURRENCIES,
    Timeframe,
    TradingAccount,
    TradingAccountType,
    TradingCandle,
    TradingCandlesResponse,
    TradingHistoryItem,
    TradingHistoryResponse,
    TradingMode,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingOperationAck,
    TradingOrder,
    TradingOrderHistoryItem,
    TradingOrdersHistoryResponse,
    TradingPlaceOrderRequest,
    TradingPosition,
)
from app.timeutil import wib_date_str, wib_day_start

if TYPE_CHECKING:
    from app.ledger.store import TradingStore

logger = logging.getLogger("nyxholm.trading.exness")

# Ticks WebSocket liveness. Exness pushes a tick only when the price changes, so a quiet symbol
# is normal; a connection that delivers NO frame at all for this long is treated as dead and
# reconnected (the TCP socket can stay open while the gateway stopped publishing).
TICKS_IDLE_RECONNECT_SECONDS = 45.0
# A connection that silently stops passing data is noticed within 8 seconds.
TICKS_PING_INTERVAL_SECONDS = 4.0
TICKS_PING_TIMEOUT_SECONDS = 4.0
TICKS_CLOSE_TIMEOUT_SECONDS = 1.0  # a dead connection never answers the closing handshake
TICKS_RECONNECT_BACKOFF_MIN = 0.5
TICKS_RECONNECT_BACKOFF_MAX = 5.0

# ``account_state_event`` (every 2 s) keeps the cached money fresh but says nothing about positions
# and orders. The full snapshot is read again after this long even when no event was seen.
SNAPSHOT_MAX_AGE_SECONDS = 30.0
# Deal history kept for the app, unless GET /limits allows less.
HISTORY_DAYS = 7
# Deals this close to the newest known one are read again, so none that arrived late is missed.
DEAL_OVERLAP = timedelta(minutes=10)

# OrderReason of Exness -> kind of the closing deal in this app.
CLOSE_REASONS = {"sl": "sl", "tp": "tp", "so": "stop_out"}

USER_AGENT = "NyxholmTradingEngine/0.1"
_ACCOUNT_TYPES: dict[str, TradingAccountType] = {
    "standard": "standard",
    "standardcent": "standard_cent",
    "pro": "pro",
    "rawspread": "raw_spread",
    "zero": "zero",
}
_ACCOUNT_TYPE_BY_SUFFIX: dict[str, TradingAccountType] = {
    "m": "standard",
    "c": "standard_cent",
    "r": "raw_spread",
    "z": "zero",
}


def _history_deals(page: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Read official event envelopes and legacy flat deal responses."""
    for item in page.get("items") or page.get("deals") or []:
        deal = item.get("deal")
        if isinstance(deal, dict):
            yield {**deal, "event_time": item.get("event_time") or deal.get("create_time")}
        else:
            yield item


def _first(raw: Any) -> dict[str, Any]:
    return raw[0] if isinstance(raw, list) and raw and isinstance(raw[0], dict) else {}


def main_order(orders: Any) -> dict[str, Any]:
    """The order a transaction is about. Its related SLTP order may be listed next to it."""
    rows = [o for o in orders if isinstance(o, dict)] if isinstance(orders, list) else []
    return next((o for o in rows if o.get("order_type") != "sltp"), _first(rows))


def _ack_message(ack: Mapping[str, Any]) -> str | None:
    """Docs: a rejected or failed operation carries ``error_message``."""
    text = ack.get("message") or ack.get("error_message")
    return str(text) if text else None


def _normalize_op_status(raw: Any) -> str:
    """Map Exness synchronous/WS operation statuses to OperationStatusLiteral."""
    st = str(raw or "accepted").strip().lower()
    if st in ("success", "completed", "confirmed"):
        return "confirmed"
    if st in ("rejected", "cancelled", "requote"):
        return "rejected"
    if st == "failed":
        return "failed"
    return "accepted"


def _deal_money(deal: dict[str, Any], account_currency: str) -> tuple[Decimal, Decimal, Decimal]:
    profit = deal.get("profit")
    deal_currency = deal.get("profit_currency")
    if isinstance(profit, dict):
        deal_currency = profit.get("currency")
        profit = profit.get("amount")
    if deal_currency and account_currency and str(deal_currency).upper() != account_currency:
        raise ValueError("Exness deal profit currency differs from account currency")
    return (
        parse_decimal(profit or "0", name="deal.profit"),
        abs(parse_decimal(deal.get("commission") or "0", name="deal.commission")),
        parse_decimal(deal.get("swap") or "0", name="deal.swap"),
    )


def _parse_timestamp(ts: str | int | float | None) -> datetime:
    if ts is None or ts == "":
        return utc_now()
    if isinstance(ts, (int, float)):
        val = float(ts)
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=UTC)
    text = str(ts).strip()
    if not text:
        return utc_now()
    try:
        val = float(text)
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=UTC)
    except ValueError:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def _extract_tick_entries(msg: Any) -> list[dict[str, Any]]:
    """Extract normalized tick dicts containing bid & ask from flat or wrapped WS frames."""
    if not isinstance(msg, dict):
        return []
    if "bid" in msg and "ask" in msg:
        return [msg]

    parent_inst = msg.get("instrument") or msg.get("symbol")
    parent_ts = msg.get("timestamp") or msg.get("time") or msg.get("ts")

    def _enrich(entry: dict[str, Any]) -> dict[str, Any]:
        need_inst = parent_inst and "instrument" not in entry and "symbol" not in entry
        need_ts = (
            parent_ts and "timestamp" not in entry and "time" not in entry and "ts" not in entry
        )
        if not (need_inst or need_ts):
            return entry
        merged = dict(entry)
        if need_inst:
            merged["instrument"] = parent_inst
        if need_ts:
            merged["timestamp"] = parent_ts
        return merged

    out: list[dict[str, Any]] = []
    for key in ("tick", "ticks", "data", "payload"):
        val = msg.get(key)
        if isinstance(val, dict):
            if "bid" in val and "ask" in val:
                out.append(_enrich(val))
            else:
                out.extend(_enrich(e) for e in _extract_tick_entries(val))
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict) and "bid" in item and "ask" in item:
                    out.append(_enrich(item))
    return out


def _ws_proxy_url(url: str) -> str:
    """``websockets`` sends the user and password of a proxy address without decoding them.

    The engine token of an account holds a ``:``, which arrived at the gateway as ``%3A`` and
    was refused with 407, so no tick ever streamed. httpx decodes, hence REST kept working.
    """
    parts = urlsplit(url)
    userinfo, at, host = parts.netloc.rpartition("@")
    return urlunsplit(parts._replace(netloc=f"{unquote(userinfo)}{at}{host}"))


class _ExnessClientConnection(ClientConnection):
    """Accepts server-advertised Sec-WebSocket-Protocol headers cleanly.

    Exness WebSocket gateways return a ``Sec-WebSocket-Protocol`` response header
    even when the client does not restrict subprotocols; ``websockets`` >= 14
    raises ``NegotiationError('no subprotocols supported')`` unless accepted.
    """

    def __init__(self, protocol: Any, *args: Any, **kwargs: Any) -> None:
        def _accept_subprotocol(headers: Any) -> Any:
            vals = headers.get_all("Sec-WebSocket-Protocol")
            if not vals:
                return None
            return vals[0].split(",")[0].strip() or None

        protocol.process_subprotocol = _accept_subprotocol
        super().__init__(protocol, *args, **kwargs)


def detect_account_type(
    settings: Mapping[str, Any] | None,
    hint: str = "",
    currency: str = "",
    symbol: str = "",
) -> TradingAccountType:
    """Detect the Exness account type.

    Order: explicit broker settings fields, the owner's hint, cent currency (USC/EUC/...),
    then the broker symbol suffix (c=cent, m=standard, r=raw spread, z=zero).
    """
    src = settings or {}
    for value in (
        src.get("account_type"),
        src.get("accountType"),
        src.get("type"),
        src.get("tariff"),
        src.get("group"),
        src.get("account_group"),
        hint,
    ):
        key = "".join(c for c in str(value or "").lower() if c.isalnum())
        if key in _ACCOUNT_TYPES:
            return _ACCOUNT_TYPES[key]
    if (currency or "").strip().upper() in CENT_ACCOUNT_CURRENCIES:
        return "standard_cent"
    raw = (symbol or "").strip().upper()
    if raw:
        canonical = normalize_instrument(raw)
        suffix = raw.removeprefix(canonical).lstrip("._-").lower()
        return _ACCOUNT_TYPE_BY_SUFFIX.get(suffix, "unknown")
    return "unknown"


def pick_broker_symbol(preferred: str, available: list[str]) -> str | None:
    """Pick the account's broker symbol for ``preferred`` (exact, suffix candidates, prefix)."""
    if preferred in available:
        return preferred
    profile = get_instrument_profile(preferred)
    for cand in profile.broker_candidates():
        if cand in available:
            return cand
    prefix = profile.symbol.upper()
    for sym in available:
        if sym.upper().startswith(prefix) and normalize_instrument(sym) == profile.symbol:
            return sym
    return None


def infer_execution_mode(broker_value: Any, account_type: str, symbol: str) -> str:
    """Broker field wins; otherwise Pro non-crypto = instant, everything else = market."""
    raw = str(broker_value or "").strip().lower()
    if raw:
        if "instant" in raw or "request" in raw:
            return "instant"
        if "market" in raw or "exchange" in raw:
            return "market"
    return "instant" if is_requote_execution_symbol(account_type, symbol) else "market"


def _opt_positive_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool) or not str(raw).strip():
        return None
    try:
        val = parse_decimal(str(raw))
    except ValueError:
        return None
    return val if val >= ZERO else None


def _to_ws_url(http_base_url: str, path: str) -> str:
    parts = urlsplit(http_base_url)
    scheme = "wss" if parts.scheme == "https" else "ws"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def _parse_leverage_int(raw: str | int | None) -> int:
    if isinstance(raw, int):
        return max(2, raw)
    text = str(raw or "1:200").strip()
    if ":" in text:
        text = text.split(":")[-1]
    try:
        return max(2, int(text))
    except ValueError:
        return 200


def commission_roundtrip_from_settings(raw: Any) -> Decimal | None:
    """Round-trip commission per lot from ``commission_settings`` (official schema
    CommissionSettings: ``commission_type`` + ``commission_value`` Money).

    ``per_lot_per_side`` is charged on open and on close (x2), ``per_lot_per_trade`` once per
    trade. ``per_million_usd`` depends on notional and ``undefined`` has no rule in the docs,
    so both return None (the caller keeps its own fallback; never guessed).
    """
    if not isinstance(raw, Mapping):
        return None
    ctype = str(raw.get("commission_type") or "").strip().lower()
    value = raw.get("commission_value")
    amount = value.get("amount") if isinstance(value, Mapping) else value
    parsed = _opt_positive_decimal(amount)
    if parsed is None:
        return None
    if ctype == "per_lot_per_side":
        return parsed * 2
    if ctype == "per_lot_per_trade":
        return parsed
    return None


def quantize_request_price(value: str | None, point_digits: int) -> str | None:
    """Price for a request field: at most ``point_digits`` fractional digits.

    Official docs (InstrumentConditionResponse.point_digits / InstrumentPriceString): request
    ``price`` / ``stop_loss_price`` / ``take_profit_price`` must not use more fractional
    digits than ``point_digits``. The adapter rounds with ``fmt_price(.., point_digits)``
    (ROUND_HALF_UP) so a request is never rejected for precision.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    dec = parse_decimal(text, name="price")
    if dec <= ZERO:
        raise ValueError(f"REQUEST_INVALID_PRICE:{text}")
    return fmt_price(dec, point_digits)


class ExnessRestClient:
    """Async REST client for Exness Public Trader API with Ed25519 signing & proxy support."""

    def __init__(
        self,
        *,
        discovery_base_url: str,
        api_key: str,
        private_key: Ed25519PrivateKey,
        account_id: str,
        proxy_url: str = "",
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limiter: ExnessRateLimiter | None = None,
    ) -> None:
        self.discovery_base_url = discovery_base_url.rstrip("/")
        self.api_key = api_key
        self.private_key = private_key
        self.account_id = validate_resource_id(str(account_id), name="account_id")
        self.proxy_url = proxy_url.strip()
        self.access_point: str | None = None
        self.rate_limiter = rate_limiter or ExnessRateLimiter()
        self._instrument_spec: InstrumentSpec = InstrumentSpec()
        self._account_settings: dict[str, Any] = {}
        # Owner-declared account type (gateway registry / EXN_ACCOUNT_TYPE); detection fallback
        self.account_type_hint: str = ""

        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_seconds),
            "headers": {"User-Agent": USER_AGENT},
            "limits": httpx.Limits(
                max_connections=32,
                max_keepalive_connections=16,
                keepalive_expiry=60.0,
            ),
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        elif self.proxy_url:
            client_kwargs["proxy"] = self.proxy_url

        self._http = httpx.AsyncClient(**client_kwargs)
        # Idempotency keys of the last mutating requests that left this process.
        self.sent_keys: deque[str] = deque(maxlen=256)

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def instrument_spec(self) -> InstrumentSpec:
        """The active spec, with ``contract_size`` in USD (the broker states it in units)."""
        return self._instrument_spec.in_usd()

    def _raise_api_error(self, resp: httpx.Response) -> None:
        status = resp.status_code
        retry_after = None
        if ra := resp.headers.get("Retry-After"):
            try:
                retry_after = float(ra)
            except ValueError:
                retry_after = None

        code: int | None = None
        err_msg: str | None = None
        try:
            body = resp.json()
            if isinstance(body, dict):
                raw_code = body.get("code")
                code = int(raw_code) if raw_code is not None else None
                err_msg = str(body.get("error_message") or "") or None
        except Exception:
            body, err_msg = None, None
        if retry_after is None and isinstance(body, dict):
            try:
                retry_after = float(body["retry_after"])
            except (KeyError, TypeError, ValueError):
                retry_after = None

        detail = f"Exness API HTTP {status}"
        if code is not None or err_msg:
            detail = f"{detail} ({code}: {err_msg})"

        if status in (401, 403) and (code in AUTH_ERROR_CODES or code is None):
            raise ExnessAuthError(detail, http_status=status, code=code, error_message=err_msg)
        if status == 429 or code in RATE_LIMIT_ERROR_CODES:
            raise ExnessRateLimitError(
                detail,
                http_status=status,
                code=code,
                error_message=err_msg,
                retry_after=retry_after,
            )
        if status in (409, 422):
            raise ExnessTradingRuleError(
                detail, http_status=status, code=code, error_message=err_msg
            )
        raise ExnessError(detail, http_status=status, code=code, error_message=err_msg)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        api_operation_id: str,
        query: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str = "",
        use_discovery_host: bool = False,
    ) -> dict[str, Any]:
        if not use_discovery_host:
            await self.rate_limiter.acquire(api_operation_id)

        base = self.discovery_base_url if use_discovery_host else (self.access_point or "")
        if not base:
            raise ExnessError("Access point not discovered yet; call discover_access_point() first")

        path_with_query = path
        if query:
            clean_query = [(k, str(v)) for k, v in query.items() if v is not None]
            if clean_query:
                path_with_query = f"{path}?{urlencode(clean_query)}"

        body_bytes = b""
        extra_headers: dict[str, str] = {}
        if json_body is not None:
            body_bytes = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
            extra_headers["Content-Type"] = "application/json"

        verb = method.upper()
        idem = idempotency_key
        if verb in ("POST", "PUT", "PATCH", "DELETE") and not idem:
            idem = str(uuid.uuid4())
        elif verb == "GET":
            idem = ""

        signed = build_signed_headers(
            api_key=self.api_key,
            private_key=self.private_key,
            method=verb,
            path_with_query=path_with_query,
            body=body_bytes,
            idempotency_key=idem,
        )
        headers = {**signed, **extra_headers}
        url = f"{base}{path_with_query}"

        if verb != "GET":
            self.sent_keys.append(idem)
        resp = await self._http.request(verb, url, content=body_bytes, headers=headers)
        if resp.status_code >= 400:
            self._raise_api_error(resp)
        if not resp.content:
            return {}
        data = resp.json()
        return data if isinstance(data, dict) else {"items": data}

    async def discover_access_point(self) -> str:
        """Step 1: Resolve account-specific Access Point from Discovery Gateway."""
        data = await self._request(
            "GET",
            "/v1/trading/access-point",
            api_operation_id="getAccessPoint",
            query={"account_id": self.account_id},
            use_discovery_host=True,
        )
        ap = str(data.get("access_point") or "").rstrip("/")
        if not ap.startswith(("https://", "http://")):
            raise ExnessError(f"Invalid access_point returned by discovery: {ap!r}")
        self.access_point = ap
        return ap

    async def fetch_limits(self) -> dict[str, Any]:
        """Step 2: Fetch dynamic REST/WS limits and configure local rate accounting."""
        data = await self._request(
            "GET",
            f"/v1/configuration/accounts/{self.account_id}/limits",
            api_operation_id="getLimits",
        )
        self.rate_limiter.configure_from_response(data)
        return data

    async def get_account_details(self) -> dict[str, Any]:
        data = await self._request(
            "GET",
            f"/v1/configuration/accounts/{self.account_id}/account",
            api_operation_id="getAccountDetails",
        )
        raw_settings = data.get("settings")
        settings = dict(raw_settings) if isinstance(raw_settings, dict) else dict(data)
        for key in (
            "account_type", "accountType", "type", "tariff", "group", "account_group", "currency"
        ):
            if key not in settings and isinstance(data, dict) and data.get(key) is not None:
                settings[key] = data[key]
        self._account_settings = settings
        return data

    async def list_instruments(self) -> list[str]:
        data = await self._request(
            "GET",
            f"/v1/configuration/accounts/{self.account_id}/instruments",
            api_operation_id="getAvailableInstrumentList",
        )
        raw = data.get("instruments") or data.get("items") or []
        names: list[str] = []
        for item in raw:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict) and item.get("instrument"):
                names.append(str(item["instrument"]))
        return names

    async def resolve_instrument(self, preferred: str = "XAUUSD") -> str:
        """Detect account-specific broker symbol (e.g. XAUUSDm, BTCUSDm, EURUSDm)."""
        available = await self.list_instruments()
        symbol = pick_broker_symbol(preferred, available)
        if symbol is not None:
            return symbol
        profile = get_instrument_profile(preferred)
        raise ExnessError(
            f"No {profile.display_name} instrument found for account {self.account_id}",
            http_status=404,
            code=4000,
            error_message="MARKET_INSTRUMENT_NOT_FOUND",
        )

    def detected_account_type(self, symbol: str = "") -> TradingAccountType:
        currency = str(self._account_settings.get("currency") or "").strip().upper()
        return detect_account_type(
            self._account_settings,
            self.account_type_hint,
            currency,
            symbol or self._instrument_spec.instrument,
        )

    async def fetch_instrument_conditions(
        self, instrument: str
    ) -> tuple[InstrumentSpec, dict[str, Any]]:
        """Read one symbol's live trading conditions without changing the active spec."""
        safe_inst = validate_resource_id(instrument, name="instrument")
        profile = get_instrument_profile(safe_inst)
        data = await self._request(
            "GET",
            f"/v1/configuration/accounts/{self.account_id}/instruments/{safe_inst}/conditions",
            api_operation_id="getInstrumentCondition",
        )
        symbol = str(data.get("instrument") or safe_inst)
        digits = int(data.get("point_digits", data.get("digits", profile.point_digits)))
        commission_rt: Decimal | None = None
        for key in ("commission_round_trip", "commission_roundtrip"):
            commission_rt = _opt_positive_decimal(data.get(key))
            if commission_rt is not None:
                break
        if commission_rt is None:
            for key in ("commission_per_lot", "commission", "commission_per_side"):
                side = _opt_positive_decimal(data.get(key))
                if side is not None:
                    commission_rt = side * 2
                    break
        if commission_rt is None:
            commission_rt = commission_roundtrip_from_settings(data.get("commission_settings"))
        spec = InstrumentSpec(
            instrument=symbol,
            point_digits=digits,
            contract_size=parse_decimal(
                data.get("contract_size") or str(profile.lot_size), name="contract_size"
            ),
            volume_min=max(
                parse_decimal(
                    data.get("volume_min") or str(profile.volume_min), name="volume_min"
                ),
                profile.volume_min,
            ),
            volume_max=parse_decimal(
                data.get("volume_max") or str(profile.volume_max), name="volume_max"
            ),
            volume_step=parse_decimal(
                data.get("volume_step") or str(profile.volume_step), name="volume_step"
            ),
            calc_mode=str(data.get("calc_mode") or "cfd_leverage"),
            trade_mode=str(data.get("trade_mode") or "enabled"),
            exec_mode=infer_execution_mode(
                data.get("exec_mode") or data.get("execution_mode") or data.get("execution"),
                self.detected_account_type(symbol),
                symbol,
            ),
            tick_size=_opt_positive_decimal(data.get("tick_size")),
            tick_value=_opt_positive_decimal(data.get("tick_value")),
            commission_roundtrip=commission_rt,
            # Docs (InstrumentConditionResponse) name the profit side ``quote_currency``.
            profit_currency=str(
                data.get("profit_currency")
                or data.get("currency_profit")
                or data.get("quote_currency")
                or ""
            ).strip().upper(),
        )
        return spec, data

    async def get_instrument_conditions(self, instrument: str) -> InstrumentSpec:
        spec, _ = await self.fetch_instrument_conditions(instrument)
        self._instrument_spec = spec
        return spec

    async def bootstrap(self, preferred_instrument: str = "XAUUSD") -> InstrumentSpec:
        """Full official startup sequence: discovery -> limits -> account -> symbol -> spec."""
        await self.discover_access_point()
        await self.fetch_limits()
        await self.get_account_details()
        symbol = await self.resolve_instrument(preferred_instrument)
        return await self.get_instrument_conditions(symbol)

    async def get_trading_state_snapshot(self) -> dict[str, Any]:
        return await self._request(
            "GET",
            f"/v1/trading/accounts/{self.account_id}/snapshot",
            api_operation_id="getTradingStateSnapshot",
        )

    async def get_candles(
        self,
        instrument: str,
        timeframe: Timeframe,
        *,
        from_ts: datetime,
        to_ts: datetime | None = None,
        count: int | None = None,
        price_type: str = "bid",
    ) -> list[dict[str, Any]]:
        max_candles = self.rate_limiter.get_operation_constant(
            "getCandleHistory", "max_candles_per_request"
        )
        effective_count = count
        if effective_count is not None and max_candles is not None:
            effective_count = min(effective_count, int(max_candles))

        query: dict[str, Any] = {
            "instrument": validate_resource_id(instrument, name="instrument"),
            "timeframe": timeframe,
            "price_type": price_type,
            "from": from_ts.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }
        if to_ts is not None:
            query["to"] = to_ts.astimezone(UTC).isoformat().replace("+00:00", "Z")
        elif effective_count is not None:
            query["count"] = effective_count

        data = await self._request(
            "GET",
            f"/v1/market-data/accounts/{self.account_id}/candles",
            api_operation_id="getCandleHistory",
            query=query,
        )
        candles = data.get("candles") if "candles" in data else data.get("items")
        return candles if isinstance(candles, list) else []

    def history_window(self, api_operation_id: str) -> timedelta:
        """How far back one request may start. Docs: ``history_range_days`` limits the length of
        the range and ``history_age_days`` its start. The minute covers the request itself."""
        days = [HISTORY_DAYS]
        for key in ("history_range_days", "history_age_days"):
            allowed = self.rate_limiter.get_operation_constant(api_operation_id, key)
            if allowed is not None:
                days.append(int(allowed))
        return timedelta(days=min(days)) - timedelta(minutes=1)

    async def get_deals_history(
        self,
        *,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        cursor: str | None = None,
        limit: int = 50,
        instrument: str | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {"limit": max(1, min(limit, 200))}
        if cursor:
            query["cursor"] = cursor
        else:
            start = from_ts or (utc_now() - self.history_window("getDealsHistory"))
            query["from"] = start.astimezone(UTC).isoformat().replace("+00:00", "Z")
            if to_ts is not None:
                query["to"] = to_ts.astimezone(UTC).isoformat().replace("+00:00", "Z")
            if instrument:
                query["instrument"] = validate_resource_id(instrument, name="instrument")
        return await self._request(
            "GET",
            f"/v1/history/accounts/{self.account_id}/deals",
            api_operation_id="getDealsHistory",
            query=query,
        )

    async def get_orders_history(
        self,
        *,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        cursor: str | None = None,
        limit: int = 50,
        instrument: str | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {"limit": max(1, min(limit, 200))}
        if cursor:
            query["cursor"] = cursor
        else:
            start = from_ts or (utc_now() - self.history_window("getOrdersHistory"))
            query["from"] = start.astimezone(UTC).isoformat().replace("+00:00", "Z")
            if to_ts is not None:
                query["to"] = to_ts.astimezone(UTC).isoformat().replace("+00:00", "Z")
            if instrument:
                query["instrument"] = validate_resource_id(instrument, name="instrument")
        return await self._request(
            "GET",
            f"/v1/history/accounts/{self.account_id}/orders",
            api_operation_id="getOrdersHistory",
            query=query,
        )

    async def open_position(
        self,
        *,
        instrument: str,
        side: str,
        volume: str,
        price: str | None = None,
        stop_loss_price: str | None = None,
        take_profit_price: str | None = None,
        deviation: int | None = None,
        comment: str | None = None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "instrument": validate_resource_id(instrument, name="instrument"),
            "side": side,
            "volume": volume,
        }
        if price is not None:
            payload["price"] = price
        if stop_loss_price is not None:
            payload["stop_loss_price"] = stop_loss_price
        if take_profit_price is not None:
            payload["take_profit_price"] = take_profit_price
        if deviation is not None:
            payload["deviation"] = str(deviation)
        if comment:
            payload["comment"] = comment
        return await self._request(
            "POST",
            f"/v1/trading/accounts/{self.account_id}/positions",
            api_operation_id="openPosition",
            json_body=payload,
            idempotency_key=idempotency_key,
        )

    async def close_position(
        self,
        position_id: str,
        *,
        volume: str | None = None,
        price: str | None = None,
        deviation: int | None = None,
        close_by_position_id: str | None = None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        safe_pid = validate_resource_id(position_id, name="position_id")
        query: dict[str, Any] = {}
        if volume is not None:
            query["volume"] = volume
        if price is not None:
            query["price"] = price
        if deviation is not None:
            query["deviation"] = str(deviation)
        if close_by_position_id is not None:
            query["close_by_position_id"] = validate_resource_id(
                close_by_position_id, name="close_by_position_id"
            )
        return await self._request(
            "DELETE",
            f"/v1/trading/accounts/{self.account_id}/positions/{safe_pid}",
            api_operation_id="closePosition",
            query=query or None,
            idempotency_key=idempotency_key,
        )

    async def place_pending_order(
        self,
        *,
        order_type: str,
        instrument: str | None = None,
        side: str | None = None,
        volume: str | None = None,
        price: str | None = None,
        position_id: str | None = None,
        stop_loss_price: str | None = None,
        take_profit_price: str | None = None,
        comment: str | None = None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"type": order_type}
        if order_type == "sltp":
            if not position_id:
                raise ValueError("position_id is required for sltp order")
            payload["position_id"] = validate_resource_id(position_id, name="position_id")
        else:
            payload["instrument"] = (
                validate_resource_id(instrument, name="instrument") if instrument else None
            )
            payload["side"] = side
            payload["volume"] = volume
            payload["price"] = price
        if stop_loss_price is not None:
            payload["stop_loss_price"] = stop_loss_price
        if take_profit_price is not None:
            payload["take_profit_price"] = take_profit_price
        if comment:
            payload["comment"] = comment
        return await self._request(
            "POST",
            f"/v1/trading/accounts/{self.account_id}/orders",
            api_operation_id="placePendingOrder",
            json_body=payload,
            idempotency_key=idempotency_key,
        )

    async def modify_order(
        self,
        order_id: str,
        *,
        price: str | None = None,
        stop_loss_price: str | None = None,
        take_profit_price: str | None = None,
        clear_sl: bool = False,
        clear_tp: bool = False,
        idempotency_key: str,
    ) -> dict[str, Any]:
        safe_oid = validate_resource_id(order_id, name="order_id")
        payload: dict[str, Any] = {}
        if price is not None:
            payload["price"] = price
        if clear_sl:
            payload["stop_loss_price"] = None
        elif stop_loss_price is not None:
            payload["stop_loss_price"] = stop_loss_price
        if clear_tp:
            payload["take_profit_price"] = None
        elif take_profit_price is not None:
            payload["take_profit_price"] = take_profit_price
        return await self._request(
            "PATCH",
            f"/v1/trading/accounts/{self.account_id}/orders/{safe_oid}",
            api_operation_id="modifyOrder",
            json_body=payload,
            idempotency_key=idempotency_key,
        )

    async def cancel_order(self, order_id: str, *, idempotency_key: str) -> dict[str, Any]:
        safe_oid = validate_resource_id(order_id, name="order_id")
        return await self._request(
            "DELETE",
            f"/v1/trading/accounts/{self.account_id}/orders/{safe_oid}",
            api_operation_id="cancelPendingOrder",
            idempotency_key=idempotency_key,
        )

    async def _account_setting(
        self, method: str, setting: str, body: dict[str, Any], idempotency_key: str
    ) -> None:
        """Exness Account API. It answers at the API host of the DNS widget, the one discovery is
        asked at, and not at the access point. 200 or 202: done, or accepted for a deposit."""
        await self._request(
            method,
            f"/v1/accounts/{self.account_id}/{setting}",
            api_operation_id=setting,
            json_body=body,
            idempotency_key=idempotency_key,
            use_discovery_host=True,
        )

    async def set_leverage(self, leverage: int, *, idempotency_key: str) -> None:
        body = {"leverage_desired": leverage}
        await self._account_setting("PATCH", "leverage_desired", body, idempotency_key)

    async def set_execution_type(self, kind: str, *, idempotency_key: str) -> None:
        body = {"execution_type": kind}
        await self._account_setting("PATCH", "execution_type", body, idempotency_key)

    async def deposit_trial(self, amount: str, *, idempotency_key: str) -> None:
        await self._account_setting("POST", "deposit", {"amount": amount}, idempotency_key)

    async def get_operation_status(self, operation_id: str) -> dict[str, Any]:
        safe_op = validate_resource_id(operation_id, name="operation_id")
        return await self._request(
            "GET",
            f"/v1/trading/accounts/{self.account_id}/operations/{safe_op}",
            api_operation_id="getOperationStatus",
        )


async def latest_bid_ask(
    rest: Any, instrument: str, *, from_ts: datetime, to_ts: datetime
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Newest M1 bid and ask candle from one request (``price_type=both``)."""
    rows = await rest.get_candles(instrument, "M1", from_ts=from_ts, to_ts=to_ts, price_type="both")
    if not rows:
        return None
    last = rows[-1]
    head = {k: last[k] for k in ("time", "timestamp") if k in last}
    return {**head, **last["bid"]}, {**head, **last["ask"]}


class ExnessWsClient:
    """Manages Exness dual WebSocket streams (/ws/ticks & /ws/events) with reconnect & proxy."""

    def __init__(
        self,
        *,
        rest_client: ExnessRestClient,
        on_tick: Callable[[TickSnapshot], Awaitable[None]] | None = None,
        on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_reconnect: Callable[[], Awaitable[None]] | None = None,
        ws_connect: Any = None,
    ) -> None:
        self._rest = rest_client
        self._on_tick = on_tick
        self._on_event = on_event
        self._on_reconnect = on_reconnect
        self._ws_connect = ws_connect or websockets.connect
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self.ticks_connected = False
        self.events_connected = False
        # Extra (non-active) broker symbols on the SAME ticks connection. Official docs
        # (get-ws-ticks / WSTicksSubscribeRequestData): ``instruments`` is a list, so one
        # connection carries every symbol; each tick names its ``instrument``.
        self.on_extra_tick: Callable[[TickSnapshot], Awaitable[None]] | None = None
        self.digits_provider: Callable[[str], int | None] | None = None
        self._extra_symbols: set[str] = set()
        self._subscribed_extra: set[str] = set()
        self._active_symbol: str = ""
        self._ticks_ws: Any = None
        self._events_ws: Any = None
        self.extra_last_tick_at: dict[str, datetime] = {}
        # Extra symbols (casefold) that already delivered a tick since they were (re)subscribed.
        # Only the FIRST tick can be a ``send-last-ticks-on-subscribe`` snapshot of unknown age;
        # later ones are live and are timed by arrival, like the active symbol's stream, so a
        # broker/server clock offset can never make a flowing symbol look stale.
        self._extra_seen: set[str] = set()
        # Diagnostics surfaced by /health: what the gateway really sends for the extra symbols.
        self.extra_tick_counts: dict[str, int] = {}
        self.unrouted_instruments: dict[str, int] = {}
        self.control_frames: list[dict[str, Any]] = []
        self._last_resubscribe_at: float = 0.0
        self._ticks_connected_at: datetime | None = None
        self.last_frame_at: datetime | None = None
        self.reconnects = 0
        self.extra_tick_errors: dict[str, int] = {}

    def build_ticks_subscription(
        self,
        instrument: str,
        extra: list[str] | None = None,
        *,
        send_last: bool = False,
    ) -> dict[str, Any]:
        instruments = [instrument, *[s for s in (extra or []) if s != instrument]]
        sub: dict[str, Any] = {"event": "ticks", "instruments": instruments}
        if send_last:
            # Docs: latest available tick per NEWLY subscribed instrument as a fallback
            # (default false). Its freshness is judged by the tick timestamp, see below.
            sub["send-last-ticks-on-subscribe"] = True
        return {
            # One subscription carries every symbol; the id names them all, so a control frame
            # (ack / error) shows the extra symbols were really part of the request.
            "id": f"ticks-{'-'.join(s.lower() for s in instruments)}-{uuid.uuid4().hex[:8]}",
            "subscribe": sub,
        }

    @property
    def extra_symbols(self) -> list[str]:
        return sorted(self._extra_symbols)

    def extra_streamed(self, symbol: str) -> bool:
        """``symbol`` is subscribed on the live ticks connection right now."""
        target = symbol.casefold()
        return self.ticks_connected and (
            target == self._active_symbol.casefold()
            or target in {s.casefold() for s in self._subscribed_extra}
        )

    def extra_tick_age_ms(self, symbol: str) -> int | None:
        """Milliseconds since the last tick of extra ``symbol`` arrived on the ticks WebSocket
        (None: none since the process started)."""
        target = symbol.casefold()
        for sym, at in self.extra_last_tick_at.items():
            if sym.casefold() == target:
                return max(0, int((utc_now() - at).total_seconds() * 1000))
        return None

    async def set_extra_symbols(self, symbols: list[str]) -> None:
        """Route ticks of these broker symbols to ``on_extra_tick``. When adding symbols on an
        open connection, re-send a single unified ``ticks`` subscription containing the active
        symbol plus all wanted extra symbols so none are dropped."""
        wanted = {s for s in symbols if s}
        self._extra_symbols = wanted
        self._subscribed_extra &= wanted
        added = sorted(
            s
            for s in wanted - self._subscribed_extra
            if s.casefold() != self._active_symbol.casefold()
        )
        ws = self._ticks_ws
        if added and ws is not None and self.ticks_connected:
            if self._active_symbol:
                extra_all = sorted(
                    s for s in wanted if s.casefold() != self._active_symbol.casefold()
                )
                payload = self.build_ticks_subscription(
                    self._active_symbol, extra=extra_all, send_last=True
                )
                new_subscribed = set(extra_all)
            else:
                payload = {
                    "id": f"ticks-extra-{uuid.uuid4().hex[:8]}",
                    "subscribe": {
                        "event": "ticks",
                        "instruments": added,
                        "send-last-ticks-on-subscribe": True,
                    },
                }
                new_subscribed = self._subscribed_extra | set(added)
            try:
                await ws.send(json.dumps(payload))
                self._subscribed_extra = new_subscribed
                self._extra_seen -= {s.casefold() for s in added}
            except Exception as exc:  # the next reconnect subscribes every wanted symbol
                logger.warning("Exness ticks WS extra subscribe failed: %s", exc)
        events_ws = self._events_ws
        if added and events_ws is not None and self.events_connected:
            for ev_name in ("hmr", "instruments"):
                try:
                    await events_ws.send(
                        json.dumps(
                            {
                                "id": f"{ev_name}-extra-{uuid.uuid4().hex[:8]}",
                                "subscribe": {"event": ev_name, "instruments": added},
                            }
                        )
                    )
                except Exception as exc:  # next reconnect re-subscribes all symbols
                    logger.warning("Exness events WS extra %s subscribe failed: %s", ev_name, exc)

    async def switch_active_symbol(
        self, instrument: str, extra: list[str] | None = None
    ) -> bool:
        """Switch the routed active symbol on an open ticks WebSocket without reconnecting."""
        ws = self._ticks_ws
        if not self.ticks_connected or ws is None:
            return False
        prev_active = self._active_symbol
        prev_subscribed = set(self._subscribed_extra)
        already_live = {
            s.casefold() for s in ({prev_active} | prev_subscribed) if s
        }
        wanted_extra = {
            s for s in (extra or []) if s and s.casefold() != instrument.casefold()
        }
        need_resub = instrument.casefold() not in already_live or any(
            s.casefold() not in already_live for s in wanted_extra
        )
        self._active_symbol = instrument
        self._extra_symbols = wanted_extra
        self._subscribed_extra = set(wanted_extra)
        if need_resub:
            payload = self.build_ticks_subscription(
                instrument, extra=sorted(wanted_extra), send_last=True
            )
            try:
                await ws.send(json.dumps(payload))
                self._extra_seen -= {s.casefold() for s in wanted_extra}
            except Exception as exc:
                logger.warning("Exness ticks WS active switch subscribe failed: %s", exc)
                return False
        return True

    def _resolve_extra_symbol(self, raw_inst: str) -> str | None:
        """The subscribed extra symbol a tick's ``instrument`` refers to. Exact (case-insensitive)
        first; otherwise a gateway that names the tick differently from the subscription
        (``ETHUSD`` for ``ETHUSDm``) still resolves when exactly one subscribed symbol has
        that canonical instrument."""
        if not raw_inst:
            return None
        key = raw_inst.casefold()
        for sym in self._subscribed_extra:
            if sym.casefold() == key:
                return sym
        if not is_supported_instrument(raw_inst):
            return None
        canon = normalize_instrument(raw_inst)
        same = [s for s in self._subscribed_extra if normalize_instrument(s) == canon]
        return same[0] if len(same) == 1 else None

    def _route_tick_symbol(self, raw_inst: str, instrument: str) -> str | None:
        """``active`` / ``extra`` / None (drop). A tick without ``instrument`` is only
        accepted while the connection carries the active symbol alone; with several symbols
        an unnamed tick cannot be attributed and is dropped (never priced as the wrong
        symbol, as in the official ticks example that skips frames without instrument)."""
        if not raw_inst:
            return "active" if not self._subscribed_extra else None
        if raw_inst.casefold() == instrument.casefold():
            return "active"
        if self._resolve_extra_symbol(raw_inst) is not None:
            return "extra"
        if is_supported_instrument(raw_inst) and normalize_instrument(raw_inst) == (
            normalize_instrument(instrument)
        ):
            return "active"  # the gateway names the active symbol without the account suffix
        if not self._subscribed_extra:
            # Legacy single-symbol stream: keep the historical behavior (the gateway checks
            # the symbol of every tick it publishes).
            return "active"
        return None

    def build_events_subscriptions(
        self, instrument: str, extra: list[str] | None = None
    ) -> list[dict[str, Any]]:
        instruments = [
            instrument,
            *[s for s in (extra or []) if s.casefold() != instrument.casefold()],
        ]
        return [
            {"id": f"tx-{uuid.uuid4().hex[:8]}", "subscribe": {"event": "transactions"}},
            {"id": f"acct-{uuid.uuid4().hex[:8]}", "subscribe": {"event": "account_state"}},
            {
                "id": f"hmr-{uuid.uuid4().hex[:8]}",
                "subscribe": {"event": "hmr", "instruments": instruments},
            },
            {
                "id": f"inst-{uuid.uuid4().hex[:8]}",
                "subscribe": {"event": "instruments", "instruments": instruments},
            },
        ]

    def _signed_ws_headers(self, ws_path: str) -> dict[str, str]:
        return build_signed_headers(
            api_key=self._rest.api_key,
            private_key=self._rest.private_key,
            method="GET",
            path_with_query=ws_path,
            body=b"",
            idempotency_key="",
        )

    def _connect_kwargs(self, ws_path: str) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "additional_headers": self._signed_ws_headers(ws_path),
            "user_agent_header": USER_AGENT,
            "ping_interval": TICKS_PING_INTERVAL_SECONDS,
            "ping_timeout": TICKS_PING_TIMEOUT_SECONDS,
            "close_timeout": TICKS_CLOSE_TIMEOUT_SECONDS,
        }
        if self._ws_connect is websockets.connect:
            kwargs["create_connection"] = _ExnessClientConnection
        if self._rest.proxy_url:
            kwargs["proxy"] = _ws_proxy_url(self._rest.proxy_url)
        return kwargs

    async def start(self, instrument: str) -> None:
        if self._tasks:
            await self.stop()
        self._stop.clear()
        self._tasks = [
            asyncio.create_task(self._run_ticks_loop(instrument), name="exness-ws-ticks"),
            asyncio.create_task(self._run_events_loop(instrument), name="exness-ws-events"),
        ]

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self.ticks_connected = False
        self.events_connected = False

    async def restart(self, instrument: str) -> None:
        """Stop current streams and reconnect subscriptions for a new instrument."""
        await self.stop()
        await self.start(instrument)

    async def _run_ticks_loop(self, instrument: str) -> None:
        ws_path = f"/v1/server-events/accounts/{self._rest.account_id}/ws/ticks"
        backoff = TICKS_RECONNECT_BACKOFF_MIN
        while not self._stop.is_set():
            if not self._rest.access_point:
                await asyncio.sleep(backoff)
                continue
            url = _to_ws_url(self._rest.access_point, ws_path)
            try:
                async with self._ws_connect(url, **self._connect_kwargs(ws_path)) as ws:
                    self.ticks_connected = True
                    self._ticks_connected_at = utc_now()
                    backoff = TICKS_RECONNECT_BACKOFF_MIN
                    logger.info(
                        "Exness ticks WS connected (instrument=%s subprotocol=%s)",
                        instrument,
                        getattr(ws, "subprotocol", None),
                    )
                    self._active_symbol = instrument
                    self._ticks_ws = ws
                    extra = sorted(
                        s for s in self._extra_symbols if s.casefold() != instrument.casefold()
                    )
                    await ws.send(
                        json.dumps(
                            self.build_ticks_subscription(
                                instrument, extra=extra, send_last=bool(extra)
                            )
                        )
                    )
                    self._subscribed_extra = set(extra)
                    self._extra_seen.clear()
                    non_tick_logged = 0
                    frames = ws.__aiter__()
                    while True:
                        try:
                            raw = await asyncio.wait_for(
                                frames.__anext__(), timeout=TICKS_IDLE_RECONNECT_SECONDS
                            )
                        except StopAsyncIteration:
                            break
                        except TimeoutError:
                            logger.warning(
                                "Exness ticks WS idle for %.0f s; reconnecting",
                                TICKS_IDLE_RECONNECT_SECONDS,
                            )
                            break
                        self.last_frame_at = utc_now()
                        if self._stop.is_set():
                            break
                        try:
                            msg = json.loads(raw)
                        except (json.JSONDecodeError, TypeError, ValueError) as exc:
                            logger.warning("Exness ticks WS ignored malformed frame: %s", exc)
                            continue
                        entries = _extract_tick_entries(msg)
                        if not entries:
                            self._note_control_frame(msg)
                            if non_tick_logged < 2 and isinstance(msg, dict):
                                non_tick_logged += 1
                                err_info = {
                                    k: msg.get(k)
                                    for k in ("error", "code", "message", "error_message")
                                    if k in msg
                                }
                                logger.info(
                                    "Exness ticks WS control frame keys=%s%s",
                                    sorted(msg.keys()),
                                    f" details={err_info}" if err_info else "",
                                )
                            continue
                        if self._on_tick is None:
                            continue
                        for entry in entries:
                            raw_ts = entry.get("timestamp") or entry.get("time") or entry.get("ts")
                            raw_inst = str(entry.get("instrument") or entry.get("symbol") or "")
                            active_sym = self._active_symbol or instrument
                            route = self._route_tick_symbol(raw_inst, active_sym)
                            if route is None:
                                self._note_unrouted(raw_inst)
                                continue
                            if route == "extra":
                                resolved = self._resolve_extra_symbol(raw_inst) or raw_inst
                                await self._emit_extra_tick(resolved, entry, raw_ts)
                                continue
                            tick = TickSnapshot(
                                instrument=raw_inst or active_sym,
                                bid=parse_decimal(entry["bid"], name="bid"),
                                ask=parse_decimal(entry["ask"], name="ask"),
                                point_digits=self._rest.instrument_spec.point_digits,
                                source_timestamp=_parse_timestamp(raw_ts),
                                observed_at=utc_now(),
                                source="exness_ws",
                            )
                            try:
                                await self._on_tick(tick)
                            except Exception as exc:  # never drop the connection for it
                                logger.exception("Exness active tick handler failed: %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Exness ticks WS disconnected: %s", exc)
            finally:
                if self.ticks_connected:
                    self.reconnects += 1
                self.ticks_connected = False
                self._ticks_ws = None
                self._subscribed_extra = set()
            if not self._stop.is_set():
                # Short backoff: a blip must not outlast the live grace window of the bots.
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, TICKS_RECONNECT_BACKOFF_MAX)

    def _note_unrouted(self, raw_inst: str) -> None:
        key = raw_inst or "<none>"
        if key in self.unrouted_instruments or len(self.unrouted_instruments) < 20:
            first = key not in self.unrouted_instruments
            self.unrouted_instruments[key] = self.unrouted_instruments.get(key, 0) + 1
            if first:
                logger.warning(
                    "Exness ticks WS dropped tick for unsubscribed instrument %r (subscribed: %s)",
                    key, sorted({self._active_symbol, *self._subscribed_extra}),
                )

    def _note_control_frame(self, msg: Any) -> None:
        if not isinstance(msg, dict):
            return
        keep = {
            k: (str(v)[:200] if not isinstance(v, (int, float, bool)) else v)
            for k, v in msg.items()
            if k in ("id", "event", "type", "status", "error", "code", "message", "error_message")
        }
        keep["keys"] = sorted(str(k) for k in msg)[:12]
        self.control_frames.append(keep)
        del self.control_frames[:-5]
        if any(k in msg for k in ("error", "error_message")):
            logger.warning("Exness ticks WS error frame: %s", keep)

    def silent_extra_symbols(self, max_silence_s: float) -> list[str]:
        """Subscribed extra symbols that delivered no tick for ``max_silence_s`` seconds (or
        none since subscribing, once the connection is that old)."""
        if not self.ticks_connected:
            return []
        now = utc_now()
        out: list[str] = []
        for sym in sorted(self._subscribed_extra):
            at = self.extra_last_tick_at.get(sym)
            ref = at or self._ticks_connected_at
            if ref is not None and (now - ref).total_seconds() > max_silence_s:
                out.append(sym)
        return out

    async def resubscribe_extras(self, *, min_gap_s: float = 20.0) -> bool:
        """Re-send the unified ticks subscription (active + every extra, with the latest tick of
        each). Recovers a symbol the gateway silently stopped publishing. Rate-limited."""
        ws = self._ticks_ws
        if ws is None or not self.ticks_connected or not self._active_symbol:
            return False
        if time.monotonic() - self._last_resubscribe_at < min_gap_s:
            return False
        extra_all = sorted(
            s for s in self._extra_symbols if s.casefold() != self._active_symbol.casefold()
        )
        if not extra_all:
            return False
        self._last_resubscribe_at = time.monotonic()
        try:
            payload = self.build_ticks_subscription(
                self._active_symbol, extra=extra_all, send_last=True
            )
            await ws.send(json.dumps(payload))
        except Exception as exc:
            logger.warning("Exness ticks WS resubscribe failed: %s", exc)
            return False
        self._subscribed_extra = set(extra_all)
        self._extra_seen.clear()
        logger.info("Exness ticks WS resubscribed extras: %s", extra_all)
        return True

    async def _emit_extra_tick(self, symbol: str, entry: dict[str, Any], raw_ts: Any) -> None:
        """Tick of a non-active symbol. The first tick after a (re)subscribe is timed by the
        EARLIER of arrival and its timestamp: a ``send-last-ticks-on-subscribe`` fallback can be
        an old quote (docs: latest available tick), so it must not look fresh just because it
        arrived now. Every later tick is live and is timed by arrival."""
        if self.on_extra_tick is None:
            return
        digits: int | None = None
        if self.digits_provider is not None:
            try:
                digits = self.digits_provider(symbol)
            except Exception:  # pragma: no cover - defensive
                digits = None
        if digits is None:
            return  # no broker spec for the symbol: never priced with another symbol's digits
        arrival = utc_now()
        source_ts = _parse_timestamp(raw_ts) if raw_ts else arrival
        first = symbol.casefold() not in self._extra_seen
        observed = min(arrival, source_ts) if first else arrival
        try:
            tick = TickSnapshot(
                instrument=symbol,
                bid=parse_decimal(entry["bid"], name="bid"),
                ask=parse_decimal(entry["ask"], name="ask"),
                point_digits=digits,
                source_timestamp=source_ts,
                observed_at=observed,
                source="exness_ws",
            )
        except (KeyError, ValueError) as exc:
            logger.warning("Exness ticks WS dropped malformed %s tick: %s", symbol, exc)
            return
        self._extra_seen.add(symbol.casefold())
        self.extra_last_tick_at[symbol] = arrival
        self.extra_tick_counts[symbol] = self.extra_tick_counts.get(symbol, 0) + 1
        try:
            await self.on_extra_tick(tick)
        except Exception as exc:
            # A consumer bug must never tear the ticks connection down (that dropped every
            # extra symbol's subscription and made the stream flap).
            self.extra_tick_errors[symbol] = self.extra_tick_errors.get(symbol, 0) + 1
            if self.extra_tick_errors[symbol] == 1:
                logger.exception("Exness extra tick handler failed for %s: %s", symbol, exc)

    async def _run_events_loop(self, instrument: str) -> None:
        ws_path = f"/v1/server-events/accounts/{self._rest.account_id}/ws/events"
        backoff = 1.0
        reconnected = False
        while not self._stop.is_set():
            if not self._rest.access_point:
                await asyncio.sleep(backoff)
                continue
            url = _to_ws_url(self._rest.access_point, ws_path)
            try:
                async with self._ws_connect(url, **self._connect_kwargs(ws_path)) as ws:
                    self.events_connected = True
                    backoff = 1.0
                    self._events_ws = ws
                    logger.info(
                        "Exness events WS connected (instrument=%s subprotocol=%s)",
                        instrument,
                        getattr(ws, "subprotocol", None),
                    )
                    extra = sorted(
                        s for s in self._extra_symbols if s.casefold() != instrument.casefold()
                    )
                    for sub in self.build_events_subscriptions(instrument, extra):
                        await ws.send(json.dumps(sub))
                    if reconnected and self._on_reconnect is not None:
                        await self._on_reconnect()
                    reconnected = True
                    async for raw in ws:
                        if self._stop.is_set():
                            break
                        try:
                            msg = json.loads(raw)
                        except (json.JSONDecodeError, TypeError, ValueError) as exc:
                            logger.warning("Exness events WS ignored malformed frame: %s", exc)
                            continue
                        if self._on_event is not None:
                            await self._on_event(msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Exness events WS disconnected: %s", exc)
            finally:
                self.events_connected = False
                self._events_ws = None
            if not self._stop.is_set():
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)


class ExnessRealAdapter:
    """TradingAdapter implementation backed by official Exness REST/WS API."""

    def __init__(
        self,
        rest: ExnessRestClient,
        *,
        store: TradingStore | None = None,
        snapshot_ttl_seconds: float = 5.0,
        account_type: str = "",
        account_units_per_usd: str = "",
        rate_currency: str = "",
    ) -> None:
        self._rest = rest
        self._store = store
        self._configured_account_type = account_type
        if account_type and not rest.account_type_hint:
            rest.account_type_hint = account_type
        self._configured_rate = (
            parse_decimal(account_units_per_usd, name="EXN_ACCOUNT_UNITS_PER_USD")
            if account_units_per_usd
            else None
        )
        if self._configured_rate is not None and self._configured_rate <= ZERO:
            raise ValueError("EXN_ACCOUNT_UNITS_PER_USD must be positive")
        # Currency the configured rate was computed for (gateway FX). Empty for the EXN_* setting.
        self._rate_currency = rate_currency.strip().upper()
        self._revision = 0
        self._snapshot_ttl = snapshot_ttl_seconds
        self._snapshot_cache: dict[str, Any] | None = None
        self._snapshot_ts: float = 0.0
        self._snapshot_read_at: float = 0.0
        self._snapshot_lock = asyncio.Lock()
        self._daily_pnl_cache: tuple[datetime, float, Decimal | None] | None = None
        self._daily_pnl_lock = asyncio.Lock()
        self._candles_cache: dict[
            tuple[Timeframe, int], tuple[float, float, TradingCandlesResponse]
        ] = {}
        self._history_cache: dict[str, float] = {}  # when the deals were read; clear to re-read
        self._deals: dict[str, tuple[int, int, TradingHistoryItem]] = {}
        self._deal_seq = itertools.count()
        self._deals_synced = False
        self._reason_known: dict[str, str | None] = {}  # closing deal id -> sl, tp, stop_out
        self._history_lock = asyncio.Lock()
        self._past_orders: dict[str, TradingOrderHistoryItem] = {}
        self._past_orders_read = 0.0
        # Set by the runtime: returns per-position close hints (actor, last SL/TP, known side)
        self.history_hint_provider: Callable[[], Mapping[str, CloseHint]] | None = None
        # Set by the runtime: Pro instant-execution deviation (points) for a broker symbol
        self.deviation_provider: Callable[[str], int | None] | None = None
        # Set by the runtime: freshest live quote, used to re-price close retries on requote
        self.quote_provider: Callable[[], TickSnapshot | None] | None = None
        # Set by the runtime (multi-instrument live): broker spec and latest quote of a
        # canonical instrument other than the active one. Without them every order on a
        # non-active symbol is refused (never sent with the active symbol's spec).
        self.spec_provider: Callable[[str], InstrumentSpec | None] | None = None
        self.instrument_quote_provider: Callable[[str], TickSnapshot | None] | None = None
        # Async 202 Accepted operation correlation (WS transaction_event / REST polling fallback)
        self._op_waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._op_results: dict[str, dict[str, Any]] = {}
        self._candle_locks: dict[str, asyncio.Lock] = {}
        self.await_async_operations: bool = True
        self.async_op_timeout_seconds: float = 4.0

    # -- per-symbol spec resolution (multi-instrument live) ----------------------------------

    def _is_active_symbol(self, instrument: str | None) -> bool:
        if not instrument or not str(instrument).strip():
            return True
        active = self._rest.instrument_spec.instrument
        if str(instrument).casefold() == active.casefold():
            return True
        return is_supported_instrument(instrument) and normalize_instrument(
            instrument
        ) == normalize_instrument(active)

    def _known_spec(self, instrument: str | None) -> InstrumentSpec | None:
        """Broker spec of ``instrument`` (active spec for the active one). None when the
        symbol is unsupported or has no broker spec; never another symbol's spec."""
        if self._is_active_symbol(instrument):
            return self._rest.instrument_spec
        if not is_supported_instrument(instrument) or self.spec_provider is None:
            return None
        canon = normalize_instrument(instrument)
        try:
            spec = self.spec_provider(canon)
        except Exception:  # pragma: no cover - defensive
            return None
        if spec is None or not is_supported_instrument(spec.instrument):
            return None
        if normalize_instrument(spec.instrument) != canon:
            return None
        return spec

    def order_spec(self, instrument: str | None) -> InstrumentSpec:
        """Spec an order on ``instrument`` is sent with. Raises instead of falling back."""
        if self._is_active_symbol(instrument):
            return self._rest.instrument_spec
        if not is_supported_instrument(instrument):
            raise ValueError(f"SYMBOL_NOT_SUPPORTED:{instrument}")
        spec = self._known_spec(instrument)
        if spec is None:
            raise ValueError(f"SYMBOL_SPEC_MISSING:{normalize_instrument(instrument)}")
        return spec

    def _own_quote(self, instrument: str) -> TickSnapshot | None:
        if self._is_active_symbol(instrument):
            return self.quote_provider() if self.quote_provider is not None else None
        if self.instrument_quote_provider is None or not is_supported_instrument(instrument):
            return None
        try:
            q = self.instrument_quote_provider(normalize_instrument(instrument))
        except Exception:  # pragma: no cover - defensive
            return None
        if q is None or normalize_instrument(q.instrument) != normalize_instrument(instrument):
            return None
        return q

    @staticmethod
    def _check_quote_symbol(spec: InstrumentSpec, quote: TickSnapshot | None) -> None:
        if quote is None:
            raise ValueError(f"MISSING_QUOTE:{spec.instrument}")
        if not is_supported_instrument(quote.instrument) or normalize_instrument(
            quote.instrument
        ) != normalize_instrument(spec.instrument):
            raise ValueError(f"QUOTE_SYMBOL_MISMATCH:{quote.instrument}!={spec.instrument}")

    @staticmethod
    def check_volume(spec: InstrumentSpec, volume: str | Decimal) -> Decimal:
        """Official volume rule (InstrumentVolumeString / InstrumentConditionResponse):
        volume > 0, >= volume_min, <= volume_max and (volume - volume_min) a multiple of
        volume_step. Error names follow the troubleshooting table (5001/5002/5003)."""
        vol = parse_decimal(str(volume), name="volume")
        if vol <= ZERO:
            raise ValueError(f"TRADING_RULE_INVALID_VOLUME:{vol}")
        if vol < spec.volume_min:
            raise ValueError(f"TRADING_RULE_VOLUME_TOO_SMALL:{vol}<{spec.volume_min}")
        if vol > spec.volume_max:
            raise ValueError(f"TRADING_RULE_VOLUME_TOO_LARGE:{vol}>{spec.volume_max}")
        if spec.volume_step > ZERO and (vol - spec.volume_min) % spec.volume_step != ZERO:
            raise ValueError(
                f"TRADING_RULE_INVALID_VOLUME_STEP:{vol}-{spec.volume_min}%{spec.volume_step}"
            )
        return vol

    @property
    def mode(self) -> TradingMode:
        return "real"

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        store: TradingStore | None = None,
    ) -> ExnessRealAdapter | None:
        if not settings.real_account_configured:
            return None
        pk = load_ed25519_private_key(settings.exness_api_secret)
        rest = ExnessRestClient(
            discovery_base_url=settings.exness_discovery_base_url,
            api_key=settings.exness_api_key,
            private_key=pk,
            account_id=settings.exness_account_id,
            proxy_url=settings.egress_proxy_url,
        )
        return cls(
            rest,
            store=store,
            account_type=settings.exness_account_type,
            account_units_per_usd=settings.exness_account_units_per_usd,
        )

    @property
    def rest(self) -> ExnessRestClient:
        return self._rest

    def invalidate_cache(self) -> None:
        """Force the next snapshot and history reads to refresh from Exness REST."""
        self._snapshot_cache = None
        self._snapshot_ts = 0.0
        self._daily_pnl_cache = None
        self._history_cache.clear()

    def clear_caches(self) -> None:
        """Clear candles and history caches (e.g. when switching active instrument)."""
        self._candles_cache.clear()
        self._history_cache.clear()

    @staticmethod
    def _normalize_operation_payload(raw: dict[str, Any]) -> dict[str, Any]:
        nested = (
            raw.get("payload")
            if isinstance(raw.get("payload"), dict)
            else (raw.get("data") if isinstance(raw.get("data"), dict) else None)
        )
        merged: dict[str, Any] = dict(raw)
        if isinstance(nested, dict):
            merged.update(nested)
        # Docs (TransactionPayload): the changed entities are lists.
        order = main_order(merged.get("orders"))
        position = _first(merged.get("positions"))
        if position:
            merged.setdefault("position", position)
        if order:
            merged.setdefault("order", order)
        pos_sub = merged.get("position")
        if isinstance(pos_sub, dict):
            if not merged.get("position_id") and pos_sub.get("position_id"):
                merged["position_id"] = pos_sub["position_id"]
            if not merged.get("order_id") and pos_sub.get("order_id"):
                merged["order_id"] = pos_sub["order_id"]
        ord_sub = merged.get("order")
        if isinstance(ord_sub, dict):
            if not merged.get("order_id") and ord_sub.get("order_id"):
                merged["order_id"] = ord_sub["order_id"]
            if not merged.get("position_id") and ord_sub.get("position_id"):
                merged["position_id"] = ord_sub["position_id"]
        return merged

    def resolve_ws_operation(self, event: dict[str, Any]) -> None:
        """Record terminal transaction_event/position_event outcomes and wake waiting coroutines."""
        ev_type = str(event.get("event_type") or event.get("event") or "").lower()
        if ev_type not in ("transaction_event", "position_event"):
            return
        merged = self._normalize_operation_payload(event)
        op_id = str(merged.get("operation_id") or "")
        cid = str(merged.get("client_request_id") or "")
        if not op_id and not cid:
            return
        status = str(merged.get("status") or "").lower()
        terminal_statuses = (
            "success",
            "confirmed",
            "completed",
            "rejected",
            "failed",
            "cancelled",
            "requote",
        )
        if ev_type == "position_event":
            if not merged.get("position_id"):
                return
            if not status:
                merged["status"] = "confirmed"
        elif status not in terminal_statuses:
            return
        if status in ("success", "completed"):
            merged["status"] = "confirmed"
        for key in (op_id, cid):
            if not key:
                continue
            self._op_results[key] = merged
            while len(self._op_results) > 128:
                oldest = next(iter(self._op_results))
                self._op_results.pop(oldest, None)
            waiter = self._op_waiters.pop(key, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(merged)

    async def _await_operation(
        self, *, operation_id: str, client_request_id: str
    ) -> dict[str, Any] | None:
        """Wait for WS transaction_event or fall back to polling get_operation_status."""
        if not self.await_async_operations:
            return None
        for key in (operation_id, client_request_id):
            if key and key in self._op_results:
                return self._op_results.pop(key)

        keys = [k for k in (operation_id, client_request_id) if k]
        if keys:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            for key in keys:
                self._op_waiters[key] = fut
            try:
                ws_timeout = min(1.5, max(0.0, self.async_op_timeout_seconds))
                if ws_timeout > 0:
                    return await asyncio.wait_for(asyncio.shield(fut), timeout=ws_timeout)
            except TimeoutError:
                pass
            finally:
                for key in keys:
                    if self._op_waiters.get(key) is fut:
                        self._op_waiters.pop(key, None)

        if not operation_id or not self._rest.access_point:
            return None
        non_terminal = ("", "accepted", "pending", "processing")
        for attempt in range(2):
            if attempt > 0:
                await asyncio.sleep(0.4)
            try:
                op_raw = await self._rest.get_operation_status(operation_id)
            except (ExnessError, httpx.HTTPError, ValueError):
                return None
            merged = self._normalize_operation_payload(op_raw)
            st = str(merged.get("status") or "").lower()
            if st in ("success", "completed"):
                merged["status"] = "confirmed"
                return merged
            if st not in non_terminal:
                return merged
        return None

    def apply_ws_event(self, event: dict[str, Any]) -> None:
        """Apply live /ws/events messages to cached state or invalidate on order/position change."""
        self._revision += 1
        self.resolve_ws_operation(event)
        ev_type = str(event.get("event_type") or event.get("event") or "").lower()
        nested = event.get("payload") if isinstance(event.get("payload"), dict) else None
        if ev_type in ("account_state", "account_state_event") and self._snapshot_cache is not None:
            payload = (
                event.get("account_state")
                or (nested.get("account_state") if isinstance(nested, dict) else None)
                or nested
                or event
            )
            if isinstance(payload, dict):
                cur = dict(self._snapshot_cache.get("account_state") or {})
                for key in ("balance", "equity", "used_margin", "free_margin"):
                    if payload.get(key) is not None:
                        cur[key] = payload[key]
                self._snapshot_cache["account_state"] = cur
                self._snapshot_ts = time.monotonic()
        elif ev_type in (
            "transaction_event",
            "position_event",
            "order_event",
            "deal_event",
            "transactions",
            "trading_state_snapshot",  # after every (re)subscribe: events may have been missed
        ):
            self.invalidate_cache()

    def _snapshot_fresh(self, now: float) -> bool:
        return (
            now - self._snapshot_ts < self._snapshot_ttl
            and now - self._snapshot_read_at < SNAPSHOT_MAX_AGE_SECONDS
        )

    async def _get_snapshot_cached(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now_m = time.monotonic()
        if (
            not force_refresh
            and self._snapshot_cache is not None
            and self._snapshot_fresh(now_m)
        ):
            return self._snapshot_cache
        async with self._snapshot_lock:
            now_m = time.monotonic()
            if (
                not force_refresh
                and self._snapshot_cache is not None
                and self._snapshot_fresh(now_m)
            ):
                return self._snapshot_cache
            snap = await self._rest.get_trading_state_snapshot()
            self._snapshot_cache = snap
            self._snapshot_ts = self._snapshot_read_at = time.monotonic()
            self._revision += 1
            return snap

    def _account_currency(self) -> str:
        settings = getattr(self._rest, "_account_settings", {})
        return str(settings.get("currency") or "").strip().upper()

    def _account_type(self, currency: str) -> TradingAccountType:
        return detect_account_type(
            self._rest._account_settings,
            self._configured_account_type,
            currency,
            self._rest.instrument_spec.instrument,
        )

    def _account_rate(self, currency: str) -> Decimal | None:
        if currency == "USD":
            return Decimal(1)
        if currency == "USC":
            return Decimal(100)
        if not currency or self._configured_rate is None:
            return None
        if self._rate_currency and self._rate_currency != currency:
            # The registry currency differs from the broker's real one: the rate does not apply.
            return None
        return self._configured_rate

    def update_configured_rate(
        self, account_units_per_usd: str, rate_currency: str = ""
    ) -> None:
        """Refresh the gateway FX rate on a live adapter (same credentials, new rate/currency)."""
        rate = (
            parse_decimal(account_units_per_usd, name="accountUnitsPerUsd")
            if account_units_per_usd
            else None
        )
        if rate is not None and rate <= ZERO:
            rate = None
        self._configured_rate = rate
        self._rate_currency = rate_currency.strip().upper()
        self._snapshot_cache = None
        self._snapshot_ts = 0.0

    @property
    def account_rate(self) -> Decimal | None:
        return self._account_rate(self._account_currency())

    async def _realized_pnl_today(self, currency: str) -> Decimal | None:
        if not currency:
            return None
        now = utc_now()
        # Trading day starts at 00:00 WIB (Asia/Jakarta), same cutoff as the Daily Breakdown.
        today = wib_day_start(now)
        reset_at = self._store.get_loss_reset_at() if self._store is not None else None
        if reset_at is not None and reset_at > today:
            today = reset_at  # Halt Reset restarts the daily-loss window
        async with self._daily_pnl_lock:
            cache = self._daily_pnl_cache
            if cache is not None and cache[0] == today and time.monotonic() - cache[1] < 15:
                return cache[2]
            total: Decimal | None = ZERO
            cursor = None
            cursors: set[str] = set()
            try:
                while True:
                    page = await self._rest.get_deals_history(
                        from_ts=today, to_ts=now, cursor=cursor, limit=200
                    )
                    for deal in _history_deals(page):
                        if deal.get("type") not in {
                            "open",
                            "close",
                            "admin_fee",
                            "swap_fee",
                            "dividend",
                            "sl",
                            "tp",
                            "stop_out",
                        }:
                            continue
                        profit, commission, swap = _deal_money(deal, currency)
                        net = profit - commission + swap
                        if deal.get("type") in {"sl", "tp", "stop_out"}:
                            # Stop exits count only when they lose: the daily loss counter gets
                            # stricter and never looser than before.
                            net = min(net, ZERO)
                        total += net
                    cursor = page.get("next_cursor")
                    if not cursor:
                        break
                    if cursor in cursors:
                        raise ValueError("Exness returned a repeated deal-history cursor")
                    cursors.add(cursor)
            except (ExnessError, httpx.HTTPError, ValueError) as exc:
                logger.warning("Unable to read today's Exness realized PnL: %s", exc)
                total = None
            self._daily_pnl_cache = (today, time.monotonic(), total)
            return total

    @property
    def account_type(self) -> TradingAccountType:
        return self._account_type(self._account_currency())

    def _build_account_from_snapshot(
        self,
        snap: dict[str, Any],
        quote: TickSnapshot | None,
        *,
        currency: str,
        realized: Decimal | None,
    ) -> TradingAccount:
        acct = snap.get("account_state") or {}
        balance = parse_decimal(acct.get("balance", "0"), name="balance")
        used_margin = parse_decimal(acct.get("used_margin", "0"), name="used_margin")
        open_positions = snap.get("positions") or []

        rate = self._account_rate(currency)
        resolved_quotes: list[tuple[dict[str, Any], TickSnapshot]] = []
        if currency == "USD" and open_positions:
            all_quoted = True
            for p in open_positions:
                p_inst = str(p.get("instrument", ""))
                if quote is not None and p_inst.casefold() == quote.instrument.casefold():
                    pq: TickSnapshot | None = quote
                else:
                    pq = self._own_quote(p_inst)
                if pq is None:
                    all_quoted = False
                    break
                resolved_quotes.append((p, pq))
            if not all_quoted:
                resolved_quotes = []
        if resolved_quotes:
            floating_pnl = ZERO
            for p, pq in resolved_quotes:
                side = str(p.get("direction", "buy"))
                vol = parse_decimal(p.get("volume", "0"), name="volume")
                open_p = parse_decimal(p.get("open_price", "0"), name="open_price")
                p_inst = str(p.get("instrument", ""))
                pos_spec = self._known_spec(p_inst)
                contract = (
                    pos_spec.contract_size
                    if pos_spec is not None
                    else self._position_contract_size(p_inst, currency)
                )
                # Docs (formulas): swap and commission are booked to the balance when charged.
                if side == "buy":
                    floating_pnl += vol * (pq.bid - open_p) * contract
                else:
                    floating_pnl += vol * (open_p - pq.ask) * contract
            equity = balance + floating_pnl
            free_margin = equity - used_margin
        else:
            equity = parse_decimal(acct.get("equity", str(balance)), name="equity")
            floating_pnl = equity - balance
            free_margin = parse_decimal(
                acct.get("free_margin", equity - used_margin), name="free_margin"
            )

        margin_level = fmt_money((equity / used_margin) * HUNDRED) if used_margin > ZERO else None

        daily_dd_pct = ZERO
        daily_profit_pct = ZERO
        if self._store is not None and currency:
            _, daily_dd_pct, daily_profit_pct = self._store.sync_real_daily_baseline(
                equity,
                today=wib_date_str(utc_now()),
                account_key=f"{self._rest.account_id}:{currency}",
                balance=balance,
                realized_today=realized,
            )

        settings = self._rest._account_settings
        leverage = _parse_leverage_int(settings.get("leverage", "1:200"))
        mc = str(
            settings.get("margin_call_level")
            if settings.get("margin_call_level") is not None
            else (
                settings.get("margin_call")
                if settings.get("margin_call") is not None
                else settings.get("marginCallLevel", "60")
            )
        )
        so = str(
            settings.get("stop_out_level")
            if settings.get("stop_out_level") is not None
            else (
                settings.get("stopout_level")
                if settings.get("stopout_level") is not None
                else (
                    settings.get("stopOutLevel")
                    if settings.get("stopOutLevel") is not None
                    else "0"
                )
            )
        )
        return TradingAccount(
            mode="real",
            accountType=self._account_type(currency),
            currency=currency,
            accountUnitsPerUsd=str(rate) if rate is not None else None,
            contractSize=str(self._rest.instrument_spec.contract_size),
            leverage=leverage,
            balance=fmt_money(balance),
            equity=fmt_money(equity),
            usedMargin=fmt_money(used_margin),
            freeMargin=fmt_money(free_margin),
            marginLevelPct=margin_level,
            floatingPnl=fmt_money(floating_pnl),
            realizedPnlToday=fmt_money(realized) if realized is not None else None,
            dailyDrawdownPct=fmt_money(daily_dd_pct),
            dailyProfitPct=fmt_money(daily_profit_pct),
            marginCallLevelPct=mc,
            stopOutLevelPct=so,
            openPositionsCount=len(open_positions),
            revision=self._revision,
            updatedAt=utc_now(),
        )

    def get_account_cached_only(self, quote: TickSnapshot | None) -> TradingAccount | None:
        """Pure in-memory TradingAccount from the latest cached snapshot (never triggers REST)."""
        snap = self._snapshot_cache
        if snap is None:
            return None
        currency = self._account_currency()
        cache = self._daily_pnl_cache
        realized = cache[2] if cache is not None else None
        return self._build_account_from_snapshot(
            snap, quote, currency=currency, realized=realized
        )

    async def get_account(self, quote: TickSnapshot | None) -> TradingAccount:
        snap = await self._get_snapshot_cached()
        currency = self._account_currency()
        realized = await self._realized_pnl_today(currency)
        return self._build_account_from_snapshot(
            snap, quote, currency=currency, realized=realized
        )

    def _lookup_cached_candles(
        self,
        timeframe: Timeframe,
        count: int,
        ttl: float,
        tf_sec: int,
    ) -> TradingCandlesResponse | None:
        now_m = time.monotonic()
        cur_bucket = int(utc_now().timestamp()) // tf_sec
        cached = self._candles_cache.get((timeframe, count))
        if (
            cached is not None
            and (now_m - cached[0]) < ttl
            and not (cur_bucket > int(cached[1]) // tf_sec)
        ):
            return cached[2]
        for (c_tf, c_cnt), (c_ts, c_wall, c_resp) in self._candles_cache.items():
            if (
                c_tf == timeframe
                and c_cnt >= count
                and (now_m - c_ts) < ttl
                and not (cur_bucket > int(c_wall) // tf_sec)
                and c_resp.items
            ):
                return c_resp.model_copy(update={"items": c_resp.items[-count:]})
        return None

    async def get_candles(
        self,
        timeframe: Timeframe,
        count: int = 200,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> TradingCandlesResponse:
        tf_minutes = {"M1": 1, "M5": 5, "M15": 15, "H1": 60, "H4": 240}[timeframe]
        tf_sec = tf_minutes * 60
        ttl = 20.0 if timeframe in ("M1", "M5") else 60.0
        if start is None and end is None:
            hit = self._lookup_cached_candles(timeframe, count, ttl, tf_sec)
            if hit is not None:
                return hit
            lock = self._candle_locks.setdefault(timeframe, asyncio.Lock())
            async with lock:
                hit = self._lookup_cached_candles(timeframe, count, ttl, tf_sec)
                if hit is not None:
                    return hit
                return await self._fetch_candles_rest(timeframe, count, tf_minutes, ttl, None, None)
        return await self._fetch_candles_rest(timeframe, count, tf_minutes, ttl, start, end)

    async def _fetch_candles_rest(
        self,
        timeframe: Timeframe,
        count: int,
        tf_minutes: int,
        ttl: float,
        start: datetime | None,
        end: datetime | None,
    ) -> TradingCandlesResponse:
        cache_key = (timeframe, count)
        cached = self._candles_cache.get(cache_key) if (start is None and end is None) else None
        max_candles = self._rest.rate_limiter.get_operation_constant(
            "getCandleHistory", "max_candles_per_request"
        )
        effective_max = int(max_candles) if max_candles is not None else 1000
        if start is None and end is None:
            now = utc_now()
            # Pad lookback across weekend closures without exceeding max_candles_per_request.
            weekend_pad_bars = (48 * 60) // tf_minutes
            lookback_bars = min(effective_max, max(count, count + weekend_pad_bars))
            from_ts = now - timedelta(minutes=tf_minutes * lookback_bars)
            to_ts: datetime | None = now
            req_count: int | None = None
        else:
            from_ts = start or (utc_now() - timedelta(minutes=tf_minutes * count))
            to_ts = end
            req_count = None if end else count

        try:
            raw = await self._rest.get_candles(
                self._rest.instrument_spec.instrument,
                timeframe,
                from_ts=from_ts,
                to_ts=to_ts,
                count=req_count,
                price_type="bid",
            )
        except Exception:
            if start is None and end is None:
                try:
                    compact_bars = min(count, 80)
                    retry_now = utc_now()
                    raw = await self._rest.get_candles(
                        self._rest.instrument_spec.instrument,
                        timeframe,
                        from_ts=retry_now - timedelta(minutes=tf_minutes * compact_bars),
                        to_ts=retry_now,
                        count=None,
                        price_type="bid",
                    )
                except Exception:
                    if cached is not None and (time.monotonic() - cached[0]) < ttl * 5:
                        logger.warning(
                            "exness_candles_fallback_cache timeframe=%s count=%s",
                            timeframe,
                            count,
                        )
                        return cached[2]
                    raise
            else:
                raise

        digits = self._rest.instrument_spec.point_digits
        by_time: dict[int, TradingCandle] = {}
        for c in raw:
            raw_time = c.get("time") if "time" in c else c.get("timestamp")
            ts = int(_parse_timestamp(raw_time).timestamp())
            by_time[ts] = TradingCandle(
                time=ts,
                open=fmt_price(parse_decimal(c["open"], name="open"), digits),
                high=fmt_price(parse_decimal(c["high"], name="high"), digits),
                low=fmt_price(parse_decimal(c["low"], name="low"), digits),
                close=fmt_price(parse_decimal(c["close"], name="close"), digits),
                volume=str(c["volume"]) if c.get("volume") is not None else None,
            )
        items = [by_time[ts] for ts in sorted(by_time)]
        if start is None and end is None and len(items) > count:
            items = items[-count:]
        resp = TradingCandlesResponse(
            instrument=self._rest.instrument_spec.instrument,
            timeframe=timeframe,
            source="exness_rest",
            items=items,
        )
        if start is None and end is None and items:
            self._candles_cache[cache_key] = (time.monotonic(), utc_now().timestamp(), resp)
        return resp

    def _position_contract_size(self, pos_instrument: str, currency: str) -> Decimal:
        spec = self._rest.instrument_spec
        if pos_instrument and pos_instrument.upper() == spec.instrument.upper():
            return spec.contract_size
        profile = get_instrument_profile(pos_instrument or spec.instrument)
        acct_type = "standard_cent" if currency in CENT_ACCOUNT_CURRENCIES else "standard"
        return profile.effective_contract_size(acct_type)

    async def list_positions(self, quote: TickSnapshot | None) -> list[TradingPosition]:
        snap = await self._get_snapshot_cached()
        digits = self._rest.instrument_spec.point_digits
        currency = self._account_currency()
        rate = self._account_rate(currency)
        sltp_by_pos: dict[str, dict[str, Any]] = {}
        for o in snap.get("orders") or []:
            if o.get("order_type") == "sltp" and o.get("position_id"):
                sltp_by_pos[str(o["position_id"])] = o

        out: list[TradingPosition] = []
        for p in snap.get("positions") or []:
            pid = str(p["position_id"])
            pos_inst_raw = str(p.get("instrument", ""))
            pos_spec = self._known_spec(pos_inst_raw)
            pos_digits = (
                pos_spec.point_digits
                if pos_spec is not None
                else get_instrument_profile(pos_inst_raw).point_digits
                if is_supported_instrument(pos_inst_raw)
                else digits
            )
            side = str(p["direction"])
            vol = parse_decimal(p["volume"], name="volume")
            open_p = parse_decimal(p["open_price"], name="open_price")
            swap = parse_decimal(p.get("swap", "0"), name="swap")
            cur_p = open_p
            pos_quote = quote
            same_instrument = (
                quote is not None and str(p["instrument"]).upper() == quote.instrument.upper()
            )
            if not same_instrument and not self._is_active_symbol(pos_inst_raw):
                # Multi-instrument live: value the position at its OWN symbol quote.
                pos_quote = self._own_quote(pos_inst_raw)
                same_instrument = pos_quote is not None
            if pos_quote is not None and same_instrument:
                cur_p = pos_quote.bid if side == "buy" else pos_quote.ask
            contract = (
                pos_spec.contract_size
                if pos_spec is not None
                else self._position_contract_size(pos_inst_raw, currency)
            )
            pnl = (
                vol * (cur_p - open_p) * contract
                if side == "buy"
                else vol * (open_p - cur_p) * contract
            )
            sltp = sltp_by_pos.get(pid, {})
            raw_margin = (
                p.get("used_margin") if p.get("used_margin") is not None else p.get("margin")
            )
            if raw_margin is not None:
                used_margin_str = fmt_money(parse_decimal(raw_margin, name="used_margin"))
            elif rate is not None:
                acct_lev = Decimal(
                    _parse_leverage_int(self._rest._account_settings.get("leverage", "1:200"))
                )
                used_margin_str = fmt_money(((vol * contract * open_p) / acct_lev) * rate)
            else:
                used_margin_str = "0.00"
            out.append(
                TradingPosition(
                    id=pid,
                    mode="real",
                    instrument=str(p["instrument"]),
                    side=side,  # type: ignore[arg-type]
                    volume=fmt_lot(vol),
                    openPrice=fmt_price(open_p, pos_digits),
                    currentPrice=fmt_price(cur_p, pos_digits),
                    stopLoss=str(sltp["stop_loss_price"])
                    if sltp.get("stop_loss_price") is not None
                    else None,
                    takeProfit=str(sltp["take_profit_price"])
                    if sltp.get("take_profit_price") is not None
                    else None,
                    floatingPnl=(
                        fmt_money(pnl * rate + swap)
                        if rate is not None and same_instrument
                        else None
                    ),
                    commission=fmt_money(
                        parse_decimal(p.get("commission", "0"), name="commission")
                    ),
                    swap=fmt_money(swap),
                    usedMargin=used_margin_str,
                    sltpOrderId=str(sltp["order_id"]) if sltp.get("order_id") else None,
                    comment=str(p["comment"]) if p.get("comment") is not None else None,
                    openedAt=_parse_timestamp(p.get("create_time")),
                )
            )
        return out

    def _pro_deviation(self, symbol: str) -> int | None:
        if self.deviation_provider is None:
            return None
        if not is_requote_execution_symbol(self.account_type, symbol):
            return None
        try:
            return self.deviation_provider(symbol)
        except Exception as exc:  # deviation is best effort; the broker default applies
            logger.warning("Pro deviation lookup failed for %s: %s", symbol, exc)
            return None

    @staticmethod
    def _requote_ack(client_request_id: str, message: str) -> TradingOperationAck:
        return TradingOperationAck(
            operationId=client_request_id,
            clientRequestId=client_request_id,
            status="rejected",
            mode="real",
            message=f"{REQUOTE_REASON_CODE}: {message}",
            reasonCode=REQUOTE_REASON_CODE,
        )

    async def open_position(
        self,
        req: TradingOpenPositionRequest,
        quote: TickSnapshot,
        client_request_id: str,
    ) -> TradingOperationAck:
        spec = self.order_spec(req.instrument)
        cross = not self._is_active_symbol(req.instrument)
        if cross:
            # Non-active symbol: the quote, volume and SL are checked against THIS symbol's
            # broker spec before anything is sent (never the active symbol's).
            self._check_quote_symbol(spec, quote)
            self.check_volume(spec, req.volume)
        price = None
        if spec.exec_mode == "instant":
            price = fmt_price(quote.ask if req.side == "buy" else quote.bid, spec.point_digits)
        deviation = req.deviation_points
        if deviation is None:
            deviation = self._pro_deviation(spec.instrument)
        try:
            ack = await self._rest.open_position(
                instrument=spec.instrument,
                side=req.side,
                volume=req.volume,
                price=price,
                stop_loss_price=quantize_request_price(req.stop_loss, spec.point_digits),
                take_profit_price=quantize_request_price(req.take_profit, spec.point_digits),
                deviation=deviation,
                comment=req.comment,
                idempotency_key=client_request_id,
            )
        except ExnessError as exc:
            if not is_requote_error(exc):
                raise
            # Never chase a requote on entry: the AI re-evaluates with the new price next cycle.
            logger.warning(
                "exness_open_requote cid=%s instrument=%s price=%s deviation=%s",
                client_request_id, spec.instrument, price, deviation,
            )
            self.invalidate_cache()
            return self._requote_ack(
                client_request_id,
                "harga berubah saat open (instant execution); tidak di-retry, "
                "AI mengevaluasi ulang di siklus berikutnya",
            )
        self.invalidate_cache()
        if is_requote_ack(ack):
            logger.warning("exness_open_requote_ack cid=%s", client_request_id)
            return self._requote_ack(
                client_request_id, str(ack.get("message") or "harga berubah saat open")
            )
        ack_status = str(ack.get("status") or "accepted").lower()
        if ack_status in ("accepted", "pending", "processing") and not ack.get("position_id"):
            resolved = await self._await_operation(
                operation_id=str(ack.get("operation_id") or ""),
                client_request_id=client_request_id,
            )
            if resolved is not None:
                if is_requote_ack(resolved):
                    logger.warning("exness_open_requote_ws cid=%s", client_request_id)
                    return self._requote_ack(
                        client_request_id,
                        str(resolved.get("message") or "harga berubah saat open"),
                    )
                res_status = str(resolved.get("status") or "").lower()
                if res_status in ("success", "completed"):
                    resolved = {**resolved, "status": "confirmed"}
                ack = {**ack, **resolved}
        final_status = _normalize_op_status(ack.get("status"))
        return TradingOperationAck(
            operationId=str(ack.get("operation_id") or client_request_id),
            clientRequestId=str(ack.get("client_request_id") or client_request_id),
            status=final_status,  # type: ignore[arg-type]
            mode="real",
            message=_ack_message(ack),
            positionId=str(ack["position_id"]) if ack.get("position_id") else None,
            orderId=str(ack["order_id"]) if ack.get("order_id") else None,
        )

    async def _position_symbol(self, position_id: str) -> str | None:
        snapshot = await self._get_snapshot_cached()
        position = next(
            (
                p
                for p in snapshot.get("positions") or []
                if str(p.get("position_id")) == position_id
            ),
            None,
        )
        return str(position.get("instrument") or "") or None if position is not None else None

    async def _order_symbol(self, order_id: str) -> str | None:
        """Docs (Order): an SLTP order may leave out ``instrument``, then it is the position's."""
        snap = await self._get_snapshot_cached()
        for o in snap.get("orders") or []:
            if str(o.get("order_id")) == order_id:
                return str(o.get("instrument") or "") or (
                    await self._position_symbol(str(o.get("position_id") or ""))
                )
        return None

    async def _finish(self, ack: dict[str, Any], client_request_id: str) -> dict[str, Any]:
        """The final result of an accepted request. The ACK only says that it was received."""
        status = str(ack.get("status") or "accepted").lower()
        if status not in ("accepted", "pending", "processing"):
            return ack
        resolved = await self._await_operation(
            operation_id=str(ack.get("operation_id") or ""), client_request_id=client_request_id
        )
        if resolved is None:
            return ack
        if str(resolved.get("status") or "").lower() in ("success", "completed"):
            resolved = {**resolved, "status": "confirmed"}
        return {**ack, **resolved}

    async def _close_price(self, position_id: str, quote: TickSnapshot | None) -> str | None:
        """Instant-execution close price: the position's OWN symbol quote (stream only),
        formatted with that symbol's digits. Docs (close-position): ``price`` applies to
        instant execution; market execution ignores it, so None is sent there."""
        if quote is None or quote.source != "exness_ws":
            return None
        snapshot = await self._get_snapshot_cached()
        position = next(
            (
                p
                for p in snapshot.get("positions") or []
                if str(p.get("position_id")) == position_id
            ),
            None,
        )
        if position is None:
            return None
        pos_symbol = str(position.get("instrument") or "")
        spec = self._known_spec(pos_symbol)
        if spec is None or spec.exec_mode != "instant":
            return None
        if not is_supported_instrument(quote.instrument) or normalize_instrument(
            quote.instrument
        ) != normalize_instrument(pos_symbol):
            return None
        return fmt_price(
            quote.bid if position["direction"] == "buy" else quote.ask, spec.point_digits
        )

    async def close_position(
        self,
        position_id: str,
        volume: Decimal | None,
        quote: TickSnapshot | None,
        client_request_id: str,
    ) -> TradingOperationAck:
        """Close (fully or partially). On requote retry at most 2x with a widening deviation.

        Deviation and re-price use the POSITION's own symbol (multi-instrument live)."""
        pos_symbol = await self._position_symbol(position_id)
        spec = self._known_spec(pos_symbol) if pos_symbol else self._rest.instrument_spec
        if spec is None:
            spec = self._rest.instrument_spec
            pos_symbol = pos_symbol or spec.instrument
            base_dev = None  # unknown spec: broker default deviation, no price
        else:
            pos_symbol = pos_symbol or spec.instrument
            base_dev = self._pro_deviation(spec.instrument)
        spread_pts = quote.spread_points if quote is not None else None
        deviations: list[int | None] = [base_dev, *close_retry_deviations(base_dev, spread_pts)]
        last_requote = ""
        ack: dict[str, Any] = {}
        cur_quote = quote
        for attempt, deviation in enumerate(deviations):
            if attempt > 0:
                fresh = self._own_quote(pos_symbol)
                if fresh is not None:
                    cur_quote = fresh
                self.invalidate_cache()
            price = await self._close_price(position_id, cur_quote)
            idem = client_request_id if attempt == 0 else f"{client_request_id}-rq{attempt}"
            logger.info(
                "exness_close_attempt cid=%s position=%s attempt=%d price=%s deviation=%s",
                client_request_id, position_id, attempt + 1, price, deviation,
            )
            try:
                ack = await self._rest.close_position(
                    position_id,
                    volume=fmt_lot(volume) if volume is not None else None,
                    price=price,
                    deviation=deviation,
                    idempotency_key=idem,
                )
            except ExnessError as exc:
                if not is_requote_error(exc) or attempt == len(deviations) - 1:
                    self.invalidate_cache()
                    raise
                last_requote = exc.error_message or str(exc)
                logger.warning(
                    "exness_close_requote cid=%s position=%s attempt=%d deviation=%s: %s",
                    client_request_id, position_id, attempt + 1, deviation, last_requote,
                )
                continue
            ack = await self._finish(ack, idem)
            if is_requote_ack(ack) and attempt < len(deviations) - 1:
                last_requote = str(ack.get("message") or "requote")
                logger.warning(
                    "exness_close_requote_ack cid=%s position=%s attempt=%d deviation=%s",
                    client_request_id, position_id, attempt + 1, deviation,
                )
                continue
            break
        self.invalidate_cache()
        if is_requote_ack(ack):
            return self._requote_ack(
                client_request_id, last_requote or "harga berubah saat close"
            )
        final_status = _normalize_op_status(ack.get("status"))
        return TradingOperationAck(
            operationId=str(ack.get("operation_id") or client_request_id),
            clientRequestId=client_request_id,
            status=final_status,  # type: ignore[arg-type]
            mode="real",
            message=_ack_message(ack),
            positionId=position_id,
        )

    async def close_by(
        self, position_id: str, other_id: str, client_request_id: str
    ) -> TradingOperationAck:
        """Docs (close-position): ``close_by_position_id`` closes against an opposite position."""
        ack = await self._rest.close_position(
            position_id, close_by_position_id=other_id, idempotency_key=client_request_id
        )
        ack = await self._finish(ack, client_request_id)
        self.invalidate_cache()
        final_status = _normalize_op_status(ack.get("status"))
        return TradingOperationAck(
            operationId=str(ack.get("operation_id") or client_request_id),
            clientRequestId=client_request_id,
            status=final_status,  # type: ignore[arg-type]
            mode="real",
            message=_ack_message(ack),
            positionId=position_id,
        )

    async def list_orders_history(
        self, limit: int = 50, cursor: str | None = None
    ) -> TradingOrdersHistoryResponse:
        """Filled, cancelled and rejected orders, newest first (Exness sends oldest first)."""
        async with self._history_lock:
            if cursor is None and time.monotonic() - self._past_orders_read > 15.0:
                await self._read_past_orders()
        rows = sorted(
            self._past_orders.values(), key=lambda o: (o.finished_at, o.id), reverse=True
        )
        start = 0
        if cursor:
            start = next((i + 1 for i, o in enumerate(rows) if o.id == cursor), len(rows))
        page = rows[start : start + limit]
        more = len(rows) > start + limit
        return TradingOrdersHistoryResponse(items=page, nextCursor=page[-1].id if more else None)

    async def _read_past_orders(self) -> None:
        now = utc_now()
        oldest = now - self._rest.history_window("getOrdersHistory")
        since = oldest
        if self._past_orders:
            newest = max(o.finished_at for o in self._past_orders.values())
            since = min(max(oldest, newest - DEAL_OVERLAP), now - DEAL_OVERLAP)
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            page = await self._rest.get_orders_history(from_ts=since, cursor=cursor, limit=200)
            for row in page.get("items") or []:
                o = row.get("order") or {}
                if not o.get("order_id"):
                    continue
                item = TradingOrderHistoryItem(
                    id=str(o["order_id"]),
                    positionId=_opt_text(o.get("position_id")),
                    orderType=str(o.get("order_type") or ""),
                    state=str(o.get("state") or ""),
                    side=o.get("direction"),
                    instrument=_opt_text(o.get("instrument")),
                    volume=_opt_text(o.get("volume")),
                    price=_opt_text(o.get("price")),
                    stopLoss=_opt_text(o.get("stop_loss_price")),
                    takeProfit=_opt_text(o.get("take_profit_price")),
                    reason=_opt_text(o.get("reason")),
                    createdAt=_parse_timestamp(o.get("create_time")),
                    finishedAt=_parse_timestamp(row.get("event_time") or o.get("update_time")),
                )
                self._past_orders[item.id] = item
            cursor = page.get("next_cursor")
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
        self._past_orders = {k: o for k, o in self._past_orders.items() if o.finished_at >= oldest}
        self._past_orders_read = time.monotonic()

    async def list_orders(self) -> list[TradingOrder]:
        snap = await self._get_snapshot_cached()
        symbols = {
            str(p.get("position_id")): p.get("instrument") for p in snap.get("positions") or []
        }
        out: list[TradingOrder] = []
        for o in snap.get("orders") or []:
            otype = str(o.get("order_type", "limit"))
            if otype not in ("limit", "stop", "sltp"):
                continue
            out.append(
                TradingOrder(
                    id=str(o["order_id"]),
                    mode="real",
                    positionId=str(o["position_id"]) if o.get("position_id") else None,
                    instrument=str(
                        o.get("instrument")
                        or symbols.get(str(o.get("position_id")))
                        or self._rest.instrument_spec.instrument
                    ),
                    orderType=otype,  # type: ignore[arg-type]
                    state=o.get("state", "placed"),
                    side=o.get("direction"),
                    volume=str(o["volume"]) if o.get("volume") is not None else None,
                    price=str(o["price"]) if o.get("price") is not None else None,
                    stopLoss=str(o["stop_loss_price"])
                    if o.get("stop_loss_price") is not None
                    else None,
                    takeProfit=str(o["take_profit_price"])
                    if o.get("take_profit_price") is not None
                    else None,
                    createdAt=_parse_timestamp(o.get("create_time")),
                    updatedAt=_parse_timestamp(o["update_time"]) if o.get("update_time") else None,
                )
            )
        return out

    async def place_order(
        self,
        req: TradingPlaceOrderRequest,
        quote: TickSnapshot,
        client_request_id: str,
    ) -> TradingOperationAck:
        if req.order_type == "sltp":
            # SLTP attaches to a position (docs: position_id only); digits of its symbol.
            pos_symbol = await self._position_symbol(str(req.position_id or ""))
            spec = self._known_spec(pos_symbol) or self._rest.instrument_spec
            if pos_symbol and self._known_spec(pos_symbol) is None:
                raise ValueError(f"SYMBOL_SPEC_MISSING:{pos_symbol}")
        else:
            spec = self.order_spec(req.instrument)
            if not self._is_active_symbol(req.instrument):
                self._check_quote_symbol(spec, quote)
        ack = await self._rest.place_pending_order(
            order_type=req.order_type,
            instrument=spec.instrument,
            side=req.side,
            volume=req.volume,
            price=quantize_request_price(req.price, spec.point_digits),
            position_id=req.position_id,
            stop_loss_price=quantize_request_price(req.stop_loss, spec.point_digits),
            take_profit_price=quantize_request_price(req.take_profit, spec.point_digits),
            comment=req.comment,
            idempotency_key=client_request_id,
        )
        self.invalidate_cache()
        if not ack.get("order_id"):
            ack = await self._finish(ack, client_request_id)
        final_status = _normalize_op_status(ack.get("status"))
        return TradingOperationAck(
            operationId=str(ack.get("operation_id") or client_request_id),
            clientRequestId=str(ack.get("client_request_id") or client_request_id),
            status=final_status,  # type: ignore[arg-type]
            mode="real",
            message=_ack_message(ack),
            orderId=str(ack["order_id"]) if ack.get("order_id") else None,
            positionId=str(ack["position_id"]) if ack.get("position_id") else None,
        )

    async def modify_order(
        self,
        order_id: str,
        req: TradingModifyOrderRequest,
        client_request_id: str,
    ) -> TradingOperationAck:
        clear_sl = "stop_loss" in req.model_fields_set and req.stop_loss is None
        clear_tp = "take_profit" in req.model_fields_set and req.take_profit is None
        order_symbol = await self._order_symbol(order_id)
        spec = self._known_spec(order_symbol) if order_symbol else self._rest.instrument_spec
        if spec is None:
            raise ValueError(f"SYMBOL_SPEC_MISSING:{order_symbol}")
        ack = await self._rest.modify_order(
            order_id,
            price=quantize_request_price(req.price, spec.point_digits),
            stop_loss_price=quantize_request_price(req.stop_loss, spec.point_digits),
            take_profit_price=quantize_request_price(req.take_profit, spec.point_digits),
            clear_sl=clear_sl,
            clear_tp=clear_tp,
            idempotency_key=client_request_id,
        )
        ack = await self._finish(ack, client_request_id)
        self.invalidate_cache()
        return TradingOperationAck(
            operationId=str(ack.get("operation_id") or client_request_id),
            clientRequestId=str(ack.get("client_request_id") or client_request_id),
            status=_normalize_op_status(ack.get("status")),  # type: ignore[arg-type]
            mode="real",
            message=_ack_message(ack),
            orderId=order_id,
        )

    async def cancel_order(
        self,
        order_id: str,
        client_request_id: str,
    ) -> TradingOperationAck:
        ack = await self._rest.cancel_order(order_id, idempotency_key=client_request_id)
        ack = await self._finish(ack, client_request_id)
        self.invalidate_cache()
        return TradingOperationAck(
            operationId=str(ack.get("operation_id") or client_request_id),
            clientRequestId=str(ack.get("client_request_id") or client_request_id),
            status=_normalize_op_status(ack.get("status")),  # type: ignore[arg-type]
            mode="real",
            message=_ack_message(ack),
            orderId=order_id,
        )

    async def list_history(
        self,
        limit: int = 50,
        cursor: str | None = None,
        kind: str = "all",
    ) -> TradingHistoryResponse:
        """Newest first. Exness returns deals from old to new, so the window is read once, kept
        here and brought up to date with the deals after the newest known one."""
        if cursor is None or self._deals_synced is False:
            await self._refresh_history()
        before = _parse_history_cursor(cursor) if cursor else None
        hints = self.history_hint_provider() if self.history_hint_provider is not None else None
        rows = sorted(self._deals.values(), key=lambda r: r[:2], reverse=True)
        # Exness reports the closing deal of a SELL position as a BUY deal (and vice versa).
        items = annotate_history(
            [r[2] for r in rows], close_side_is_position_side=False, hints=hints
        )
        page: list[TradingHistoryItem] = []
        last: tuple[int, int] | None = None
        next_cursor: str | None = None
        for (ts_us, seq, _), item in zip(rows, items, strict=True):
            if before is not None and (ts_us, seq) >= before:
                continue
            if kind == "close" and item.kind not in ("close", "sl", "tp", "stop_out"):
                continue
            if kind not in ("", "all", "close") and item.kind != kind:
                continue
            if len(page) == limit and last is not None:
                next_cursor = f"{last[0]}_{last[1]}"
                break
            page.append(item)
            last = (ts_us, seq)
        return TradingHistoryResponse(mode="real", items=page, nextCursor=next_cursor)

    async def _refresh_history(self) -> None:
        """Read the deals after the newest known one, at most every 15 seconds."""
        async with self._history_lock:
            read_at = self._history_cache.get("read")
            if read_at is not None and time.monotonic() - read_at < 15.0:
                return
            now = utc_now()
            oldest = now - self._rest.history_window("getDealsHistory")
            since = oldest
            if self._deals:
                newest = datetime.fromtimestamp(
                    max(r[0] for r in self._deals.values()) / 1_000_000, UTC
                )
                since = min(max(oldest, newest - DEAL_OVERLAP), now - DEAL_OVERLAP)
            cursor: str | None = None
            seen: set[str] = set()
            try:
                while True:
                    # Account-wide (docs: ``instrument`` filter is optional): a closing deal of a
                    # bot position on another symbol must be visible.
                    page = await self._rest.get_deals_history(
                        from_ts=since, cursor=cursor, limit=200
                    )
                    self._keep_deals(page)
                    cursor = page.get("next_cursor")
                    if not cursor or cursor in seen:
                        break
                    seen.add(cursor)
            except ExnessRateLimitError:
                if read_at is None or time.monotonic() - read_at >= 120.0:
                    raise
                logger.warning("exness_history_fallback_cache")
                return
            await self._read_close_reasons()
            cut = int(round(oldest.timestamp() * 1_000_000))
            self._deals = {k: r for k, r in self._deals.items() if r[0] >= cut}
            self._reason_known = {k: v for k, v in self._reason_known.items() if k in self._deals}
            self._deals_synced = True
            self._history_cache["read"] = time.monotonic()

    async def _read_close_reasons(self) -> None:
        """Docs: a deal is only ``open`` or ``close``. That a Stop Loss, Take Profit or stop out
        closed the position stands in ``reason`` of the order behind the deal."""
        ask = {
            i.id: i for _, _, i in self._deals.values()
            if i.kind == "close" and i.order_id and not i.reason and i.id not in self._reason_known
        }
        if not ask:
            return
        oldest = utc_now() - self._rest.history_window("getOrdersHistory")
        since = max(min(i.timestamp for i in ask.values()) - DEAL_OVERLAP, oldest)
        reasons: dict[str, str] = {}
        cursor: str | None = None
        seen: set[str] = set()
        try:
            while True:
                page = await self._rest.get_orders_history(from_ts=since, cursor=cursor, limit=200)
                for row in page.get("items") or []:
                    order = row.get("order") or {}
                    reasons[str(order.get("order_id"))] = str(order.get("reason") or "")
                cursor = page.get("next_cursor")
                if not cursor or cursor in seen:
                    break
                seen.add(cursor)
        except (ExnessError, httpx.HTTPError, ValueError) as exc:
            logger.warning("Exness order history unreadable, close reasons unknown: %s", exc)
            return
        settled = int(round((utc_now() - DEAL_OVERLAP).timestamp() * 1_000_000))
        for item in ask.values():
            ts_us, seq, _ = self._deals[item.id]
            kind = CLOSE_REASONS.get(reasons.get(str(item.order_id), ""))
            if kind is not None:
                self._deals[item.id] = (ts_us, seq, item.model_copy(update={"kind": kind}))
            if str(item.order_id) in reasons or ts_us < settled:
                self._reason_known[item.id] = kind

    def _keep_deals(self, page: dict[str, Any]) -> None:
        currency = self._account_currency()
        for d in _history_deals(page):
            item = self._history_item(d, currency)
            if item is None:
                continue
            if item.kind == "close" and (kind := self._reason_known.get(item.id)) is not None:
                item = item.model_copy(update={"kind": kind})
            known = self._deals.get(item.id)
            seq = known[1] if known is not None else next(self._deal_seq)
            ts_us = int(round(item.timestamp.timestamp() * 1_000_000))
            self._deals[item.id] = (ts_us, seq, item)

    def _history_item(self, d: dict[str, Any], currency: str) -> TradingHistoryItem | None:
        raw_kind = str(d.get("type") or "close").strip().lower()
        if raw_kind in (
            "open",
            "close",
            "sl",
            "tp",
            "stop_out",
            "balance",
            "swap_fee",
            "commission",
            "cancelled",
            "rejected",
        ):
            mapped_kind = raw_kind
        elif raw_kind == "admin_fee":
            mapped_kind = "commission"  # charged for a position, not a deposit or withdrawal
        elif "stop_out" in raw_kind or "stopout" in raw_kind:
            mapped_kind = "stop_out"
        elif "take_profit" in raw_kind or "takeprofit" in raw_kind or raw_kind == "tp_close":
            mapped_kind = "tp"
        elif "stop_loss" in raw_kind or "stoploss" in raw_kind or raw_kind == "sl_close":
            mapped_kind = "sl"
        elif "close" in raw_kind:
            mapped_kind = "close"
        else:
            mapped_kind = "balance"
        raw_price = str(d["price"]) if d.get("price") is not None else None
        raw_reason = str(
            d.get("reason") or d.get("close_reason") or d.get("comment") or ""
        ).strip() or None
        try:
            profit, commission, swap = _deal_money(d, currency)
        except ValueError as exc:
            logger.warning("Skipping Exness deal with unsupported monetary data: %s", exc)
            return None
        timestamp = _parse_timestamp(d.get("event_time") or d.get("create_time"))
        deal_id = d.get("deal_id") or d.get("id")
        return TradingHistoryItem(
            id=str(deal_id or uuid.uuid5(uuid.NAMESPACE_OID, json.dumps(d, sort_keys=True)).hex),
            mode="real",
            kind=mapped_kind,  # type: ignore[arg-type]
            positionId=str(d["position_id"]) if d.get("position_id") else None,
            orderId=str(d["order_id"]) if d.get("order_id") else None,
            instrument=str(d.get("instrument") or self._rest.instrument_spec.instrument),
            side=d.get("direction"),
            volume=str(d.get("volume", "0.00")),
            entryPrice=raw_price if mapped_kind == "open" else None,
            exitPrice=raw_price if mapped_kind in ("close", "sl", "tp", "stop_out") else None,
            commission=fmt_money(commission),
            swap=fmt_money(swap),
            netPnl=fmt_money(profit - commission + swap),
            reason=raw_reason,
            timestamp=timestamp,
        )


def _opt_text(value: Any) -> str | None:
    return str(value) if value not in (None, "") else None


def _parse_history_cursor(cursor: str) -> tuple[int, int]:
    try:
        ts, seq = cursor.split("_")
        ts_us = int(round(float(ts) * 1_000_000)) if "." in ts else int(ts)
        return ts_us, int(seq)
    except ValueError:
        raise ExnessError(
            "Unknown history cursor", http_status=400, code=3007,
            error_message="REQUEST_INVALID_CURSOR",
        ) from None
