"""Guest board and guest chart: contract, privacy, and equality across account types."""

from __future__ import annotations

import json
import stat
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.accounts import AccountCredentials
from app.api.public import router as public_router
from app.api.router import router as trading_router
from app.domain import InstrumentSpec, TickSnapshot
from app.exness.client import ExnessRealAdapter, ExnessRestClient
from app.ledger.store import TradingStore
from app.public_board import PublicBoard, public_text
from app.public_ids import KEY_FILE_NAME, PublicIds, load_or_create_key
from app.pybots.indicators import Bar
from app.runtime import TradingRuntime
from app.schemas.trading import TradingDemoProfileUpdate
from app.timeutil import wib_day_start
from tests.test_execution_and_momentum_hardening import _settings, _tick

ACCOUNT_ID, ALIAS = "20481632", "Kapten Emas"
CENT_PROFILE = TradingDemoProfileUpdate(accountType="standard_cent", currency="USC")
GOOD_TEXT = (
    "**Kondisi Pasar:** M5 bullish, harga di atas EMA 20.\n"
    "**Status Posisi:** Belum ada posisi AI di XAUUSD.\n"
    "**Keputusan:** Tunggu uji ulang 4478 sebelum entry."
)


def _bars(price: float, tf: int, n: int = 120) -> list[Bar]:
    end = int(time.time()) // tf * tf
    return [
        Bar(end - (n - 1 - i) * tf, price + i, price + i + 2, price + i - 2, price + i + 1, 10)
        for i in range(n)
    ]


def _seed(rt: TradingRuntime) -> None:
    for inst, px in (("XAUUSD", 4300.0), ("BTCUSD", 90000.0), ("ETHUSD", 3000.0), ("EURUSD", 1.1)):
        for tf, sec in (("M15", 900), ("H1", 3600)):
            bars = _bars(px, sec) if inst != "EURUSD" else []
            rt.pybots.hub.seed_candles(inst, tf, bars)


async def _runtime(tmp_path: Path) -> TradingRuntime:
    rt = TradingRuntime(_settings(tmp_path))
    _seed(rt)
    await rt.market_data.publish_tick(_tick("4482.06", "4482.26"))
    return rt


def _book_quote(rt: TradingRuntime, inst: str, bid: str, ask: str, digits: int = 2) -> None:
    now = datetime.now(UTC)
    rt._instrument_quotes[inst] = TickSnapshot(  # type: ignore[index]
        instrument=inst, bid=Decimal(bid), ask=Decimal(ask), point_digits=digits,
        source_timestamp=now, observed_at=now, source="exness_rest",  # type: ignore[arg-type]
    )


T_OPEN = datetime.now(UTC) - timedelta(minutes=10)


def _demo_data(rt: TradingRuntime, *, lots: str, commission: str = "0") -> None:
    """One open and one closed XAUUSD position, both of 0.02 standard lots worth of size."""
    cs = Decimal(rt.store.get_demo_profile_row()["contract_size"])
    net = Decimal(lots) * Decimal("13.50") * cs
    with rt.store.transaction() as conn:
        for pid, state, vol, px in (
            ("pos-open", "open", lots, "4478.95"), ("pos-closed", "closed", "0.00", "4461.30"),
        ):
            conn.execute(
                "INSERT INTO demo_positions (id, instrument, side, volume, initial_volume, "
                "open_price, stop_loss, take_profit, commission, swap, state, opened_at) "
                "VALUES (?, 'XAUUSD', 'buy', ?, ?, ?, '4471.20', '4498.00', '0', '0', ?, ?)",
                (pid, vol, lots, px, state, T_OPEN.isoformat()),
            )
        for did, kind, entry, exit_, at in (
            ("d-open", "open", "4461.30", None, T_OPEN),
            ("d-close", "tp", "4461.30", "4474.80", datetime.now(UTC)),
        ):
            conn.execute(
                "INSERT INTO demo_deals (id, position_id, kind, instrument, side, volume, "
                "entry_price, exit_price, commission, swap, net_pnl, balance_delta, timestamp) "
                "VALUES (?, 'pos-closed', ?, 'XAUUSD', 'buy', ?, ?, ?, ?, '0', ?, '0', ?)",
                (did, kind, lots, entry, exit_, commission, str(net) if exit_ else "0",
                 at.isoformat()),
            )


