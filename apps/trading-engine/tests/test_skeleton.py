"""Smoke tests for Milestone 1 trading-engine skeleton and Docker *_FILE secret loader."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.pg import db_url, engine_settings


def test_settings_reads_docker_secret_files_and_detects_real_config(tmp_path: Path) -> None:
    key_file = tmp_path / "exness_api_key"
    secret_file = tmp_path / "exness_api_secret"
    acct_file = tmp_path / "exness_account_id"
    key_file.write_text("exnsk-live-demo\n", encoding="utf-8")
    secret_file.write_text("0" * 128 + "\n", encoding="utf-8")
    acct_file.write_text("123456789\n", encoding="utf-8")

    cfg = Settings.from_env(
        {
            "NYX_ENV": "prod",
            "TRADING_DATA_DIR": str(tmp_path),
            "TRADING_DATABASE_URL": db_url(tmp_path),
            "EXN_DISCOVERY_BASE_URL": "https://api.exness.com/",
            "EXN_API_KEY_FILE": str(key_file),
            "EXN_API_SECRET_FILE": str(secret_file),
            "EXN_ACCOUNT_ID_FILE": str(acct_file),
        }
    )

    assert cfg.exness_discovery_base_url == "https://api.exness.com"
    assert cfg.exness_api_key == "exnsk-live-demo"
    assert cfg.exness_account_id == "123456789"
    assert cfg.real_account_configured is True


def test_settings_fail_closed_when_secrets_missing_or_empty(tmp_path: Path) -> None:
    empty_file = tmp_path / "empty"
    empty_file.write_text("   \n", encoding="utf-8")

    cfg = Settings.from_env(
        {
            "TRADING_DATA_DIR": str(tmp_path),
            "TRADING_DATABASE_URL": db_url(tmp_path),
            "EXN_API_KEY_FILE": str(empty_file),
            "EXN_API_SECRET_FILE": str(tmp_path / "nonexistent"),
            "EXN_ACCOUNT_ID_FILE": str(empty_file),
        }
    )

    assert cfg.real_account_configured is False


def test_healthz_and_skeleton_status_endpoint(tmp_path: Path) -> None:
    cfg = engine_settings(tmp_path)
    client = TestClient(create_app(cfg))

    health = client.get("/healthz")
    assert health.status_code == 200
    # Answers without a token, so nothing about the account may appear here.
    feed = {"status": "not_configured", "reconnects": 0, "priceAgeSeconds": None}
    assert health.json() == {"status": "ok", "feed": feed}
    assert health.headers["cache-control"] == "no-store"

    status = client.get("/v1/trading/status")
    assert status.status_code == 200
    body = status.json()
    assert body["mode"] == "none"
    assert body["instrument"] == "XAUUSD"
    assert body["autopilotPhase"] == "off"
    assert body["realAccountConfigured"] is False
    assert body["haltActive"] is False
