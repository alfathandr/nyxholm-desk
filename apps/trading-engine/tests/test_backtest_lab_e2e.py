"""Backtrade Lab end to end lewat API engine dengan data candle sintetis berformat Exness.

Data Exness nyata tidak tersedia di lingkungan uji (tanpa kredensial, jaringan dibatasi), jadi
candle diisi lewat ``POST /v1/trading/backtest/sync`` dari ``ExnessRestClient`` yang memakai
``httpx.MockTransport``. Transport meniru ``GET /v1/market-data/accounts/{id}/candles``: query
``instrument``, ``timeframe``, ``from``, ``to`` (ISO UTC), respons ``{"candles": [...]}`` dengan
harga berupa string. Harga sintetis deterministik (seed tetap), bukan data pasar nyata.

Cakupan:

* sync semua timeframe, data coverage, satu backtest cepat dan satu AI replay pendek lewat API;
* tanpa look-ahead di tingkat API: data setelah ``cutoff`` diubah drastis, keputusan, trade dan
  payload LLM sampai ``cutoff`` harus identik;
* kontrak bentuk respons untuk UI (``apps/web/.../backtest/__fixtures__/engine-backtest.json``).
  Set ``NYX_WRITE_WEB_FIXTURES=1`` untuk menulis ulang fixture dari respons engine saat ini.
"""

from __future__ import annotations

import json
import os
import random
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from app.backtest import wiring as backtest_wiring
from app.backtest.bars import TF_SECONDS
from app.config import Settings
from app.exness.client import ExnessRealAdapter, ExnessRestClient
from app.main import create_app

T0 = int(datetime(2026, 3, 2, tzinfo=UTC).timestamp())  # Senin 00:00 UTC
DAYS = 5
NOW = T0 + DAYS * 86400  # Sabtu 00:00 UTC, data Senin sampai Jumat
CUTOFF = T0 + 3 * 86400 + 6 * 3600  # Kamis 06:00 UTC
ACCOUNT_ID = "987654"
FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "web/src/components/trading/backtest/__fixtures__/engine-backtest.json"
)

M1 = list[tuple[int, float, float, float, float, float]]


def synth_m1(*, seed: int = 11, start: float = 2900.0) -> M1:
    """Deterministic random walk with drift regimes and occasional liquidity wicks."""
    rng = random.Random(seed)  # noqa: S311 - deterministic synthetic prices
    out: M1 = []
    px = start
    drift = 0.0
    for i in range((NOW - T0) // 60):
        if i % 600 == 0:
            drift = rng.choice((-0.04, 0.0, 0.04))
        o = px
        c = o + drift + rng.gauss(0, 0.4)
        h = max(o, c) + abs(rng.gauss(0, 0.3))
        lo = min(o, c) - abs(rng.gauss(0, 0.3))
        if rng.random() < 0.01:
            if rng.random() < 0.5:
                lo -= 3.0
            else:
                h += 3.0
        out.append((T0 + 60 * i, round(o, 2), round(h, 2), round(lo, 2), round(c, 2), 12.0))
        px = c
    return out


def spike_after(m1: M1, cutoff: int) -> M1:
    """Same history up to ``cutoff``; everything after jumps by hundreds of dollars."""
    return [
        (t, o + 400, h + 900, lo + 400, c + 400, v) if t >= cutoff else (t, o, h, lo, c, v)
        for t, o, h, lo, c, v in m1
    ]


def aggregate(m1: M1, tf_seconds: int) -> list[dict[str, Any]]:
    buckets: dict[int, list[float]] = {}
    for t, o, h, lo, c, v in m1:
        key = t - t % tf_seconds
        b = buckets.get(key)
        if b is None:
            buckets[key] = [o, h, lo, c, v]
        else:
            b[1] = max(b[1], h)
            b[2] = min(b[2], lo)
            b[3] = c
            b[4] += v
    return [
        {
            "time": datetime.fromtimestamp(k, UTC).isoformat().replace("+00:00", "Z"),
            "open": f"{b[0]:.2f}",
            "high": f"{b[1]:.2f}",
            "low": f"{b[2]:.2f}",
            "close": f"{b[3]:.2f}",
            "volume": int(b[4]),
        }
        for k, b in sorted(buckets.items())
    ]


class FakeExnessCandles:
    """MockTransport handler for the Exness candle history endpoint (read only)."""

    def __init__(self, m1: M1) -> None:
        self.by_tf = {tf: aggregate(m1, sec) for tf, sec in TF_SECONDS.items()}
        self.requests: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", "sync hanya boleh membaca"
        if request.url.path != f"/v1/market-data/accounts/{ACCOUNT_ID}/candles":
            return httpx.Response(404, json={"error": "not found"})
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        self.requests.append(q)
        start = datetime.fromisoformat(q["from"].replace("Z", "+00:00")).timestamp()
        end = datetime.fromisoformat(q["to"].replace("Z", "+00:00")).timestamp()
        rows = [
            r
            for r in self.by_tf[q["timeframe"]]
            if start <= datetime.fromisoformat(r["time"].replace("Z", "+00:00")).timestamp() < end
        ]
        return httpx.Response(200, json={"candles": rows})


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=tmp_path,
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="hermes-agent",
        gateway_ai_bridge_url="",
    )