def _go_real(rt: TradingRuntime, *, symbol: str, currency: str, contract: str, lots: str) -> None:
    rest = ExnessRestClient(
        discovery_base_url="https://api.example.com",
        api_key="k",
        private_key=Ed25519PrivateKey.generate(),
        account_id=ACCOUNT_ID,
        transport=httpx.MockTransport(lambda r: httpx.Response(500)),
    )
    rest.access_point = "https://ap.example.com"
    rest._account_settings = {"currency": currency, "leverage": "1:2000"}
    rest._instrument_spec = InstrumentSpec(
        instrument=symbol, point_digits=3, contract_size=Decimal(contract)
    )
    mult = 100 if currency == "USC" else 1
    profit = Decimal(lots) * Decimal("13.50") * Decimal(contract) * mult

    async def snapshot() -> dict[str, Any]:
        return {
            "account_state": {"balance": "7777.77", "equity": "7777.77"},
            "positions": [{
                "position_id": "987654321", "instrument": symbol, "direction": "buy",
                "volume": lots, "open_price": "4478.950", "create_time": T_OPEN.isoformat(),
                "swap": "0", "commission": "0",
            }],
            "orders": [{
                "order_id": "555", "order_type": "sltp", "position_id": "987654321",
                "stop_loss_price": "4471.200", "take_profit_price": "4498.000",
            }],
        }

    async def deals(**_: Any) -> dict[str, Any]:
        base = {"position_id": "123123123", "instrument": symbol, "volume": lots,
                "commission": "0", "swap": "0"}
        return {"items": [
            {**base, "deal_id": "9002", "type": "tp", "direction": "sell", "price": "4474.800",
             "profit": str(profit), "event_time": datetime.now(UTC).isoformat()},
            {**base, "deal_id": "9001", "type": "open", "direction": "buy", "price": "4461.300",
             "event_time": T_OPEN.isoformat()},
        ]}

    rest.get_trading_state_snapshot = snapshot  # type: ignore[method-assign]
    rest.get_deals_history = deals  # type: ignore[method-assign]
    rt.real = ExnessRealAdapter(rest)
    rt.active_credentials = AccountCredentials(
        source="gateway", account_id=ACCOUNT_ID, api_key="k", api_secret="s",  # noqa: S106
        discovery_base_url="https://api.example.com", alias=ALIAS,
    )
    with rt.store.transaction() as conn:
        conn.execute("UPDATE app_state SET mode = 'real' WHERE id = 1")


def _comparable(board: PublicBoard) -> dict[str, Any]:
    out = board.model_dump(mode="json", by_alias=True)
    out.pop("updatedAt")
    for group in ("positions", "trades"):
        for row in out[group]:
            row.pop("id")
            for t in ("openedAt", "closedAt"):
                row.pop(t, None)
    return out


def _log(rt: TradingRuntime, analysis: str, **kw: Any) -> Any:
    args: dict[str, Any] = {
        "mode": rt.active_mode, "provider_label": "x", "status": "ok", "price_bid": "4482.06",
        "price_ask": "4482.26", "analysis": analysis, "actions": [], "receipts": [],
        "instrument": "XAUUSD",
    }
    return rt.store.record_autopilot_cycle(**{**args, **kw})


