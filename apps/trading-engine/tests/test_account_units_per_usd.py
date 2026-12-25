"""accountUnitsPerUsd from the Gateway registry: parsing, currency match and live refresh.

No network and no order endpoint is touched: the adapter is built over a stub REST object.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.accounts import CredentialSourceError, credentials_from_gateway_payload
from app.exness.client import ExnessRealAdapter


def _payload(**extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "acc-1",
        "alias": "EUR real",
        "accountId": "12345678",
        "apiKey": "key-value-1",
        "apiSecret": "secret-value-1",
        "discoveryBaseUrl": "https://api.exness.test",
        "accountType": "raw_spread",
        "mode": "real",
    }
    base.update(extra)
    return base


def _adapter(currency: str, rate: str = "", rate_currency: str = "") -> ExnessRealAdapter:
    rest = SimpleNamespace(account_type_hint="", _account_settings={"currency": currency})
    return ExnessRealAdapter(
        rest,  # type: ignore[arg-type]
        account_units_per_usd=rate,
        rate_currency=rate_currency,
    )


def test_gateway_payload_carries_rate_and_currency() -> None:
    creds = credentials_from_gateway_payload(
        _payload(accountUnitsPerUsd="0.925", currency="eur")
    )
    assert creds.account_units_per_usd == "0.925"
    assert creds.currency == "EUR"
    assert "secret-value-1" not in repr(creds)


@pytest.mark.parametrize(
    "raw", [None, "", "  ", "abc", "NaN", "Infinity", "-1", "0", "0.000000001", "1000000000"]
)
def test_gateway_payload_drops_unusable_rate(raw: Any) -> None:
    creds = credentials_from_gateway_payload(_payload(accountUnitsPerUsd=raw, currency="EUR"))
    assert creds.account_units_per_usd == ""


def test_gateway_payload_without_rate_still_valid() -> None:
    creds = credentials_from_gateway_payload(_payload())
    assert creds.account_units_per_usd == ""
    assert creds.currency == ""
    with pytest.raises(CredentialSourceError):
        credentials_from_gateway_payload(_payload(accountId=""))


def test_adapter_uses_rate_only_for_matching_currency() -> None:
    adapter = _adapter("EUR", "0.925", "EUR")
    assert adapter.account_rate == Decimal("0.925")
    # Registry said EUR but the broker reports JPY: the rate must not be applied.
    mismatch = _adapter("JPY", "0.925", "EUR")
    assert mismatch.account_rate is None


def test_adapter_without_rate_returns_none_for_non_usd() -> None:
    assert _adapter("EUR").account_rate is None
    assert _adapter("USD").account_rate == Decimal(1)
    assert _adapter("USC").account_rate == Decimal(100)


def test_env_rate_without_currency_keeps_working() -> None:
    assert _adapter("IDR", "16000").account_rate == Decimal("16000")


def test_update_configured_rate_refreshes_and_clears() -> None:
    adapter = _adapter("JPY")
    assert adapter.account_rate is None
    adapter.update_configured_rate("150.5", "JPY")
    assert adapter.account_rate == Decimal("150.5")
    adapter.update_configured_rate("", "")
    assert adapter.account_rate is None
    adapter.update_configured_rate("0", "JPY")
    assert adapter.account_rate is None


def test_runtime_refreshes_rate_when_same_account_is_reactivated() -> None:
    from app.runtime import TradingRuntime

    adapter = _adapter("EUR")
    holder = SimpleNamespace(real=adapter, active_credentials=None)
    creds = credentials_from_gateway_payload(_payload(accountUnitsPerUsd="0.9", currency="EUR"))
    TradingRuntime._refresh_account_rate(holder, creds)  # type: ignore[arg-type]
    assert adapter.account_rate == Decimal("0.9")
    assert holder.active_credentials is creds