class FakeReplayLlm:
    """Deterministic replay agent: opens once, then holds. Checks every payload for leaks."""

    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    async def __call__(self, settings: Any, system_prompt: str, user_payload: str, **kw: Any):
        assert kw.get("task_role") == "backtrade_replay_agent"
        payload = json.loads(user_payload)
        t = payload["t"]
        # Tidak ada bar M5 yang belum tutup pada saat keputusan.
        assert all(row[0] + 300 <= t for row in payload["recentM5"])
        self.payloads.append(payload)
        bid = payload["bid"]
        if len(self.payloads) == 1:
            decision = {
                "action": "buy",
                "sl": round(bid - 4, 2),
                "tp": round(bid + 8, 2),
                "planZone": [round(bid - 1, 2), round(bid + 1, 2)],
                "detectedGame": "range",
                "chosenTactic": "fade",
                "reason": "uji replay: buy di bawah zona",
            }
        else:
            decision = {"action": "hold", "reason": "tunggu konfirmasi"}
        return {
            "content": json.dumps(decision),
            "modelName": "fake-replay",
            "usage": {"input": 120, "output": 30},
        }


def _boot(
    tmp_path: Path, m1: M1, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, FakeExnessCandles, FakeReplayLlm]:
    monkeypatch.setattr(backtest_wiring, "time", SimpleNamespace(time=lambda: NOW))
    llm = FakeReplayLlm()
    monkeypatch.setattr(backtest_wiring, "invoke_ai_detailed", llm)
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    fake = FakeExnessCandles(m1)
    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="exnsk-test-not-real",
        private_key=Ed25519PrivateKey.generate(),
        account_id=ACCOUNT_ID,
        transport=httpx.MockTransport(fake),
    )
    rest.access_point = "https://ap-test.exness.invalid"
    app.state.runtime.real = ExnessRealAdapter(rest)
    return app, fake, llm