@pytest.mark.asyncio
async def test_board_shape_and_values(tmp_path: Path) -> None:
    rt = await _runtime(tmp_path)
    _demo_data(rt, lots="0.02")
    _log(rt, GOOD_TEXT)
    out = (await rt.public_board.build()).model_dump(mode="json", by_alias=True)

    assert set(out) == {
        "updatedAt", "activeInstrument", "chat", "autopilot", "instruments", "positions",
        "trades", "decisions",
    }
    assert [i["symbol"] for i in out["instruments"]] == ["XAUUSD", "BTCUSD", "ETHUSD", "EURUSD"]
    gold, _, _, euro = out["instruments"]
    assert gold["price"] == "4482.06" and gold["digits"] == 2 and gold["isStale"] is False
    assert len(gold["spark"]) == 48 and gold["spark"] == sorted(gold["spark"])
    # Unknown is null, never zero.
    assert euro["price"] is None and euro["changePct"] is None and euro["spark"] == []

    [pos] = out["positions"]
    assert pos["id"].startswith("p_") and len(pos["id"]) == 18
    assert {k: pos[k] for k in ("symbol", "volume", "entryPrice", "currentPrice", "stopLoss",
                                "takeProfit", "stopKind", "pnlUsd", "rMultiple", "side")} == {
        "symbol": "XAUUSD", "volume": "0.02", "entryPrice": "4478.95", "currentPrice": "4482.06",
        "stopLoss": "4471.20", "takeProfit": "4498.00", "stopKind": "sl", "pnlUsd": "6.22",
        "rMultiple": None, "side": "buy",
    }
    [trade] = out["trades"]
    assert trade["pnlUsd"] == "27.00" and trade["volume"] == "0.02"
    assert trade["exitPrice"] == "4474.80" and trade["exitReason"] == "TP_HIT"
    [dec] = out["decisions"]
    assert dec["outcome"] == "hold" and dec["symbol"] == "XAUUSD" and dec["cycle"] == 1
    assert dec["market"] == "M5 bullish, harga di atas EMA 20."
    raw = json.dumps(out)
    assert not any(s in raw for s in ("pos-open", "pos-closed", "demo", "balance", "d-close"))


@pytest.mark.asyncio
async def test_same_size_reads_the_same_on_every_account(tmp_path: Path) -> None:
    boards = {}
    for name in ("demo", "demo_cent", "real_std", "real_cent", "real_cent_big_contract"):
        (tmp_path / name).mkdir()
        rt = await _runtime(tmp_path / name)
        if name == "demo":
            _demo_data(rt, lots="0.02")
        elif name == "demo_cent":
            rt.demo.update_profile(CENT_PROFILE)
            _demo_data(rt, lots="2.00")
        elif name == "real_std":
            _go_real(rt, symbol="XAUUSDm", currency="USD", contract="100", lots="0.02")
        elif name == "real_cent":
            _go_real(rt, symbol="XAUUSDc", currency="USC", contract="1", lots="2.00")
        else:
            _go_real(rt, symbol="XAUUSDc", currency="USC", contract="100", lots="2.00")
        boards[name] = _comparable(await rt.public_board.build())
    assert boards["demo"]["positions"][0]["pnlUsd"] == "6.22"
    assert boards["demo"]["trades"][0]["pnlUsd"] == "27.00"
    for name, board in boards.items():
        assert board == boards["demo"], name


@pytest.mark.asyncio
async def test_figures_that_would_name_the_account_type_are_null(tmp_path: Path) -> None:
    # 0.50 cent lots = 0.005 standard lots, a size no standard account can hold.
    rt = await _runtime(tmp_path)
    rt.demo.update_profile(CENT_PROFILE)
    _demo_data(rt, lots="0.50")
    board = await rt.public_board.build()
    assert board.positions[0].volume is None and board.positions[0].pnl_usd is None
    assert board.trades[0].volume is None and board.trades[0].pnl_usd is None

    (tmp_path / "raw").mkdir()
    rt = await _runtime(tmp_path / "raw")
    rt.demo.update_profile(TradingDemoProfileUpdate(accountType="raw_spread"))
    _demo_data(rt, lots="0.02", commission="0.07")
    board = await rt.public_board.build()
    assert board.trades[0].volume == "0.02" and board.trades[0].pnl_usd is None


