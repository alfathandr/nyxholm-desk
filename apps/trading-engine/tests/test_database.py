"""What SQLite used to guarantee and PostgreSQL does not by itself: one writer, no double orders,
no reads across engine users, and an engine that survives its database going away."""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from app import db
from app.exness.client import ExnessRealAdapter, ExnessRestClient
from app.ledger.store import TradingStore
from app.main import create_app
from app.pybots import orchestrator
from app.pybots.store import PyBotStore
from app.schemas.trading import TradingAutopilotUpdateRequest
from tests import pg
from tests.pg import db_url, engine_settings
from tests.sim_broker import SimRuntime
from tests.test_pybots_f import FakeBroker, _q

WORKERS = 8


def _together(n: int, work: Callable[[int], Any]) -> list[Any]:
    """Run ``work(0..n-1)`` in threads that start at the same moment."""
    gate = threading.Barrier(n)

    def run(i: int) -> Any:
        gate.wait()
        return work(i)

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(run, range(n)))


# -- interface ---------------------------------------------------------------------------------


def test_rows_placeholders_and_params(tmp_path: Path) -> None:
    with db.Database(db_url(tmp_path)).connect() as conn:
        conn.execute("CREATE TABLE t (a TEXT, n BIGINT, x DOUBLE PRECISION)")
        conn.execute("INSERT INTO t VALUES (?, ?, ?)", ("50% ?", True, float("nan")))
        row = conn.execute(
            "SELECT a, n, x FROM t WHERE a = '50% ?' AND a LIKE ?", ("50%",)
        ).fetchone()
        assert row["a"] == row[0] == "50% ?" and row["n"] == 1 and row["x"] is None
        assert dict(row) == {"a": "50% ?", "n": 1, "x": None}
        with pytest.raises(IndexError):
            row["missing"]
        total = conn.execute("SELECT SUM(n) AS s FROM t").fetchone()["s"]
        assert total == 1 and type(total) is int
        conn.execute("INSERT INTO t (a) VALUES (?)", ("nul\x00byte",))
        assert conn.execute("SELECT 1 FROM t WHERE a = 'nulbyte'").fetchone()


def test_missing_url_and_missing_schema_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="TRADING_DATABASE_URL"):
        db.Database("")
    url = db_url(tmp_path).rsplit("%3D", 1)[0] + "%3Dno_such_schema"
    with pytest.raises(RuntimeError, match="no schema"):
        db.Database(url)


def test_transaction_rolls_back_and_a_swallowed_error_is_not_saved(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path))
    with pytest.raises(RuntimeError), store.transaction() as conn:
        conn.execute("UPDATE app_state SET halt_reason = 'x' WHERE id = 1")
        raise RuntimeError
    with pytest.raises(db.Error), store.transaction() as conn:
        conn.execute("UPDATE app_state SET halt_reason = 'x' WHERE id = 1")
        try:
            conn.execute("INSERT INTO app_state (id) VALUES (1)")
        except db.Error:
            pass
    assert store.get_app_state()["halt_reason"] is None


# -- one writer at a time ----------------------------------------------------------------------


def test_read_then_write_loses_nothing(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path))
    with store.transaction() as conn:
        conn.execute("CREATE TABLE counter (n BIGINT NOT NULL)")
        conn.execute("INSERT INTO counter VALUES (0)")

    def bump(_: int) -> None:
        for _ in range(10):
            with store.transaction() as conn:
                n = conn.execute("SELECT n FROM counter").fetchone()["n"]
                conn.execute("UPDATE counter SET n = ?", (n + 1,))

    _together(WORKERS, bump)
    with store.connect() as conn:
        assert conn.execute("SELECT n FROM counter").fetchone()["n"] == WORKERS * 10


def test_audit_chain_from_two_stores(tmp_path: Path) -> None:
    stores = [TradingStore(db_url(tmp_path)) for _ in range(2)]
    _together(WORKERS, lambda i: [stores[i % 2].append_audit("e", {"i": i}) for _ in range(5)])
    assert stores[0].verify_audit_chain().valid
    assert [r.seq for r in stores[0].list_audit_records()] == list(range(1, WORKERS * 5 + 1))


