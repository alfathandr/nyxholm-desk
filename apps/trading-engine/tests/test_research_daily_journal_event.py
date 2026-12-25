"""daily_journal desk event: emitted after the daily journal is stored (butir C)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.ai.client import AIInvokeError
from app.backtest.storage import MarketStore
from app.config import Settings
from app.notifications import TradeNotifier
from app.research import wiring as research_wiring
from app.research.journal import run_daily
from app.research.wiring import ResearchWiring

DAY = "2026-03-10"
CLOSE_UTC = datetime(2026, 3, 10, 16, 55, tzinfo=UTC)  # 23:55 WIB

TRADES = [
    {"positionId": "p1", "netPnl": "12.50", "closedAt": "2026-03-10T08:10:00+00:00"},
    {"positionId": "p2", "netPnl": "8.00", "closedAt": "2026-03-10T09:40:00+00:00"},
    {"positionId": "p3", "netPnl": "-5.00", "closedAt": "2026-03-10T13:05:00+00:00"},
]


class _Clock:
    def __init__(self, *values: datetime) -> None:
        self.values = list(values)

    def __call__(self) -> datetime:
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]


def _notifier(captured: list[dict[str, Any]], account_id: str | None) -> TradeNotifier:
    settings = Settings.from_env({"NYX_ENV": "test", "NYX_TRADING_AI_BRIDGE_URL": "http://gw:8091"})

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/trading/notifications/event"
        captured.append(json.loads(request.content))
        return httpx.Response(204)

    n = TradeNotifier(settings, transport=httpx.MockTransport(handler), retry_delays=())
    n.account_id_fn = lambda: account_id
    return n


def _rt(notifier: TradeNotifier, *, mode: str = "demo_sim", account_key: str = "") -> Any:
    creds = SimpleNamespace(account_key=account_key) if account_key else None

    def no_adapter() -> Any:
        raise RuntimeError("adapter tidak tersedia di tes")

    return SimpleNamespace(
        settings=SimpleNamespace(db_path=":memory:", gateway_ai_bridge_url=""),
        active_credentials=creds,
        active_mode=mode,
        market_data=SimpleNamespace(instrument="XAUUSD"),
        backtest=SimpleNamespace(store=MarketStore(":memory:")),
        autopilot=SimpleNamespace(desk=SimpleNamespace(playbook_rule_sink=None)),
        active_adapter=no_adapter,
        account_view=lambda: {"currency": "USD", "accountIdMasked": "****1234"},
        notifier=notifier,
    )


async def _llm_down(*_a: Any, **_kw: Any) -> Any:
    raise AIInvokeError("semua model AI gagal", category="all_models_failed")


async def _run_once(wiring: ResearchWiring) -> None:
    stop = asyncio.Event()
    original = wiring.emit_daily_journal

    def emit_and_stop(key: str, journal: dict[str, Any]) -> None:
        original(key, journal)
        stop.set()

    await asyncio.wait_for(
        run_daily(
            wiring.service,
            wiring.account_keys,
            stop=stop,
            now_fn=_Clock(CLOSE_UTC - timedelta(milliseconds=20)),
            on_generated=emit_and_stop,
        ),
        timeout=5,
    )


@pytest.mark.asyncio
async def test_daily_journal_event_real_account_carries_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []
    rt = _rt(_notifier(captured, "acc-A"), mode="real", account_key="acc-A")
    monkeypatch.setattr(research_wiring, "invoke_ai_detailed", _llm_down)
    wiring = ResearchWiring(rt, db_path=":memory:")

    async def trades(_day: str) -> list[dict[str, Any]]:
        return list(TRADES)

    monkeypatch.setattr(wiring, "_paired_trades", trades)
    await _run_once(wiring)
    await rt.notifier.drain()

    assert wiring.get_journal("acc-A", DAY) is not None  # stored before the event
    assert len(captured) == 1
    ev = captured[0]
    assert ev["event"] == "daily_journal"
    assert ev["category"] == "daily_report"
    assert ev["severity"] == "info"
    assert ev["accountId"] == "acc-A"
    assert ev["instrument"] == "XAUUSD"
    assert ev["mode"] == "real"
    assert ev["netPnl"] == "15.50"
    assert ev["currency"] == "USD"
    assert ev["wibDate"] == DAY
    assert ev["reason"].startswith(f"Jurnal riset {DAY} WIB: 3 trade, 2 profit, 1 loss.")
    assert "Disusun oleh statistik" in ev["reason"]
    assert "\u2014" not in ev["reason"] and "\u2013" not in ev["reason"]
    await wiring.stop()


@pytest.mark.asyncio
async def test_daily_journal_event_demo_uses_active_account_and_dedupes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []
    rt = _rt(_notifier(captured, "acc-active"))
    monkeypatch.setattr(research_wiring, "invoke_ai_detailed", _llm_down)
    wiring = ResearchWiring(rt, db_path=":memory:")

    async def no_trades(_day: str) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(wiring, "_paired_trades", no_trades)
    await _run_once(wiring)
    # Same account and WIB day twice: the notifier dedupe key keeps one event.
    journal = wiring.get_journal("default", DAY)
    assert journal is not None
    wiring.emit_daily_journal("default", journal)
    await rt.notifier.drain()

    assert len(captured) == 1
    ev = captured[0]
    # "default" research key (demo) is not a gateway id: the notifier fills the active id.
    assert ev["accountId"] == "acc-active"
    assert ev["severity"] == "info" and ev["category"] == "daily_report"
    assert "Tidak ada trade tertutup hari ini." in ev["reason"]
    assert ev["netPnl"] == "0.00"
    await wiring.stop()


def test_env_account_key_is_not_sent_as_gateway_id() -> None:
    rt = _rt(_notifier([], None), mode="real", account_key="env:12345678")
    wiring = ResearchWiring(rt, db_path=":memory:")
    body = wiring.daily_journal_payload(
        "env:12345678",
        {"wibDate": DAY, "model": "gemini", "raw": {"dayTotals": {"trades": 0}}},
    )
    assert "accountId" not in body
    assert "12345678" not in json.dumps(body)
    assert "Disusun oleh AI" in body["reason"]


@pytest.mark.asyncio
async def test_failing_emit_does_not_stop_the_daily_loop() -> None:
    stop = asyncio.Event()
    seen: list[str] = []

    async def gen(key: str, day: str, *, source: str = "auto") -> dict[str, Any]:
        seen.append(f"gen:{key}")
        return {"wibDate": day}

    def bad_emit(key: str, _journal: dict[str, Any]) -> None:
        seen.append(f"emit:{key}")
        if key == "b":
            stop.set()
        raise RuntimeError("gateway mati")

    await asyncio.wait_for(
        run_daily(
            SimpleNamespace(generate_for=gen),  # type: ignore[arg-type]
            lambda: ["a", "b"],
            stop=stop,
            now_fn=_Clock(CLOSE_UTC - timedelta(milliseconds=20)),
            on_generated=bad_emit,
        ),
        timeout=5,
    )
    assert seen == ["gen:a", "emit:a", "gen:b", "emit:b"]


@pytest.mark.asyncio
async def test_start_passes_emitter_to_run_daily(monkeypatch: pytest.MonkeyPatch) -> None:
    got: dict[str, Any] = {}

    async def fake_run_daily(*_a: Any, **kw: Any) -> None:
        got.update(kw)

    monkeypatch.setattr(research_wiring, "run_daily", fake_run_daily)
    wiring = ResearchWiring(_rt(_notifier([], None)), db_path=":memory:")
    wiring.start()
    await asyncio.sleep(0)
    await wiring.stop()
    assert got["on_generated"] == wiring.emit_daily_journal