@pytest.mark.asyncio
async def test_ids_are_keyed_and_stable(tmp_path: Path) -> None:
    rt = await _runtime(tmp_path)
    _demo_data(rt, lots="0.02")
    first = (await rt.public_board.build()).positions[0].id
    key_file = rt.settings.data_dir / KEY_FILE_NAME
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    rt.public_board._ids = None  # a restart
    assert (await rt.public_board.build()).positions[0].id == first
    other = tmp_path / "other"
    other.mkdir()
    ids = PublicIds(load_or_create_key(other))
    assert ids.make("p", rt._origin_account_key(), "pos-open") != first
    assert [p.name for p in other.iterdir()] == [KEY_FILE_NAME]
    # Unwritable directory: still works, with a key that lives as long as the process.
    assert len(load_or_create_key(tmp_path / "missing")) == 32


PRIVATE_TEXTS = [
    "Saldo naik jadi 1200.", "Ekuitas aman.", f"Akun {ACCOUNT_ID} siap.", "Nomor 12345678 aktif.",
    f"{ALIAS} sedang untung.", "Entry 0.02 lot di support.", "PnL +12.40 hari ini.",
    "P/L positif.", "Profit 12.40 sudah aman.", "Posisi +$6.40 dikunci.", "Naik +6.40 USD.",
    "Berjalan di mode real.", "Mode demo_sim aktif.", "Bot shadow menunggu.", "Trading live jalan.",
    "Broker menolak.", "Margin tipis.", "Risiko 1% per trade.", "Maksimal 3 posisi.",
    "Volume 2.00 dikirim.", "Akun cent dipakai.", "Leverage 1:2000.", "Tiket #987654.",
]


@pytest.mark.parametrize("text", PRIVATE_TEXTS)
@pytest.mark.asyncio
async def test_private_text_never_passes(tmp_path: Path, text: str) -> None:
    rt = await _runtime(tmp_path)
    _go_real(rt, symbol="XAUUSDm", currency="USD", contract="100", lots="0.02")
    _log(rt, f"**Kondisi Pasar:** {text}\n**Status Posisi:** Aman.\n**Keputusan:** {text}")
    rt.pybots.store.audit(
        "mm_hunter", "SIGNAL_EXECUTED", text, instrument="XAUUSD", mode="live",
        payload={"side": "buy", "entry": 4480.0, "reason": text, "volume": 2.0},
    )
    bot, ai = (await rt.public_board.build()).decisions
    assert (ai.market, ai.positions, ai.decision) == (None, "Aman.", None)
    assert bot.market is None and bot.actions == ["Buka BUY di 4480.00"]


@pytest.mark.parametrize(
    "text",
    ["M5 bullish, harga di atas EMA 20.", "Harga live bertahan di 4478.", "Lower shadow panjang.",
     "Target 4498, RR 1:2.", "Kuotasi real-time segar.", "Spread $0.20 wajar."],
)
def test_market_text_passes(text: str) -> None:
    assert public_text(text, (ACCOUNT_ID,)) == text


