"""Desk event keluar dari engine tanpa secret, token, atau nomor telepon (Fase 4, redaksi)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.notifications import TradeNotifier, scrub_event_payload
from tests.pg import db_url
from tests.sim_broker import SimRuntime

KEY = "EXN-EVT-FAKE-KEY-3a91"
SECRET = "EXN-EVT-FAKE-SECRET-77c0"  # noqa: S105 - nilai palsu untuk uji redaksi
ACTIVE_SECRET = "EXN-ACTIVE-FAKE-SECRET-12ab"  # noqa: S105 - nilai palsu
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJvd25lciJ9.c2lnbmF0dXJlLXBhbHN1"
PHONE = "081234567890"


def _settings(tmp_path: Path) -> Settings:
    return Settings.from_env(
        {
            "NYX_ENV": "test",
            "TRADING_DATA_DIR": str(tmp_path),
            "TRADING_DATABASE_URL": db_url(tmp_path),
            "NYX_TRADING_AI_BRIDGE_URL": "http://gateway:8091",
            "EXN_API_KEY": KEY,
        }
    )


@pytest.mark.asyncio
async def test_emitted_event_masks_secrets_phone_and_tokens(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(500, text="gateway sibuk")  # memicu log peringatan notifier

    rt = SimRuntime(_settings(tmp_path))
    rt.notifier = TradeNotifier(
        rt.settings, transport=httpx.MockTransport(handler), retry_delays=()
    )
    rt.notifier.secrets_fn = rt._notification_secrets
    rt.active_credentials = SimpleNamespace(api_key=KEY, api_secret=ACTIVE_SECRET)  # type: ignore[assignment]
    caplog.set_level(logging.DEBUG)

    rt.notifier.emit(
        {
            "event": "order_rejected",
            "instrument": "XAUUSD",
            "positionId": "6281234567",
            "price": "2650.12",
            "reason": (
                f"Broker menolak: kunci {KEY} rahasia {ACTIVE_SECRET}. Hubungi {PHONE}. "
                f"Sesi {JWT}.. Authorization: Bearer abcdefgh12345678"
            ),
            "apiSecret": SECRET,
            "detail": {"sessionToken": JWT, "note": f"WA {PHONE}"},
        }
    )
    await rt.notifier.drain()

    assert len(captured) == 1
    body = captured[0]
    raw = json.dumps(body)
    for leaked in (KEY, SECRET, ACTIVE_SECRET, JWT, PHONE, "abcdefgh12345678"):
        assert leaked not in raw
        assert leaked not in caplog.text
    assert "0812******90" in body["reason"]
    assert body["apiSecret"] == "[disamarkan]"
    assert body["detail"]["sessionToken"] == "[disamarkan]"
    # Field terstruktur (id, harga) tidak ikut diubah.
    assert body["positionId"] == "6281234567" and body["price"] == "2650.12"
    assert body["category"] == "system_health" and body["severity"] == "warning"


def test_scrub_keeps_numbers_and_masks_free_text_only() -> None:
    out = scrub_event_payload(
        {"reason": f"telepon {PHONE}.", "volume": "0.10", "ticket": "081234567890"}, ()
    )
    assert out == {"reason": "telepon 0812******90.", "volume": "0.10", "ticket": "081234567890"}
