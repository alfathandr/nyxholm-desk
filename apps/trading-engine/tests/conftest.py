"""Shared fixtures for trading-engine tests."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
import time_machine

from app import instruments
from tests import pg

# A Wednesday morning with every market open. Leverage, sessions and market hours depend on the
# clock, so tests that read the real time failed near the daily break and on weekends.
OPEN_MARKET = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def open_market_clock() -> Iterator[None]:
    """Start every test at the same market hour; time keeps running from there."""
    with time_machine.travel(OPEN_MARKET, tick=True):
        yield


@pytest.fixture(autouse=True)
def listeners_finish_before_publish_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live code stops waiting after 50 ms; on a busy test machine that would be random."""
    monkeypatch.setattr("app.market_data.gateway.LISTENER_WAIT_SECONDS", 30.0)


@pytest.fixture(autouse=True)
def drop_test_schemas() -> Iterator[None]:
    """Every database a test opened through ``pg.db_url`` disappears with the test."""
    yield
    pg.drop_all()


@pytest.fixture
def generic_pending_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the gold market-only rule for tests of generic pending-order mechanics.

    Several tests exercise pending/limit plumbing (reaper, lifecycle trace, direction checks)
    with XAU-priced fixtures. Gold itself never allows pending orders; that rule is covered in
    ``test_strategy_layers_and_gold_rule.py``. Here the instrument behaves like a non-gold
    symbol whose owner enabled ``allowPendingOrders``.
    """
    monkeypatch.setattr(instruments, "_GOLD_VARIANT_RE", re.compile(r"(?!x)x"))