@pytest.mark.asyncio
async def test_bot_decisions_hide_the_mode_and_internal_detail(tmp_path: Path) -> None:
    rt = await _runtime(tmp_path)
    audit = rt.pybots.store.audit
    audit("mm_hunter", "SIGNAL_SKIPPED", "NO_SETUP: x", instrument="XAUUSD", mode="shadow",
          skip_reason="NO_SETUP")
    audit("mm_hunter", "SIGNAL_SHADOW", "BUY", instrument="XAUUSD", mode="shadow")
    audit("mm_hunter", "POSITION_CLOSED", "tutup", instrument="XAUUSD", mode="shadow")
    audit("hyper_scalper", "SIGNAL_SKIPPED", "maxOpenPositions 3 tercapai", instrument="BTCUSD",
          mode="demo_sim", skip_reason="BLOCKED_SUBLIMIT")
    audit("trend_runner", "ERROR", "cycle error: secret traceback")
    audit("trend_runner", "SLTP_MODIFIED", "x", instrument="XAUUSD", mode="demo_sim",
          payload={"stopLoss": 4480.5, "slState": "be_plus", "positionId": "pos-1"})
    audit("trend_runner", "SIGNAL_EXECUTED", "x", instrument="XAUUSD", mode="live")
    got = (await rt.public_board.build()).decisions
    assert [(d.bot_id, d.outcome, d.decision, d.actions) for d in got] == [
        ("trend_runner", "guard", None, ["SL ke titik impas"]),
        ("trend_runner", "error", None, []),
        ("hyper_scalper", "skipped", "Entry ditahan oleh aturan pengaman.", []),
        ("mm_hunter", "skipped", "Belum ada setup yang sesuai.", []),
    ]
    assert all(d.cycle is None for d in got)
    raw = json.dumps([d.model_dump(mode="json") for d in got])
    assert not any(s in raw for s in ("shadow", "secret", "maxOpen", "pos-1", "demo", "live"))


@pytest.mark.asyncio
async def test_shadow_positions_and_trades_are_absent(tmp_path: Path) -> None:
    rt = await _runtime(tmp_path)
    for status in ("open", "closed"):
        rt.pybots.store.insert_position({
            "bot_id": "mm_hunter", "mode": "shadow", "account_key": "demo",
            "position_id": f"virt-{status}", "instrument": "XAUUSD", "side": "buy", "volume": 0.02,
            "initial_volume": 0.02, "open_price": 4480.0, "initial_sl": 4470.0,
            "client_order_id": f"c-{status}", "status": status,
            "closed_at": datetime.now(UTC).isoformat(), "close_price": 4490.0,
        })
    board = await rt.public_board.build()
    assert board.positions == [] and board.trades == []


@pytest.mark.asyncio
async def test_python_bot_owner_and_stop_stage(tmp_path: Path) -> None:
    rt = await _runtime(tmp_path)
    _demo_data(rt, lots="0.02")
    key = rt._origin_account_key()
    rt.origins.register("pos-open", "PYTHON_BOT")
    assert (await rt.public_board.build()).positions[0].bot_id is None  # owner not known
    rt.pybots.store.insert_position({
        "bot_id": "mm_hunter", "mode": "demo_sim", "account_key": key, "position_id": "pos-open",
        "instrument": "XAUUSD", "side": "buy", "volume": 0.02, "initial_volume": 0.02,
        "open_price": 4478.95, "initial_sl": 4471.2, "client_order_id": "c1", "sl_state": "be_plus",
    })
    with rt.store.transaction() as conn:
        conn.execute("UPDATE demo_positions SET stop_loss = '4479.50' WHERE id = 'pos-open'")
    [pos] = (await rt.public_board.build()).positions
    assert (pos.bot_id, pos.stop_kind, pos.r_multiple) == ("mm_hunter", "break_even", 0.4)


@pytest.mark.asyncio
async def test_old_rows_have_no_symbol_and_resets_hide_history(tmp_path: Path) -> None:
    rt = await _runtime(tmp_path)
    _demo_data(rt, lots="0.02")
    _log(rt, GOOD_TEXT, instrument=None)
    # Asked for but never confirmed: not reported as done.
    _log(rt, GOOD_TEXT, actions=[{"action": "open_position", "side": "buy", "volume": "0.02"}])
    asked, old = (await rt.public_board.build()).decisions
    assert old.symbol is None and old.price == "4482.06"
    assert asked.outcome == "skipped" and asked.actions == []
    rt.store.reset_view("demo_sim", "chat")
    rt.store.reset_view("demo_sim", "ledger")
    board = await rt.public_board.build()
    assert board.decisions == [] and board.trades == [] and len(board.positions) == 1


