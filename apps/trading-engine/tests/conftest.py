"""Shared fixtures for trading-engine tests."""

from __future__ import annotations

import re

import pytest

from app import instruments


@pytest.fixture
def generic_pending_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the gold market-only rule for tests of generic pending-order mechanics.

    Several tests exercise pending/limit plumbing (reaper, lifecycle trace, direction checks)
    with XAU-priced fixtures. Gold itself never allows pending orders; that rule is covered in
    ``test_strategy_layers_and_gold_rule.py``. Here the instrument behaves like a non-gold
    symbol whose owner enabled ``allowPendingOrders``.
    """
    monkeypatch.setattr(instruments, "_GOLD_VARIANT_RE", re.compile(r"(?!x)x"))
