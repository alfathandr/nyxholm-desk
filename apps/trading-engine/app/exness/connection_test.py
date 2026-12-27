"""Read-only Exness account connection test used by the Gateway account registry.

Builds a throw-away ``ExnessRestClient`` with the supplied credentials and performs only
read-only calls: host discovery, limits, account settings, trading-state snapshot, instrument
list, per-symbol trading conditions and one small candle read. It never touches order or
position endpoints. Secrets are never logged or echoed back.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx

from app.domain import parse_decimal, utc_now
from app.exness.client import (
    ExnessRestClient,
    _parse_leverage_int,
    detect_account_type,
)
from app.exness.errors import (
    ExnessAuthError,
    ExnessError,
    ExnessRateLimitError,
)
from app.exness.signing import load_ed25519_private_key
from app.instruments import (
    SUPPORTED_INSTRUMENTS,
    get_instrument_profile,
    is_supported_instrument,
    normalize_instrument,
)
from app.strategies.runtime_vars import fallback_roundtrip_commission_usd, resolve_profile_key

logger = logging.getLogger("nyxholm.trading.exness.connection_test")

DEFAULT_TEST_TIMEOUT_SECONDS = 45.0
MAX_SPEC_SYMBOLS = 12
# Margin call / stop out defaults by Exness account profile when the broker omits them.
_LEVEL_DEFAULTS: dict[str, tuple[str, str]] = {
    "standard_cent": ("60", "0"),
    "standard": ("60", "0"),
    "pro": ("30", "0"),
    "raw_spread": ("30", "0"),
    "zero": ("30", "0"),
}


def _dec_str(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.normalize(), "f")


def _settings_level(settings: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        raw = settings.get(key)
        if raw is None or not str(raw).strip():
            continue
        try:
            return _dec_str(parse_decimal(str(raw).strip().rstrip("%")))
        except ValueError:
            continue
    return None


def margin_levels(settings: dict[str, Any], account_type: str) -> tuple[str, str]:
    """(marginCallPct, stopOutPct): broker settings first, else profile defaults."""
    mc_default, so_default = _LEVEL_DEFAULTS.get(account_type, _LEVEL_DEFAULTS["standard"])
    mc = _settings_level(settings, "margin_call_level", "margin_call", "marginCallLevel")
    so = _settings_level(settings, "stopout_level", "stop_out_level", "stopOutLevel")
    return mc or mc_default, so or so_default


def tradable_broker_symbols(available: list[str]) -> list[str]:
    """Broker symbols (with their real suffixes) that map to an instrument the engine trades."""
    out: list[str] = []
    for canon in SUPPORTED_INSTRUMENTS:
        for sym in available:
            if (
                sym not in out
                and is_supported_instrument(sym)
                and normalize_instrument(sym) == canon
            ):
                out.append(sym)
    return out


def build_symbol_spec(
    spec: Any,
    *,
    account_type: str,
    currency: str,
    margin_call_pct: str,
    stop_out_pct: str,
) -> dict[str, Any]:
    """Public per-symbol spec dict (shared by test-connection and the active symbols API)."""
    profile = get_instrument_profile(spec.instrument)
    tick_size = spec.tick_size or (Decimal(1).scaleb(-spec.point_digits))
    tick_value = spec.tick_value or (tick_size * spec.contract_size)
    profile_key = resolve_profile_key(account_type, spec.instrument, currency)
    if spec.commission_roundtrip is not None:
        commission_rt = spec.commission_roundtrip
        commission_source = "live"
    else:
        commission_rt = fallback_roundtrip_commission_usd(profile_key, spec.instrument)
        commission_source = "fallback"
    quote_ccy = spec.profit_currency or profile.symbol[3:]
    return {
        "symbol": spec.instrument,
        "symbolName": spec.instrument,
        "canonical": profile.symbol,
        "displayName": profile.display_name,
        "currency": quote_ccy,
        "contractSize": _dec_str(spec.contract_size),
        "tickSize": _dec_str(tick_size),
        "tickValue": _dec_str(tick_value),
        "digits": spec.point_digits,
        "minLot": _dec_str(spec.volume_min),
        "maxLot": _dec_str(spec.volume_max),
        "lotStep": _dec_str(spec.volume_step),
        "executionMode": spec.exec_mode if spec.exec_mode in ("market", "instant") else "market",
        "tradeMode": spec.trade_mode,
        "commissionPerLot": _dec_str(commission_rt),
        "commissionBasis": "round_trip_usd_per_lot",
        "commissionSource": commission_source,
        "marginCallPct": margin_call_pct,
        "stopOutPct": stop_out_pct,
    }


def _failure(message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "message": message,
        "currency": "",
        "leverage": 0,
        "balance": None,
        "equity": None,
        "detectedAccountType": "",
        "symbols": [],
        "specs": [],
    }


def _validate_request(
    account_id: str, api_key: str, api_secret: str, discovery_base_url: str
) -> str | None:
    if not account_id or not account_id.isdigit():
        return "Account ID harus berupa angka."
    if not api_key:
        return "API key kosong."
    if not api_secret:
        return "API secret kosong."
    if not discovery_base_url.startswith(("https://", "http://")):
        return "Discovery URL tidak valid (harus diawali https://)."
    return None


async def _run_probe(
    client: ExnessRestClient, account_id: str, hint: str
) -> dict[str, Any]:
    started = time.monotonic()
    discovery = await client._request(  # noqa: SLF001 - need the raw body for the id check
        "GET",
        "/v1/trading/access-point",
        api_operation_id="getAccessPoint",
        query={"account_id": account_id},
        use_discovery_host=True,
    )
    reported = str(discovery.get("account_id") or "").strip()
    if reported and reported != account_id:
        return _failure(
            "Account ID tidak cocok: API key ini terdaftar untuk akun lain. "
            "Periksa kembali Account ID."
        )
    access_point = str(discovery.get("access_point") or "").rstrip("/")
    if not access_point.startswith(("https://", "http://")):
        return _failure("Server discovery Exness tidak mengembalikan access point yang valid.")
    client.access_point = access_point

    try:
        await client.fetch_limits()
    except (ExnessAuthError, ExnessRateLimitError):
        raise
    except ExnessError as exc:
        logger.info("Connection test: limits unavailable (%s); using local defaults", exc.code)

    details = await client.get_account_details()
    reported = str(details.get("account_id") or details.get("accountId") or "").strip()
    if reported and reported != account_id:
        return _failure(
            "Account ID tidak cocok dengan data akun dari Exness. Periksa kembali Account ID."
        )
    settings = dict(client._account_settings)  # noqa: SLF001
    currency = str(settings.get("currency") or "").strip().upper()
    leverage = _parse_leverage_int(settings.get("leverage")) if settings.get("leverage") else 0

    snapshot = await client.get_trading_state_snapshot()
    acct = snapshot.get("account_state") if isinstance(snapshot, dict) else None
    acct = acct if isinstance(acct, dict) else {}
    balance = str(acct.get("balance")) if acct.get("balance") is not None else None
    equity = str(acct.get("equity")) if acct.get("equity") is not None else balance

    available = await client.list_instruments()
    tradable = tradable_broker_symbols(available)
    detected = detect_account_type(
        settings, hint, currency, tradable[0] if tradable else (available[0] if available else "")
    )
    mc, so = margin_levels(settings, detected)

    specs: list[dict[str, Any]] = []
    spec_errors = 0
    for sym in tradable[:MAX_SPEC_SYMBOLS]:
        try:
            spec, _ = await client.fetch_instrument_conditions(sym)
        except (ExnessAuthError, ExnessRateLimitError):
            raise
        except (ExnessError, ValueError) as exc:
            spec_errors += 1
            logger.info("Connection test: conditions for %s unavailable: %s", sym, exc)
            continue
        specs.append(
            build_symbol_spec(
                spec, account_type=detected, currency=currency,
                margin_call_pct=mc, stop_out_pct=so,
            )
        )

    candles_ok = False
    if tradable:
        now = utc_now()
        try:
            await client.get_candles(
                tradable[0], "M1", from_ts=now - timedelta(minutes=10), to_ts=now
            )
            candles_ok = True
        except (ExnessAuthError, ExnessRateLimitError):
            raise
        except ExnessError as exc:
            logger.info("Connection test: candle read failed: %s", exc.code)

    latency_ms = int((time.monotonic() - started) * 1000)
    if not tradable:
        message = (
            "Terhubung, tetapi akun ini tidak memiliki simbol yang didukung "
            f"({', '.join(SUPPORTED_INSTRUMENTS)})."
        )
    else:
        message = f"Terhubung ke Exness ({len(specs)} spesifikasi simbol dimuat"
        if spec_errors:
            message += f", {spec_errors} gagal"
        if not candles_ok:
            message += ", data candle belum tersedia"
        message += ")."
    return {
        "ok": True,
        "message": message,
        "currency": currency,
        "leverage": leverage,
        "balance": balance,
        "equity": equity,
        "detectedAccountType": detected,
        "marginCallPct": mc,
        "stopOutPct": so,
        "symbols": tradable,
        "allSymbolsCount": len(available),
        "specs": specs,
        "latencyMs": latency_ms,
    }


async def probe_exness_connection(
    *,
    account_id: str,
    api_key: str,
    api_secret: str,
    discovery_base_url: str,
    account_type_hint: str = "",
    proxy_url: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_seconds: float = DEFAULT_TEST_TIMEOUT_SECONDS,
    request_timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    """Run the read-only probe; always returns a result dict (``ok`` False on any failure)."""
    account_id = (account_id or "").strip()
    api_key = (api_key or "").strip()
    api_secret = (api_secret or "").strip()
    discovery = (discovery_base_url or "").strip().rstrip("/")
    hint = (account_type_hint or "").strip().lower()
    hint = "" if hint == "auto" else hint
    invalid = _validate_request(account_id, api_key, api_secret, discovery)
    if invalid:
        return _failure(invalid)
    try:
        private_key = load_ed25519_private_key(api_secret)
    except ValueError:
        return _failure(
            "Format API secret tidak valid (butuh kunci privat Ed25519 PEM atau 128 karakter hex)."
        )
    client = ExnessRestClient(
        discovery_base_url=discovery,
        api_key=api_key,
        private_key=private_key,
        account_id=account_id,
        proxy_url=proxy_url,
        timeout_seconds=request_timeout_seconds,
        transport=transport,
    )
    client.account_type_hint = hint
    try:
        return await asyncio.wait_for(
            _run_probe(client, account_id, hint), timeout=timeout_seconds
        )
    except TimeoutError:
        return _failure(
            f"Timeout: Exness tidak merespons dalam {int(timeout_seconds)} detik. Coba lagi."
        )
    except ExnessAuthError:
        return _failure(
            "Autentikasi gagal: API key atau API secret ditolak Exness. "
            "Pastikan pasangan kunci benar dan masih aktif."
        )
    except ExnessRateLimitError:
        return _failure("Batas request Exness tercapai. Tunggu sebentar lalu uji lagi.")
    except ExnessError as exc:
        if exc.http_status == 404 or exc.code == 2000:
            return _failure(
                "Account ID tidak ditemukan atau tidak cocok dengan API key. "
                "Periksa Account ID dan discovery URL."
            )
        return _failure(
            f"Exness menolak permintaan (HTTP {exc.http_status or '-'}, kode {exc.code or '-'})."
        )
    except httpx.TimeoutException:
        return _failure("Timeout jaringan saat menghubungi Exness. Coba lagi.")
    except httpx.HTTPError as exc:
        return _failure(
            f"Gagal terhubung ke server Exness (jaringan: {type(exc).__name__}). "
            "Periksa discovery URL dan egress proxy."
        )
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("Connection test parse failure: %s", type(exc).__name__)
        return _failure("Respons Exness tidak dapat dibaca. Coba lagi atau hubungi admin.")
    finally:
        await client.aclose()