def test_instrument_column_is_added_to_an_existing_database(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    store = TradingStore(path)
    with store.connect() as conn:
        conn.execute("ALTER TABLE autopilot_logs DROP COLUMN instrument")
        conn.execute(
            "INSERT INTO autopilot_logs (id, cycle_number, mode, provider_label, status, analysis, "
            "created_at) VALUES ('old', 1, 'demo_sim', 'x', 'ok', 'a', '2026-01-01T00:00:00+00:00')"
        )
    with TradingStore(path).connect() as conn:
        assert conn.execute("SELECT instrument FROM autopilot_logs").fetchone()[0] is None


def _client(rt: TradingRuntime) -> TestClient:
    app = FastAPI()
    app.state.runtime = rt
    app.include_router(trading_router)
    app.include_router(public_router)
    return TestClient(app)


@pytest.mark.asyncio
async def test_board_is_all_or_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = await _runtime(tmp_path)

    async def boom(*_: Any) -> Any:
        raise RuntimeError("secret")

    monkeypatch.setattr(rt.demo, "list_positions", boom)
    r = _client(rt).get("/v1/trading/public-chart/board")
    assert r.status_code == 503 and "secret" not in r.text


@pytest.mark.asyncio
async def test_other_instrument_keeps_the_active_one_and_its_plans(tmp_path: Path) -> None:
    rt = await _runtime(tmp_path)
    rt.economic_calendar.snapshot = _calendar  # type: ignore[method-assign]
    _book_quote(rt, "BTCUSD", "90120.10", "90130.10")
    plan = [{"side": "buy", "zoneLow": 4481.0, "zoneHigh": 4482.0, "trigger": 4482.0}]
    _log(rt, GOOD_TEXT, plan_visuals=plan)
    client = _client(rt)

    before = client.get("/v1/trading/public-chart/activity").json()
    assert before["latestPlanCycle"] == 1 and len(before["planVisuals"]) == 1
    other = client.get("/v1/trading/public-chart/activity?instrument=BTCUSD").json()
    assert other["planVisuals"] == [] and other["latestPlanCycle"] is None
    assert other["positions"] == [] and other["markers"] == [] and other["decisions"] == []
    same = client.get("/v1/trading/public-chart/activity?instrument=XAUUSD").json()
    assert same == before

    market = client.get(
        "/v1/trading/public-chart/market?instrument=BTCUSD&timeframe=M15&count=100"
    ).json()
    assert market["instrument"] == "BTCUSD" and len(market["items"]) == 100
    assert market["items"][0]["volume"] == "10"
    assert market["quote"]["bid"] == "90120.10" and "spreadCostLot" not in market["quote"]
    assert "structures" in market and market["dailyPivot"]["p"]
    empty = client.get("/v1/trading/public-chart/market?instrument=EURUSD").json()
    assert empty["items"] == [] and not {"quote", "structures", "dailyPivot"} & set(empty)

    assert rt.active_instrument == "XAUUSD" and rt.market_data.instrument == "XAUUSD"
    assert client.get("/v1/trading/public-chart/market?instrument=DOGEUSD").status_code == 422
    assert client.get("/v1/trading/public-chart/activity").json() == before


async def _calendar(_: datetime) -> Any:
    return {"status": "unavailable", "events": []}


@pytest.mark.asyncio
async def test_change_is_measured_from_the_open_at_wib_midnight(tmp_path: Path) -> None:
    rt = await _runtime(tmp_path)
    now = datetime.now(UTC)
    day = int(wib_day_start(now).timestamp())
    bars = [Bar(day - 3600, 1.0, 1.0, 1.0, 1.0), Bar(day, 4000.0, 4001.0, 3999.0, 4000.5)]
    rt.pybots.hub.seed_candles("XAUUSD", "H1", bars)
    gold = (await rt.public_board.build(now=now)).instruments[0]
    assert gold.change_pct == 12.05
    rt.public_board._spark.clear()
    rt.pybots.hub.seed_candles("XAUUSD", "H1", bars[:1])  # no trade yet today
    assert (await rt.public_board.build(now=now)).instruments[0].change_pct is None