def _wait_done(client: TestClient, run_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        body = client.get(f"/v1/trading/backtest/reports/{run_id}").json()
        if body["status"] in ("done", "failed", "cancelled"):
            return body
        time.sleep(0.05)
    raise AssertionError("backtest tidak selesai dalam 60 detik")


FAST_BODY: dict[str, Any] = {
    "mode": "fast",
    "symbol": "XAUUSD",
    "fromTs": T0 + 2 * 86400,
    "toTs": NOW,
    "warmupHours": 48,
    "strategy": "ema_pullback",
    "strategyParams": {"require_h1": False},
    "spreadOverride": 0.2,
    "accountType": "raw_spread",
    "risk": {"mode": "fixed", "fixedAmount": 10, "maxTotalPositions": 1},
}
REPLAY_BODY: dict[str, Any] = {
    "mode": "ai_replay",
    "symbol": "XAUUSD",
    "fromTs": CUTOFF - 3600,
    "toTs": CUTOFF + 2 * 3600,
    "warmupHours": 48,
    "spreadOverride": 0.2,
    "accountType": "raw_spread",
    "risk": {"mode": "fixed", "fixedAmount": 10},
    "replay": {"heartbeatBars": 6, "maxCalls": 40, "baseDelaySeconds": 0},
}


def _sync_and_run(client: TestClient) -> dict[str, Any]:
    sync = client.post("/v1/trading/backtest/sync", json={"days": DAYS})
    assert sync.status_code == 200, sync.text
    fast = client.post("/v1/trading/backtest/runs", json=FAST_BODY)
    assert fast.status_code == 202, fast.text
    fast_run = _wait_done(client, fast.json()["id"])
    replay = client.post("/v1/trading/backtest/runs", json=REPLAY_BODY)
    assert replay.status_code == 202, replay.text
    replay_run = _wait_done(client, replay.json()["id"])
    return {"sync": sync.json(), "fast": fast_run, "replay": replay_run}


def test_sync_fast_backtest_and_short_replay_via_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, fake, llm = _boot(tmp_path, synth_m1(), monkeypatch)
    with TestClient(app) as client:
        out = _sync_and_run(client)
        sync, fast, replay = out["sync"], out["fast"], out["replay"]

        # Sync membaca semua timeframe dari endpoint candle (GET saja) dan menyimpannya.
        assert sync["status"] == "ok" and sync["symbol"] == "XAUUSD"
        by_tf = {r["timeframe"]: r for r in sync["reports"]}
        assert set(by_tf) == {"M1", "M5", "M15", "H1", "H4"}
        assert by_tf["M1"]["inserted"] == DAYS * 1440
        assert by_tf["M5"]["inserted"] == DAYS * 288
        assert by_tf["H4"]["inserted"] == DAYS * 6
        assert all(r["gaps"] == [] for r in sync["reports"])
        assert {q["instrument"] for q in fake.requests} == {"XAUUSD"}
        assert {q["price_type"] for q in fake.requests} == {"bid"}

        # Sync kedua bersifat inkremental: tidak ada bar baru yang disisipkan.
        again = client.post("/v1/trading/backtest/sync", json={"days": DAYS}).json()
        assert all(r["inserted"] == 0 for r in again["reports"])

        cov = client.get("/v1/trading/backtest/data-coverage?symbol=XAUUSD").json()
        counts = {r["timeframe"]: r["count"] for r in cov["timeframes"]}
        assert counts == {"M1": 7200, "M5": 1440, "M15": 480, "H1": 120, "H4": 30}

        # Backtest cepat selesai dengan trade dan kurva equity.
        assert fast["status"] == "done", fast["error"]
        s = fast["summary"]
        assert s["bars"] == 3 * 288
        assert s["trades"] >= 1 and len(fast["trades"]) >= 1
        assert s["finalBalance"] == pytest.approx(
            1000.0 + sum(t["netPnl"] for t in fast["trades"]), abs=1e-6
        )
        assert fast["equity"] and fast["decisions"]
        assert all(FAST_BODY["fromTs"] <= d["barTs"] <= NOW for d in fast["decisions"])

        # Replay AI pendek: LLM palsu dipanggil, keputusan tersimpan, token terhitung.
        assert replay["status"] == "done", replay["error"]
        rs = replay["summary"]
        assert rs["mode"] == "ai_replay" and rs["bars"] == 36
        assert 1 <= rs["llmCalls"] <= 40 and rs["llmCalls"] == len(llm.payloads)
        assert rs["tokensIn"] == 120 * rs["llmCalls"] and rs["tokensOut"] == 30 * rs["llmCalls"]
        first = replay["decisions"][0]
        assert first["action"] == "buy" and first["model"] == "fake-replay"
        assert replay["replay"]["barsDone"] == 36

        listing = client.get("/v1/trading/backtest/reports").json()["items"]
        assert {fast["id"], replay["id"]} <= {r["id"] for r in listing}

        _check_or_write_web_fixture(
            {
                "coverage": cov,
                "reports": [r for r in listing if r["id"] in (fast["id"], replay["id"])],
                "fast": _trim(fast),
                "replay": _trim(replay),
            }
        )


def test_no_look_ahead_through_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = synth_m1()
    spiked = spike_after(base, CUTOFF)
    results: list[dict[str, Any]] = []
    payloads: list[list[dict[str, Any]]] = []
    candles: list[list[dict[str, Any]]] = []
    for name, data in (("base", base), ("spiked", spiked)):
        app, _fake, llm = _boot(tmp_path / name, data, monkeypatch)
        with TestClient(app) as client:
            results.append(_sync_and_run(client))
            candles.append(
                client.get(
                    "/v1/trading/backtest/candles",
                    params={"symbol": "XAUUSD", "timeframe": "M5", "from": T0, "to": NOW},
                ).json()["items"]
            )
        payloads.append(llm.payloads)
    a, b = results

    # Data memang berubah drastis setelah cutoff dan identik sebelumnya.
    pre = [c for c in candles[0] if c["time"] < CUTOFF]
    assert pre == [c for c in candles[1] if c["time"] < CUTOFF]
    post_a = [c for c in candles[0] if c["time"] >= CUTOFF]
    post_b = [c for c in candles[1] if c["time"] >= CUTOFF]
    assert post_a and all(
        y["close"] - x["close"] >= 399 for x, y in zip(post_a, post_b, strict=True)
    )

    def upto(rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        return [r for r in rows if r[key] <= CUTOFF]

    for mode in ("fast", "replay"):
        ra, rb = a[mode], b[mode]
        assert ra["status"] == rb["status"] == "done"
        da, db = upto(ra["decisions"], "barTs"), upto(rb["decisions"], "barTs")
        assert da == db, f"keputusan {mode} sebelum cutoff berbeda"
        # closeTs adalah waktu buka bar tempat SL/TP tersentuh: bar yang dibuka tepat di cutoff
        # sudah memakai data baru (gap fill di open), jadi batas trade bersifat strict.
        ta = [t for t in ra["trades"] if t["closeTs"] < CUTOFF]
        tb = [t for t in rb["trades"] if t["closeTs"] < CUTOFF]
        assert ta == tb, f"trade {mode} sebelum cutoff berbeda"
        assert [p for p in ra["equity"] if p[0] <= CUTOFF] == [
            p for p in rb["equity"] if p[0] <= CUTOFF
        ]
    assert len(upto(a["fast"]["decisions"], "barTs")) >= 1

    # Payload LLM replay sampai cutoff identik; setelah cutoff, harga di payload ikut berubah.
    pa = [p for p in payloads[0] if p["t"] <= CUTOFF]
    pb = [p for p in payloads[1] if p["t"] <= CUTOFF]
    assert pa and pa == pb
    base_late = {p["t"]: p["bid"] for p in payloads[0] if p["t"] > CUTOFF}
    late = [(base_late[p["t"]], p["bid"]) for p in payloads[1] if p["t"] in base_late]
    assert late and all(y - x >= 399 for x, y in late)
    # Hasil akhir berbeda: bukti data setelah cutoff memang dipakai setelah waktunya tiba.
    assert a["fast"]["summary"] != b["fast"]["summary"]


# -- UI contract ---------------------------------------------------------------------------------


def _trim(run: dict[str, Any]) -> dict[str, Any]:
    """Keep the fixture small: real response, shortened lists."""
    out = dict(run)
    out["trades"] = run["trades"][:8]
    out["decisions"] = run["decisions"][:8]
    eq = run.get("equity") or []
    step = max(1, len(eq) // 40)
    out["equity"] = eq[::step][:40]
    return out


def _keys(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _keys(v) for k, v in obj.items() if k not in _FREE_FORM}
    if isinstance(obj, list):
        return [_keys(obj[0])] if obj and isinstance(obj[0], dict) else []
    return None


# Keys whose children depend on the data, not on the response contract.
_FREE_FORM = frozenset({"exitReasons", "blocked", "raw", "params", "largestGaps", "execution"})


def _check_or_write_web_fixture(payload: dict[str, Any]) -> None:
    if os.environ.get("NYX_WRITE_WEB_FIXTURES") == "1":
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        return
    assert FIXTURE.exists(), "fixture UI belum ada; jalankan dengan NYX_WRITE_WEB_FIXTURES=1"
    stored = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert _keys(stored) == _keys(payload), (
        "bentuk respons backtest engine berubah; perbarui types.ts UI lalu tulis ulang fixture "
        "dengan NYX_WRITE_WEB_FIXTURES=1"
    )


def test_gap_shape_matches_ui_contract() -> None:
    """``CoverageGap`` di UI membaca ``startTs``; jaga nama field dari ``Gap.to_dict``."""
    from app.backtest.sync import Gap

    assert set(Gap(1, 2, 3, "missing").to_dict()) == {"startTs", "endTs", "missingBars", "kind"}
