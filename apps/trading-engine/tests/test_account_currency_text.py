"""Teks event dan prompt engine mengikuti mata uang akun aktif, bukan "$" tetap."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.risk.desk_settings import ratchet_curve
from app.risk.sizing import fmt_money, money_decimals


@pytest.mark.parametrize(
    ("value", "currency", "expected"),
    [
        (15.0, "USD", "$15.00"),
        (1234.5, "EUR", "€1,234.50"),
        (15.0, "GBP", "£15.00"),
        (1500.0, "JPY", "¥1,500"),
        (250000.0, "IDR", "Rp 250,000"),
        (1500.0, "USC", "1,500.00 USC"),
        (20.0, "AUD", "20.00 AUD"),
        (-3.2, "EUR", "-€3.20"),
        (-0.001, "USD", "$0.00"),
        (5.0, "", "$5.00"),
    ],
)
def test_fmt_money_follows_currency(value: float, currency: str, expected: str) -> None:
    assert fmt_money(value, currency) == expected


def test_cent_currency_is_never_shown_as_dollars() -> None:
    for cur in ("USC", "EUC", "GBC", "JPC", "IDC"):
        assert "$" not in fmt_money(100.0, cur)
        assert fmt_money(100.0, cur).endswith(cur)


def test_money_decimals() -> None:
    assert money_decimals("JPY") == 0
    assert money_decimals("IDR") == 0
    assert money_decimals("USD") == 2
    assert money_decimals("EUR") == 2


def _limits() -> SimpleNamespace:
    return SimpleNamespace(
        ratchet_profile="USD",
        breathing_r=1.0,
        big_runner_r=4.0,
        ratchet_steps=((1.0, 0.5),),
        big_runner_money=10.0,
    )


def test_ratchet_curve_scales_by_units_per_usd() -> None:
    usd = ratchet_curve(_limits(), "USD", units_per_usd=1.0)
    jpy = ratchet_curve(_limits(), "JPY", units_per_usd=150.0)
    eur = ratchet_curve(_limits(), "EUR", units_per_usd=0.9)
    assert usd.steps == ((1.0, 0.5),)
    assert jpy.steps == ((150.0, 75.0),)
    assert jpy.big_runner_money == pytest.approx(1500.0)
    assert eur.steps[0][0] == pytest.approx(0.9)
    assert jpy.currency == "JPY"


def test_ratchet_curve_without_rate_keeps_cent_fallback() -> None:
    usc = ratchet_curve(_limits(), "USC")
    assert usc.steps == ((100.0, 50.0),)
