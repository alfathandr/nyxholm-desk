"""Trading account credential sources: Gateway account registry first, EXN_* secret files second.

The Gateway owns the encrypted Exness account registry. The engine asks it for the active
account's credentials over the peer-verified internal listener (same bridge URL and trust model
as ``/internal/trading/ai/advise`` and ``/internal/trading/notifications/event``). When the
registry has no active account (HTTP 404) the engine falls back to the legacy single-account
``EXN_*_FILE`` secrets, so existing deployments keep working unchanged.

Secrets never leave this module in logs, reprs or API responses.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx

from app.config import Settings

logger = logging.getLogger("nyxholm.trading.accounts")

CredentialSourceKind = Literal["gateway", "env"]
ENV_ACCOUNT_KEY_PREFIX = "env:"
_GATEWAY_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class CredentialSourceError(RuntimeError):
    """The Gateway account registry could not be read (network / 5xx / malformed body)."""


@dataclass(frozen=True, slots=True)
class AccountCredentials:
    """One Exness account's API credentials plus registry metadata."""

    source: CredentialSourceKind
    account_id: str = field(repr=False)
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)
    discovery_base_url: str
    gateway_account_id: str = ""
    alias: str = ""
    account_type_hint: str = ""
    mode: str = ""
    account_units_per_usd: str = ""
    # Registry currency the rate belongs to (gateway source only). Empty for the EXN_* fallback.
    currency: str = ""

    @property
    def account_key(self) -> str:
        """Stable isolation key: gateway registry id, or ``env:<accountId>`` for the fallback."""
        if self.gateway_account_id:
            return self.gateway_account_id
        return f"{ENV_ACCOUNT_KEY_PREFIX}{self.account_id}"

    @property
    def masked_account_id(self) -> str:
        # Same shape as the Gateway registry mask; short ids are fully hidden.
        tail = self.account_id[-4:] if len(self.account_id) > 6 else ""
        return f"****{tail}"

    def is_complete(self) -> bool:
        return bool(
            self.discovery_base_url
            and self.api_key
            and self.api_secret
            and self.account_id
            and self.account_id.isdigit()
        )


def env_credentials(settings: Settings) -> AccountCredentials | None:
    """Legacy single-account credentials from EXN_*_FILE secrets (None when incomplete)."""
    if not settings.real_account_configured:
        return None
    return AccountCredentials(
        source="env",
        account_id=settings.exness_account_id,
        api_key=settings.exness_api_key,
        api_secret=settings.exness_api_secret,
        discovery_base_url=settings.exness_discovery_base_url,
        account_type_hint=settings.exness_account_type,
        account_units_per_usd=settings.exness_account_units_per_usd,
    )


def _hint(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    return "" if text in ("", "auto") else text


_MIN_UNITS_PER_USD = Decimal("0.00000001")
_MAX_UNITS_PER_USD = Decimal("100000000")


def _clean_units_per_usd(raw: Any) -> str:
    """Gateway FX rate as a normalized positive decimal string, or "" when absent or unusable.

    Never guesses: a missing, malformed, non-finite or out-of-range value becomes "" and the
    engine keeps showing "-" for money estimates in the account currency.
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        value = Decimal(text)
    except InvalidOperation:
        return ""
    if not value.is_finite() or not (_MIN_UNITS_PER_USD <= value <= _MAX_UNITS_PER_USD):
        return ""
    return format(value.normalize(), "f")


def credentials_from_gateway_payload(data: Any) -> AccountCredentials:
    """Validate the Gateway ``exnessacct.Credentials`` JSON body."""
    if not isinstance(data, dict):
        raise CredentialSourceError("Gateway returned malformed account credentials")
    gw_id = str(data.get("id") or "").strip()
    account_id = str(data.get("accountId") or "").strip()
    api_key = str(data.get("apiKey") or "").strip()
    api_secret = str(data.get("apiSecret") or "").strip()
    discovery = str(data.get("discoveryBaseUrl") or "").strip().rstrip("/")
    if not gw_id or not _GATEWAY_ID_RE.match(gw_id):
        raise CredentialSourceError("Gateway account credentials are missing a valid id")
    creds = AccountCredentials(
        source="gateway",
        account_id=account_id,
        api_key=api_key,
        api_secret=api_secret,
        discovery_base_url=discovery,
        gateway_account_id=gw_id,
        alias=str(data.get("alias") or "").strip(),
        account_type_hint=_hint(data.get("accountType")),
        mode=str(data.get("mode") or "").strip(),
        account_units_per_usd=_clean_units_per_usd(data.get("accountUnitsPerUsd")),
        currency=str(data.get("currency") or "").strip().upper()[:8],
    )
    if not creds.is_complete():
        raise CredentialSourceError(
            "Kredensial akun dari Gateway tidak lengkap (accountId/apiKey/apiSecret/discovery)"
        )
    return creds


class GatewayCredentialSource:
    """Reads account credentials from Gateway ``/internal/trading/accounts/.../credentials``."""

    def __init__(
        self,
        base_url: str,
        *,
        default_discovery_url: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._default_discovery_url = default_discovery_url
        self._transport = transport
        self._timeout = timeout

    @classmethod
    def from_settings(
        cls, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> GatewayCredentialSource | None:
        if not settings.gateway_ai_bridge_url:
            return None
        return cls(
            settings.gateway_ai_bridge_url,
            default_discovery_url=settings.exness_discovery_base_url,
            transport=transport,
        )

    async def _get(self, path: str) -> AccountCredentials | None:
        url = f"{self._base_url}{path}"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, trust_env=False, transport=self._transport
            ) as client:
                resp = await client.get(url, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise CredentialSourceError(
                f"Gateway account registry unreachable ({type(exc).__name__})"
            ) from exc
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise CredentialSourceError(
                f"Gateway account registry returned HTTP {resp.status_code}"
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise CredentialSourceError("Gateway returned non-JSON account credentials") from exc
        if isinstance(data, dict) and not str(data.get("discoveryBaseUrl") or "").strip():
            data = {**data, "discoveryBaseUrl": self._default_discovery_url}
        return credentials_from_gateway_payload(data)

    async def fetch_active(self) -> AccountCredentials | None:
        """Active registry account, or None when the registry has no active account."""
        return await self._get("/internal/trading/accounts/active/credentials")

    async def fetch(self, gateway_account_id: str) -> AccountCredentials | None:
        gw_id = (gateway_account_id or "").strip()
        if not _GATEWAY_ID_RE.match(gw_id) or gw_id == "active":
            raise ValueError("Invalid gatewayAccountId")
        return await self._get(f"/internal/trading/accounts/{gw_id}/credentials")
