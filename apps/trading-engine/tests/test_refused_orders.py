"""An order that certainly had no effect must not halt trading at the next start or reconnect."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app.domain import TickSnapshot, parse_decimal, utc_now
from app.schemas.trading import TradingOpenPositionRequest
from tests.test_multi_account import _switch_runtime


def _tick() -> TickSnapshot:
    now = utc_now()
    return TickSnapshot(
        instrument="XAUUSDc",
        bid=parse_decimal("2650.00", name="bid"),
        ask=parse_decimal("2650.20", name="ask"),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "halted"),
    [
        (httpx.Response(422, json={"code": 5004, "error_message": "NOT_ENOUGH_MONEY"}), False),
        (httpx.Response(429, json={"code": 1, "error_message": "RATE_LIMIT"}), False),
        ("unsent", False),
        (httpx.Response(409, json={"code": 5000, "error_message": "CONFLICT"}), True),
        (httpx.Response(502, json={"code": 2, "error_message": "UNAVAILABLE"}), True),
        (httpx.ReadTimeout("no answer"), True),
    ],
    ids=["refused", "rate-limited", "unsent", "conflict", "gateway-error", "timeout"],
)
async def test_only_unknown_outcomes_halt(
    tmp_path: Path, answer: object, halted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, broker, _calls = _switch_runtime(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/positions"):
            if isinstance(answer, Exception):
                raise answer
            assert isinstance(answer, httpx.Response)
            return answer
        return broker.handler(request)

    rt._exness_transport = httpx.MockTransport(handler)
    try:
        await rt.start()
        await rt.market_data.publish_tick(_tick())
        if answer == "unsent":
            limiter = rt.real.rest.rate_limiter
            acquire = limiter.acquire

            async def full(operation: str) -> None:
                if operation == "openPosition":
                    raise ValueError("SYMBOL_SPEC_MISSING:XAUUSD")
                await acquire(operation)

            monkeypatch.setattr(limiter, "acquire", full)
        order = TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2645.00")
        with pytest.raises(Exception):  # noqa: B017, PT011 - the kind depends on the answer
            await rt.open_position_guarded(order, client_request_id="cid-1")
        monkeypatch.undo()
        assert bool(rt.store.list_unresolved_pending_actions(mode="real")) is halted
        await rt._reconcile_real_startup()
        assert rt.kill_switch.status().active is halted
    finally:
        await rt.stop()