def test_settings_saved_together_keep_each_other(tmp_path: Path) -> None:
    """Both updates merge into the stored values, so neither may start from the old ones."""
    store = TradingStore(db_url(tmp_path))
    for i in range(10):
        note = uuid.uuid4().hex
        seconds = 60 + i
        updates = [
            TradingAutopilotUpdateRequest(strategyPrompt=note),
            TradingAutopilotUpdateRequest(intervalSeconds=seconds),
        ]
        _together(2, lambda n, updates=updates: store.update_autopilot_config(updates[n]))
        cfg = store.get_autopilot_config()
        assert (cfg.strategy_prompt, cfg.interval_seconds) == (note, seconds)


def test_first_start_twice_at_once(tmp_path: Path) -> None:
    url = db_url(tmp_path)
    stores = _together(4, lambda _: TradingStore(url))
    assert {s.get_risk_limits().max_daily_loss_usd for s in stores} == {"2.00"}


# -- orders ------------------------------------------------------------------------------------


def test_bot_order_id_is_used_once(tmp_path: Path) -> None:
    bots = PyBotStore(TradingStore(db_url(tmp_path)))

    def claim(_: int) -> bool:
        return bots.record_order(
            "mm_hunter:XAUUSD:1:buy:1", bot_id="mm_hunter", instrument="XAUUSD", side="buy",
            mode="live", broker_cid="c",
        )

    assert sorted(_together(WORKERS, claim)) == [False] * (WORKERS - 1) + [True]


class IdempotentBroker(FakeBroker):
    """Exness semantics: the same idempotency key returns the original operation."""

    def __init__(self) -> None:
        super().__init__()
        self.executed: dict[str, dict[str, Any]] = {}

    async def answer(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.02)  # a network, so that requests can overtake each other
        return self.handler(request)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or not request.url.path.endswith("/positions"):
            return super().handler(request)
        super().handler(request)
        body, key = self.calls[-1][2], self.calls[-1][4]
        assert key
        if key not in self.executed:
            n = len(self.executed) + 1
            self.executed[key] = {"operation_id": f"op-{n}", "status": "accepted"}
            self.positions.append(
                {
                    "position_id": f"p-{n}", "instrument": body["instrument"],
                    "direction": body.get("direction") or body.get("side"),
                    "volume": body["volume"], "open_price": "3650.300",
                }
            )
        return httpx.Response(202, json=self.executed[key])


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[tuple[TestClient, IdempotentBroker, Any]]:
    app = create_app(engine_settings(tmp_path), auto_connect_exness=False)
    broker = IdempotentBroker()
    rt = app.state.runtime
    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.test", api_key="k",
        private_key=Ed25519PrivateKey.generate(), account_id="777",
        transport=httpx.MockTransport(broker.answer),
    )
    rest.access_point = "https://ap.exness.test"
    rest._account_settings = {"currency": "USD", "account_type": "standard"}  # noqa: SLF001
    with TestClient(app) as client:
        rt.real = ExnessRealAdapter(rest)
        client.portal.call(rt.market_data.publish_tick, _q("XAUUSD", "3650.00", "3650.30"))
        yield client, broker, rt


def _buy(client: TestClient, key: str) -> httpx.Response:
    return client.post(
        "/v1/trading/positions", headers={"Idempotency-Key": key},
        json={"side": "buy", "volume": "0.01", "stopLoss": "3649.00"},
    )


def test_same_key_together_is_one_position(desk: tuple[TestClient, IdempotentBroker, Any]) -> None:
    client, broker, rt = desk
    answers = _together(WORKERS, lambda _: _buy(client, "one-intent"))
    assert 202 in {r.status_code for r in answers}, answers[0].text
    assert len(broker.executed) == len(broker.positions) == 1
    assert {r.json()["operationId"] for r in answers if r.status_code == 202} == {"op-1"}
    with rt.store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_actions").fetchone()[0] == 1


def test_different_keys_together_all_go_through(
    desk: tuple[TestClient, IdempotentBroker, Any],
) -> None:
    client, broker, rt = desk
    limits = rt.store.get_risk_limits()
    # They go one after the other, and here no new quote comes meanwhile.
    roomy = {"max_daily_loss_usd": "50.00", "max_quote_age_ms": 60000}
    rt.store.update_risk_limits(limits.model_copy(update=roomy))
    assert limits.max_open_positions < WORKERS  # a limit for bots, not for the user's own orders
    answers = _together(WORKERS, lambda i: _buy(client, f"intent-{i}"))
    assert [r.status_code for r in answers] == [202] * WORKERS, [r.text for r in answers]
    assert len(broker.positions) == WORKERS


