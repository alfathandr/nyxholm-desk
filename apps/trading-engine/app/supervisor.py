"""Runs one trading engine per user inside the engine container.

Every few seconds it reports to the gateway and receives the engines that should run. Each engine
is its own process with its own port, data directory, database user and token, so one that crashes
or grows does not touch the others. The gateway needs no access to Docker.

Anything other than a complete answer means "keep what is running": a gateway that restarts must
not stop an engine that guards open positions. Standard library only, because this process stays
resident next to the engines.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

logger = logging.getLogger("nyxholm.supervisor")

MIB = 1024 * 1024
SYNC_SECONDS = 3.0
MAX_RSS_BYTES = 512 * MIB
# A fresh engine takes about 100 MiB and grows afterwards. New ones count at their full limit
# until they settle.
SETTLE_SECONDS = 60.0
HEALTH_TIMEOUT_SECONDS = 3.0
# Starting includes creating the tables. A running engine that stays silent this long is replaced.
SILENT_SECONDS = 90.0
STOP_SECONDS = 20.0
MAX_BACKOFF_SECONDS = 60.0
STABLE_SECONDS = 300.0
HEARTBEAT = ".supervisor"
SYNC_PATH = "/internal/engines/sync"

# Only these reach an engine. Hermes addresses and keys are not among them: AI goes through the
# gateway.
_PASS = (
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ", "VIRTUAL_ENV", "PYTHONPATH",
    "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED", "NYX_ENV", "NYX_LOG_LEVEL", "TRADING_HTTP_HOST",
    "TRADING_INSTRUMENT", "TRADING_BOT_COOLDOWN_SECONDS", "TRADING_BOT_LOOP_INTERVAL_SECONDS",
    "PYBOTS_LIVE_MULTI_INSTRUMENT", "EXN_DISCOVERY_BASE_URL", "GIT_COMMIT", "BUILD_TIME",
)
_ID = re.compile(r"^[0-9A-Za-z-]{1,64}$")


@dataclass(frozen=True, slots=True)
class Spec:
    id: str
    port: int
    token: str = field(repr=False)
    database_url: str = field(repr=False)
    ai: bool = False

    @classmethod
    def parse(cls, raw: Mapping[str, Any]) -> Spec:
        spec = cls(
            str(raw["id"]),
            int(raw["port"]),
            str(raw["token"]),
            str(raw["databaseUrl"]),
            raw["ai"] is True,
        )
        # The id names a directory.
        if not _ID.match(spec.id) or not spec.token or not spec.database_url:
            raise ValueError("incomplete engine")
        return spec


@dataclass(slots=True)
class Engine:
    spec: Spec
    process: subprocess.Popen[bytes] | None = None
    state: str = "starting"
    started_at: float = 0.0
    healthy_at: float = 0.0
    # Unlike healthy_at this is never moved by a start, so it shows an engine that keeps failing.
    answered_at: float = field(default_factory=time.monotonic)
    retry_at: float = 0.0
    failures: int = 0
    restarts: int = 0
    rss: int = 0
    feed: dict[str, Any] | None = None


def available_bytes(root: Path = Path("/")) -> int:
    """Memory that can still be used: of the server, or of this container when that is less."""
    server = 0
    for line in (root / "proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            server = int(line.split()[1]) * 1024
    try:
        cgroup = root / "sys/fs/cgroup"
        limit = (cgroup / "memory.max").read_text().strip()
        if limit == "max":
            return server
        used = int((cgroup / "memory.current").read_text())
        cache = 0
        for line in (cgroup / "memory.stat").read_text().splitlines():
            if line.startswith("inactive_file "):
                cache = int(line.split()[1])
        return min(server, max(0, int(limit) - used + cache))
    except (OSError, ValueError):
        return server


def rss_bytes(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


class Supervisor:
    def __init__(
        self, gateway_url: str, token: str, data_dir: Path, env: Mapping[str, str]
    ) -> None:
        parts = urlsplit(gateway_url)
        if parts.scheme != "http" or not parts.hostname or len(token) < 32:
            raise ValueError("NYX_GATEWAY_INTERNAL_URL and a token of 32+ characters are required")
        self._gateway = parts.netloc
        self._token = token
        self._data = data_dir
        self._env = env
        self._engines: dict[str, Engine] = {}
        self._available = available_bytes
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="health")
        # Never through a proxy from the environment: both calls stay on the internal network.
        self._http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.stopping = threading.Event()

    # The gateway

    def report(self) -> dict[str, Any]:
        now = time.monotonic()
        engines = {
            e.spec.id: {
                "state": e.state,
                "rssBytes": e.rss,
                "restarts": e.restarts,
                "uptimeSeconds": int(now - e.started_at) if e.process is not None else 0,
                "feed": e.feed,
            }
            for e in self._engines.values()
        }
        return {
            "engines": engines,
            "availableBytes": self._available(),
            "maxEngineBytes": MAX_RSS_BYTES,
        }

    def fetch(self) -> tuple[list[Spec], list[str]]:
        """The engines to run, and the ids of deleted users whose files can go."""
        request = urllib.request.Request(  # noqa: S310
            f"http://{self._gateway}{SYNC_PATH}",
            data=json.dumps(self.report()).encode(),
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        with self._http.open(request, timeout=30) as resp:
            answer = json.load(resp)
        removed = [str(x) for x in answer.get("removed") or []]
        return [Spec.parse(raw) for raw in answer["engines"]], removed

    # One engine

    def environment(self, spec: Spec) -> dict[str, str]:
        env = {k: self._env[k] for k in _PASS if k in self._env}
        # The gateway knows the engine by the token in this address.
        gateway = f"http://engine:{quote(spec.token, safe='')}@{self._gateway}"
        env |= {
            "TRADING_HTTP_PORT": str(spec.port),
            "TRADING_DATA_DIR": str(self._data / spec.id),
            "TRADING_DATABASE_URL": spec.database_url,
            "NYX_ENGINE_TOKEN": spec.token,
            "NYX_ENGINE_LABEL": spec.id[:8],
            "NYX_AI_ENABLED": "1" if spec.ai else "0",
            "HTTPS_PROXY": gateway,
            "NYX_TRADING_AI_BRIDGE_URL": gateway,
        }
        return env

    def command(self, spec: Spec) -> list[str]:
        host = self._env.get("TRADING_HTTP_HOST", "127.0.0.1")
        return [
            sys.executable, "-m", "uvicorn", "app.main:app",
            "--host", host, "--port", str(spec.port),
            "--no-access-log", "--timeout-graceful-shutdown", "8",
        ]

    def _start(self, e: Engine, now: float) -> None:
        settling = sum(
            max(0, MAX_RSS_BYTES - o.rss)
            for o in self._engines.values()
            if o.process is not None and now - o.started_at < SETTLE_SECONDS
        )
        free = self._available() - settling
        if free < MAX_RSS_BYTES:
            if e.state != "no_memory":
                logger.error("engine %s not started: %d MiB free", e.spec.id, free // MIB)
            e.state = "no_memory"
            return
        directory = self._data / e.spec.id
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        e.process = subprocess.Popen(self.command(e.spec), env=self.environment(e.spec))  # noqa: S603
        e.state, e.started_at, e.healthy_at = "starting", now, now
        logger.info("engine %s started on port %d (pid %d)", e.spec.id, e.spec.port, e.process.pid)

    def _retry_later(self, e: Engine, now: float) -> None:
        if e.healthy_at - e.started_at > STABLE_SECONDS:
            e.failures = 0
        e.retry_at = now + min(MAX_BACKOFF_SECONDS, 2.0**e.failures)
        e.failures = min(e.failures + 1, 10)
        e.restarts += 1
        e.process, e.state, e.rss, e.feed = None, "starting", 0, None

    def _healthy(self, e: Engine) -> bool:
        try:
            url = f"http://127.0.0.1:{e.spec.port}/healthz"
            with self._http.open(url, timeout=HEALTH_TIMEOUT_SECONDS) as resp:
                body = resp.read(4096)
                ok = resp.status == 200
        except (OSError, urllib.error.URLError, ValueError):
            return False
        try:
            feed = json.loads(body).get("feed")
        except (ValueError, AttributeError):
            feed = None
        e.feed = feed if isinstance(feed, dict) else None
        return ok

    def _stop(self, engines: list[Engine]) -> None:
        """SIGTERM first: the engine closes its sockets and database, but never its positions."""
        running = [e for e in engines if e.process is not None]
        for e in running:
            e.process.terminate()  # type: ignore[union-attr]
        deadline = time.monotonic() + STOP_SECONDS
        for e in running:
            try:
                e.process.wait(max(0.1, deadline - time.monotonic()))  # type: ignore[union-attr]
            except subprocess.TimeoutExpired:
                e.process.kill()  # type: ignore[union-attr]
                e.process.wait()  # type: ignore[union-attr]
            e.process, e.rss = None, 0

    # All engines

    def apply(self, specs: list[Spec]) -> None:
        wanted = {s.id: s for s in specs}
        gone = [e for e in self._engines.values() if wanted.get(e.spec.id) != e.spec]
        if gone:
            logger.info("stopping %s", ", ".join(e.spec.id for e in gone))
            self._stop(gone)
            for e in gone:
                del self._engines[e.spec.id]
        for spec in specs:
            self._engines.setdefault(spec.id, Engine(spec))

    def tend(self) -> None:
        """Look after every engine once. Works without the gateway."""
        now = time.monotonic()
        running = [e for e in self._engines.values() if e.process is not None]
        answers = self._pool.map(self._healthy, running)
        health = {e.spec.id: ok for e, ok in zip(running, answers, strict=True)}
        for e in list(self._engines.values()):
            if self.stopping.is_set():
                return
            if e.process is None:
                if now >= e.retry_at:
                    self._start(e, now)
                continue
            code = e.process.poll()
            if code is not None:
                logger.error("engine %s exited with code %d", e.spec.id, code)
                self._retry_later(e, now)
                continue
            e.rss = rss_bytes(e.process.pid)
            if health[e.spec.id]:
                e.healthy_at = e.answered_at = now
                e.state = "running"
            silent = now - e.healthy_at
            if e.rss > MAX_RSS_BYTES or silent > SILENT_SECONDS:
                logger.error(
                    "engine %s restarted: %d MiB, silent %.0f s", e.spec.id, e.rss // MIB, silent
                )
                self._stop([e])
                self._retry_later(e, now)

    def step(self) -> bool:
        try:
            specs, removed = self.fetch()
        except Exception as exc:  # noqa: BLE001 - any doubt keeps the running engines
            logger.warning(
                "gateway not reachable, keeping %d engines (%s)",
                len(self._engines),
                type(exc).__name__,
            )
            self.tend()
            return False
        self.apply(specs)
        for engine_id in removed:
            if _ID.match(engine_id) and engine_id not in self._engines:
                shutil.rmtree(self._data / engine_id, ignore_errors=True)
        self.tend()
        return True

    def _beat(self) -> None:
        """The container health check reads the age of this file, and deploy/scripts/detak.sh its
        lines: id, state, and the seconds since the engine last answered."""
        now = time.monotonic()
        lines = [
            f"{e.spec.id} {e.state} {int(now - e.answered_at)}\n"
            for e in self._engines.values()
        ]
        with suppress(OSError):
            part = self._data / f"{HEARTBEAT}.part"
            part.write_text("".join(lines))
            part.replace(self._data / HEARTBEAT)

    def run(self) -> None:
        try:
            while not self.stopping.is_set():
                self.step()
                self._beat()
                self.stopping.wait(SYNC_SECONDS)
        finally:
            self._stop(list(self._engines.values()))
            self._pool.shutdown(wait=False)
            logger.info("all engines stopped")


def from_env(env: Mapping[str, str], cls: type[Supervisor] = Supervisor) -> Supervisor:
    token_file = Path(env.get("NYX_ENGINES_TOKEN_FILE") or "/run/secrets/engines_token")
    return cls(
        env.get("NYX_GATEWAY_INTERNAL_URL", ""),
        token_file.read_text().strip(),
        Path(env.get("TRADING_DATA_DIR", "/data")),
        env,
    )


def main(cls: type[Supervisor] = Supervisor) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    supervisor = from_env(os.environ, cls)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: supervisor.stopping.set())
    supervisor.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
