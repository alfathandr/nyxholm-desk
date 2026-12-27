"""The comparison of bot trades with the Exness history, against a stand-in engine over HTTP."""

from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from app import cocokkan
from app.schemas.trading import TradingHistoryItem

TOKEN = "token-of-this-engine"  # noqa: S105


def hours_ago(hours: float) -> datetime:
    return datetime.now(UTC) - timedelta(hours=hours)


def deal(pid: str, kind: str, **more: Any) -> dict[str, Any]:
    item = {
        "id": f"{pid}-{kind}-{len(more)}", "mode": "real", "kind": kind, "positionId": pid,
        "instrument": "XAUUSD", "volume": "0.02", "commission": "0.00", "swap": "0.00",
        "netPnl": "0.00", "timestamp": hours_ago(1), "positionOrigin": "PYTHON_BOT",
        **more,
    }  # fmt: skip
    return TradingHistoryItem(**item).model_dump(mode="json", by_alias=True)


def trade(pid: str, net: float, **more: Any) -> dict[str, Any]:
    return {
        "positionId": pid, "botName": "MM Hunter", "instrument": "XAUUSD", "side": "buy",
        "volume": 0.02, "entryPrice": 2650.1, "netPnlUsd": net,
        "openedAt": hours_ago(2).isoformat(), **more,
    }  # fmt: skip


def pair(pid: str, net: str, **close: Any) -> list[dict[str, Any]]:
    return [
        deal(pid, "close", netPnl=net, exitPrice="2651.10", **close),
        deal(pid, "open", entryPrice="2650.10"),
    ]


class Engine:
    def __init__(self) -> None:
        self.account: dict[str, Any] = {"currency": "USD"}
        self.trades: list[dict[str, Any]] = []
        self.deals: list[dict[str, Any]] = []
        self.positions: list[dict[str, Any]] = []
        self.status = 200


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    e = Engine()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            start = int(query.get("cursor", ["0"])[0])
            body: dict[str, Any]
            match url.path.removeprefix("/v1/trading"):
                case "/account":
                    body = e.account
                case "/positions":
                    body = {"items": e.positions}
                case "/python-bots/trades":
                    body = {"items": e.trades, "nextCursor": None}
                case "/history":  # one deal per page
                    more = start + 1 < len(e.deals)
                    page = e.deals[start : start + 1]
                    body = {"items": page, "nextCursor": str(start + 1) if more else None}
            ok = self.headers["Authorization"] == f"Bearer {TOKEN}"
            self.send_response(e.status if ok else 401)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *_: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    found = [cocokkan.Running("abcd1234", server.server_port, TOKEN)]
    monkeypatch.setattr(cocokkan, "running", lambda: found)
    yield e
    server.shutdown()


def test_same_books_with_costs_and_partial_close(
    engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    engine.trades = [trade("1", 2.0), trade("2", -3.0)]
    engine.deals = [
        *pair("1", "1.70", commission="0.20", swap="-0.10"),
        deal("2", "close", netPnl="-1.00", volume="0.01", exitPrice="2649.10"),
        deal("2", "sl", netPnl="-2.01", volume="0.01", exitPrice="2648.10"),
        deal("2", "open", entryPrice="2650.10"),
        deal("9", "close", netPnl="5.00", positionOrigin="MANUAL"),
    ]
    assert cocokkan.main([]) == 0
    out = capsys.readouterr().out
    assert "abcd1234: 2 trade bot cocok, 0 selisih" in out
    assert "-0.30 USD" in out
    assert TOKEN not in out


@pytest.mark.parametrize(
    ("trades", "deals", "text"),
    [
        ([trade("1", 2.0)], [], "tidak ada penutupannya di Exness"),
        ([trade("1", 2.5)], pair("1", "2.00"), "hasil bot 2.50, Exness 2.00"),
        ([trade("1", 2.0, volume=0.03)], pair("1", "2.00"), "lot bot 0.03, Exness 0.02"),
        ([trade("1", 2.0, entryPrice=2650.2)], pair("1", "2.00"), "harga buka bot 2650.2"),
        ([], pair("1", "2.00"), "ditutup di Exness, tidak tercatat di bot"),
    ],
)
def test_differences(
    engine: Engine,
    capsys: pytest.CaptureFixture[str],
    trades: list[dict[str, Any]],
    deals: list[dict[str, Any]],
    text: str,
) -> None:
    engine.trades, engine.deals = trades, deals
    assert cocokkan.main(["3"]) == 1
    assert text in capsys.readouterr().out


def test_partly_closed_position_is_no_difference(engine: Engine) -> None:
    engine.deals, engine.positions = pair("1", "2.00"), [{"id": "1"}]
    assert cocokkan.main([]) == 0


def test_positions_from_before_the_window_are_left_out(engine: Engine) -> None:
    old = hours_ago(9 * 24).isoformat()
    engine.trades = [trade("1", 2.0, openedAt=old)]
    engine.deals = pair("1", "1.00")[:1]
    assert cocokkan.main([]) == 0


def test_cent_account(engine: Engine, capsys: pytest.CaptureFixture[str]) -> None:
    engine.trades, engine.deals = [trade("1", 2.0)], pair("1", "200.00")
    engine.account = {"currency": "USC", "accountUnitsPerUsd": "100"}
    assert cocokkan.main([]) == 0
    engine.account = {"currency": "USC"}
    assert cocokkan.main([]) == 2
    assert "kurs USC" in capsys.readouterr().out


def test_engine_without_account(engine: Engine, capsys: pytest.CaptureFixture[str]) -> None:
    engine.status = 409
    assert cocokkan.main([]) == 0
    assert "belum ada akun" in capsys.readouterr().out


def test_unreadable_engine_and_arguments(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cocokkan, "running", lambda: [cocokkan.Running("x", 1, TOKEN)])
    assert cocokkan.main([]) == 2
    assert "tidak bisa diperiksa" in capsys.readouterr().out
    monkeypatch.setattr(cocokkan, "running", list)
    assert cocokkan.main([]) == 2
    assert cocokkan.main(["7"]) == 2
    assert cocokkan.main(["satu"]) == 2


def test_running_reads_the_environment_of_the_engines(tmp_path: Path) -> None:
    for pid, env in {
        "10": "PATH=/bin\0NYX_ENGINE_TOKEN=b\0TRADING_HTTP_PORT=8102\0NYX_ENGINE_LABEL=dua\0",
        "11": "NYX_ENGINE_TOKEN=a\0TRADING_HTTP_PORT=8101\0NYX_ENGINE_LABEL=satu\0",
        "1": "PATH=/bin\0",
    }.items():
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "environ").write_text(env)
    found = cocokkan.running(tmp_path)
    assert found == [cocokkan.Running("satu", 8101, "a"), cocokkan.Running("dua", 8102, "b")]


def test_a_swap_booked_as_its_own_deal_is_a_cost_and_not_a_difference() -> None:
    fee = deal("9", "swap_fee", netPnl="-0.40", volume="0.00")
    assert cocokkan.compare([trade("9", 2.0)], [*pair("9", "2.00"), fee], set(), Decimal(1)) == (
        1, [], Decimal("-0.40"),
    )  # fmt: skip