# -- database away -----------------------------------------------------------------------------


def _cut(database: db.Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """Server gone: live connections are killed and new ones are refused."""
    pg.admin().execute(
        "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
        "WHERE pid = ANY(%s)", ([raw.info.backend_pid for raw in database._idle],),  # noqa: SLF001
    )
    monkeypatch.setattr(database, "_url", "postgresql://uji:uji@127.0.0.1:1/uji")


def test_connections_dropped_by_the_server_are_replaced(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path))
    idle = store.database._idle  # noqa: SLF001
    assert idle
    # Waits until each backend is gone; without a timeout the signal may still be in flight.
    pg.admin().execute(
        "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE pid = ANY(%s)",
        ([raw.info.backend_pid for raw in idle],),
    )
    assert store.append_audit("after.restart", {}).seq == 1


def test_order_without_database_never_reaches_the_broker(
    desk: tuple[TestClient, IdempotentBroker, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, broker, rt = desk
    with monkeypatch.context() as away:
        _cut(rt.store.database, away)
        answer = _buy(client, "k1")
        assert answer.status_code == 503
        assert answer.json()["code"] == "database_unavailable"
        assert broker.mutations() == []
    assert _buy(client, "k1").status_code == 202  # back without a restart
    assert len(broker.positions) == 1


def test_kill_switch_closes_positions_without_database(
    desk: tuple[TestClient, IdempotentBroker, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, broker, rt = desk
    assert _buy(client, "k1").status_code == 202
    with monkeypatch.context() as away:
        _cut(rt.store.database, away)
        result = client.portal.call(lambda: rt.trigger_kill_switch(by="t", reason="r"))
        assert result.closed_positions == 1
        assert any("database" in e for e in result.errors)
    assert [c[0] for c in broker.mutations()] == ["POST", "DELETE"]
    assert rt.kill_switch.is_halted()  # the file alone keeps trading halted
    assert _buy(client, "k2").status_code == 422


@pytest.mark.asyncio
async def test_bot_loop_outlives_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = SimRuntime(engine_settings(tmp_path))
    bots = rt.pybots
    monkeypatch.setitem(orchestrator.INTERVALS, "mm_hunter", 0.01)
    cycles = 0

    async def cycle(_bot: str) -> bool:
        nonlocal cycles
        cycles += 1
        bots.store.update_state("mm_hunter", last_error=None)
        return False

    monkeypatch.setattr(bots, "cycle", cycle)
    bots._running = True  # noqa: SLF001
    with monkeypatch.context() as away:
        _cut(rt.store.database, away)
        task = asyncio.create_task(bots._loop("mm_hunter"))  # noqa: SLF001
        while cycles < 3 and not task.done():
            await asyncio.sleep(0.01)
    assert not task.done()
    bots._running = False  # noqa: SLF001
    await task


# -- isolation ---------------------------------------------------------------------------------


def test_one_engine_user_cannot_read_another(tmp_path: Path) -> None:
    """The roles of docs/postgres.md: each engine owns one schema and sees no other."""
    names = [f"iso_{uuid.uuid4().hex[:8]}" for _ in range(2)]
    parts = urlsplit(pg.BASE_URL)
    admin = pg.admin()
    try:
        for name in names:
            admin.execute(f"CREATE ROLE {name} LOGIN PASSWORD 'uji' NOSUPERUSER NOCREATEDB")
            admin.execute(f"CREATE SCHEMA {name} AUTHORIZATION {name}")
            admin.execute(f"ALTER ROLE {name} SET search_path = {name}")
        urls = [
            urlunsplit(parts._replace(netloc=f"{quote(n)}:uji@{parts.netloc.rsplit('@', 1)[1]}"))
            for n in names
        ]
        stores = [TradingStore(u) for u in urls]
        stores[1].append_audit("secret", {})
        with stores[0].connect() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(f"SELECT * FROM {names[1]}.audit_ledger")  # noqa: S608
        assert stores[0].list_audit_records() == []
        for s in stores:
            s.database.close()
    finally:
        for name in names:
            admin.execute(f"DROP SCHEMA IF EXISTS {name} CASCADE")
            admin.execute(f"DROP ROLE IF EXISTS {name}")
