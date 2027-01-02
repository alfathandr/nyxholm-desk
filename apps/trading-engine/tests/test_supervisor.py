"""One process per user: start, restart, isolation, memory, and what happens without the gateway."""

from __future__ import annotations

import http.server
import json
import os
import socket
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import healthcheck, supervisor
from app.ai.client import AIInvokeError, invoke_ai_detailed
from app.config import Settings
from app.main import create_app
from app.supervisor import MIB, Spec, Supervisor, available_bytes
from tests.pg import db_url

TOKEN = "supervisor-token-with-32-characters"  # noqa: S105
CHILD = """
import http.server, os, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers()
        self.wfile.write(repr(sorted(os.environ.items())).encode())
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Answer:
    status = 200

    def __init__(self, body: dict[str, Any]) -> None:
        self._body = json.dumps(body).encode()

    def read(self, _n: int) -> bytes:
        return self._body

    def __enter__(self) -> Answer:
        return self

    def __exit__(self, *_a: object) -> None:
        pass


class Gateway:
    def __init__(self) -> None:
        self.engines: list[dict[str, Any]] = []
        self.reports: list[dict[str, Any]] = []
        self.tokens: list[str | None] = []
        self.status = 200
        self.removed: list[str] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                outer.tokens.append(self.headers.get("Authorization"))
                size = int(self.headers["Content-Length"])
                outer.reports.append(json.loads(self.rfile.read(size)))
                self.send_response(outer.status)
                self.end_headers()
                body = {"engines": outer.engines, "removed": outer.removed}
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *_a: Any) -> None:
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, name: str, *, ai: bool = False) -> int:
        port = free_port()
        self.engines.append(
            {
                "id": name,
                "port": port,
                "token": f"{name}.token",
                "databaseUrl": f"db-{name}",
                "ai": ai,
            }
        )
        return port


class SmallChildren(Supervisor):
    def command(self, spec: Spec) -> list[str]:
        return [sys.executable, "-c", CHILD, str(spec.port)]


@pytest.fixture
def gateway() -> Iterator[Gateway]:
    g = Gateway()
    yield g
    g.server.shutdown()


@pytest.fixture
def sup(gateway: Gateway, tmp_path: Path) -> Iterator[Supervisor]:
    env = {"PATH": os.environ["PATH"], "HERMES_DEFAULT_API_KEY": "rahasia", "NYX_ENV": "prod"}
    s = SmallChildren(gateway.url, TOKEN, tmp_path, env)
    s._available = lambda: 4096 * MIB  # type: ignore[method-assign]
    yield s
    s._stop(list(s._engines.values()))


def until(sup: Supervisor, done: Callable[[], bool], limit: float = 15) -> None:
    deadline = time.monotonic() + limit
    while not done():
        assert time.monotonic() < deadline, sup.report()
        sup.step()
        time.sleep(0.05)


def running(sup: Supervisor) -> set[str]:
    return {k for k, v in sup.report()["engines"].items() if v["state"] == "running"}


def child_env(port: int) -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r:  # noqa: S310
        return r.read().decode()


def test_each_engine_gets_only_its_own_settings(
    sup: Supervisor, gateway: Gateway, tmp_path
) -> None:
    a, b = gateway.add("admin", ai=True), gateway.add("teman")
    until(sup, lambda: running(sup) == {"admin", "teman"})
    mine, his = child_env(a), child_env(b)
    assert "('NYX_AI_ENABLED', '1')" in mine and "('NYX_AI_ENABLED', '0')" in his
    for text, other in ((mine, "teman"), (his, "admin")):
        assert other not in text and "rahasia" not in text and TOKEN not in text
    host = gateway.url.removeprefix("http://")
    assert f"('HTTPS_PROXY', 'http://engine:teman.token@{host}')" in his
    assert {p.name for p in tmp_path.iterdir() if p.is_dir()} == {"admin", "teman"}
    assert set(gateway.tokens) == {f"Bearer {TOKEN}"}
    sup.step()
    last = gateway.reports[-1]
    assert last["availableBytes"] == 4096 * MIB
    assert last["engines"]["teman"]["rssBytes"] > MIB


def test_a_dead_engine_comes_back_and_the_other_never_stops(
    sup: Supervisor, gateway: Gateway
) -> None:
    gateway.add("a")
    gateway.add("b")
    until(sup, lambda: running(sup) == {"a", "b"})
    a, b = (sup._engines[k].process.pid for k in "ab")  # type: ignore[union-attr]
    os.kill(a, 9)
    until(sup, lambda: sup.report()["engines"]["a"]["restarts"] == 1)
    assert "b" in running(sup)
    until(sup, lambda: running(sup) == {"a", "b"})
    assert sup._engines["a"].process.pid != a  # type: ignore[union-attr]
    assert sup._engines["b"].process.pid == b  # type: ignore[union-attr]


def test_engines_survive_a_missing_or_failing_gateway(sup: Supervisor, gateway: Gateway) -> None:
    gateway.add("a")
    until(sup, lambda: running(sup) == {"a"})
    pid = sup._engines["a"].process.pid  # type: ignore[union-attr]
    gateway.engines, gateway.status = [], 503
    assert sup.step() is False
    gateway.status, gateway.engines = 200, [{"id": "a"}]  # an incomplete entry
    assert sup.step() is False
    sup._gateway = "127.0.0.1:1"
    assert sup.step() is False
    assert running(sup) == {"a"} and sup._engines["a"].process.pid == pid  # type: ignore[union-attr]


def test_a_removed_engine_stops_and_a_changed_one_restarts(
    sup: Supervisor, gateway: Gateway
) -> None:
    gateway.add("a")
    gateway.add("b")
    until(sup, lambda: running(sup) == {"a", "b"})
    a, b = (sup._engines[k].process for k in "ab")
    gateway.engines = [{**gateway.engines[1], "ai": True}]
    until(sup, lambda: running(sup) == {"b"})
    assert a.poll() is not None and b.poll() is not None  # type: ignore[union-attr]
    assert "('NYX_AI_ENABLED', '1')" in child_env(gateway.engines[0]["port"])


def test_the_files_of_a_deleted_user_go(sup: Supervisor, gateway: Gateway, tmp_path: Path) -> None:
    for name in ("a", "b"):
        gateway.add(name)
        (tmp_path / name).mkdir()
        (tmp_path / name / "audit.jsonl").write_text("x")
    gateway.engines = gateway.engines[:1]
    gateway.removed = ["b", "a", "..", "../" + tmp_path.name]  # "a" runs again, the rest is no id
    sup.step()
    assert not (tmp_path / "b").exists() and (tmp_path / "a" / "audit.jsonl").exists()


def test_no_engine_starts_without_memory(sup: Supervisor, gateway: Gateway) -> None:
    gateway.add("a")
    gateway.add("b")
    # Room for one: the second must wait until the first has settled.
    sup._available = lambda: 700 * MIB  # type: ignore[method-assign]
    until(sup, lambda: running(sup) == {"a"})
    assert sup.report()["engines"]["b"]["state"] == "no_memory"
    sup._available = lambda: 2000 * MIB  # type: ignore[method-assign]
    until(sup, lambda: running(sup) == {"a", "b"})


def test_an_engine_over_its_limit_is_replaced(sup, gateway, monkeypatch) -> None:
    gateway.add("a")
    until(sup, lambda: running(sup) == {"a"})
    monkeypatch.setattr(supervisor, "MAX_RSS_BYTES", MIB)
    sup.step()
    assert sup.report()["engines"]["a"]["restarts"] == 1


def test_available_memory_is_the_smaller_of_server_and_container(tmp_path: Path) -> None:
    (tmp_path / "proc").mkdir()
    (tmp_path / "proc/meminfo").write_text("MemTotal: 8 kB\nMemAvailable:  4096 kB\n")
    assert available_bytes(tmp_path) == 4 * MIB
    cgroup = tmp_path / "sys/fs/cgroup"
    cgroup.mkdir(parents=True)
    (cgroup / "memory.max").write_text("max\n")
    assert available_bytes(tmp_path) == 4 * MIB
    (cgroup / "memory.max").write_text(str(3 * MIB))
    (cgroup / "memory.current").write_text(str(2 * MIB))
    (cgroup / "memory.stat").write_text(f"anon 1\ninactive_file {MIB}\n")
    assert available_bytes(tmp_path) == 2 * MIB


def test_the_report_and_the_heartbeat_show_every_engine(
    sup: Supervisor, gateway: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway.add("a")
    until(sup, lambda: running(sup) == {"a"})
    engine = sup._engines["a"]
    assert sup.report()["engines"]["a"]["feed"] is None  # an answer without one is no error
    feed = {"status": "connected", "reconnects": 2, "priceAgeSeconds": 1}
    monkeypatch.setattr(sup._http, "open", lambda *_a, **_k: Answer({"feed": feed}))
    assert sup._healthy(engine)
    report = sup.report()
    assert report["maxEngineBytes"] == supervisor.MAX_RSS_BYTES
    assert report["engines"]["a"]["feed"] == feed
    assert report["engines"]["a"]["uptimeSeconds"] >= 0

    # An engine that keeps dying is silent for longer and longer, however often it is started.
    monkeypatch.undo()
    engine.answered_at -= 300
    monkeypatch.setattr(sup, "_healthy", lambda _e: False)
    sup._stop([engine])
    sup._retry_later(engine, time.monotonic())
    sup.tend()
    sup._beat()
    name, state, silent = (tmp_path / supervisor.HEARTBEAT).read_text().split()
    assert (name, state) == ("a", "starting") and int(silent) >= 300
    assert sup.report()["engines"]["a"]["feed"] is None


def test_healthcheck_follows_the_supervisor(sup, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TRADING_DATA_DIR", str(tmp_path))
    assert healthcheck.main() == 1
    beat = tmp_path / supervisor.HEARTBEAT
    beat.touch()
    now = time.time()
    os.utime(beat, (now, now))
    assert healthcheck.main() == 0
    os.utime(beat, (now - 600, now - 600))
    assert healthcheck.main() == 1


# The engine itself


def engine(tmp_path: Path, **env: str) -> TestClient:
    settings = Settings.from_env(
        {
            "TRADING_DATA_DIR": str(tmp_path),
            "TRADING_DATABASE_URL": db_url(tmp_path),
            **env,
        }
    )
    return TestClient(create_app(settings, auto_connect_exness=False))


def test_engine_answers_only_to_its_token(tmp_path: Path) -> None:
    with engine(tmp_path, NYX_ENGINE_TOKEN="a.token") as c:  # noqa: S106
        assert c.get("/healthz").status_code == 200
        for headers in ({}, {"Authorization": "Bearer b.token"}, {"Authorization": "a.token"}):
            assert c.get("/v1/trading/status", headers=headers).status_code == 401
            assert c.get("/tidak-ada", headers=headers).status_code == 401
        good = {"Authorization": "Bearer a.token"}
        assert c.get("/v1/trading/status", headers=good).status_code == 200
        with pytest.raises(WebSocketDisconnect), c.websocket_connect("/v1/trading/ws"):
            pass
        with c.websocket_connect("/v1/trading/ws", headers=good) as ws:
            assert ws.receive_json()


@pytest.mark.asyncio
async def test_engine_without_ai_refuses_and_never_calls(tmp_path: Path) -> None:
    with engine(tmp_path, NYX_AI_ENABLED="0") as c:
        for path in ("autopilot/state", "chat/stream", "python-bots/mm_hunter/ai-autopilot"):
            r = c.get(f"/v1/trading/{path}")
            assert (r.status_code, r.json()["code"]) == (403, "ai_disabled"), path
        assert c.get("/v1/trading/python-bots").status_code == 200
    settings = Settings.from_env(
        {
            "NYX_AI_ENABLED": "0",
            "NYX_TRADING_AI_BRIDGE_URL": "http://gateway",
            "HERMES_DEFAULT_BASE_URL": "http://hermes",
        }
    )
    with pytest.raises(AIInvokeError, match="tidak tersedia"):
        await invoke_ai_detailed(settings, "s", "u")


def test_production_needs_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NYX_ENV", "prod")
    monkeypatch.delenv("NYX_ENGINE_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="NYX_ENGINE_TOKEN"):
        create_app()
