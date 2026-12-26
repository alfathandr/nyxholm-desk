"""Strategy seed export and re-import: no duplicates, no content loss, broken files rejected."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.strategies.runtime_vars import SEED_DIR
from app.strategies.store import MAX_MARKDOWN_CHARS, SEED_FILES, validate_markdown
from tests.pg import db_url
from tests.sim_broker import sim_app

LIST_URL = "/v1/trading/strategies"
IMPORT_URL = "/v1/trading/strategies/import"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=tmp_path,
        database_url=db_url(tmp_path),
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="http://mock-hermes.local/v1",
        hermes_api_key="test-key",
        hermes_model="hermes-agent",
    )


def _export(listing: dict[str, Any]) -> dict[str, str]:
    """Export shape: one markdown per document key ("general" or "profile:<key>")."""
    out = {"general": listing["general"]["markdown"]}
    for profile_key, doc in listing["profiles"].items():
        out[f"profile:{profile_key}"] = doc["markdown"]
    return out


def _import_body(doc_key: str, markdown: str) -> dict[str, Any]:
    if doc_key == "general":
        return {"scope": "general", "profileKey": None, "markdown": markdown}
    return {"scope": "profile", "profileKey": doc_key.split(":", 1)[1], "markdown": markdown}


def _active_keys(listing: dict[str, Any]) -> set[str]:
    keys = {"general"} if listing["general"] is not None else set()
    keys.update(f"profile:{k}" for k in listing["profiles"])
    return keys


def _stored_versions(app: Any, doc_key: str) -> list[int]:
    with app.state.runtime.store.connect() as conn:
        rows = conn.execute(
            "SELECT version FROM strategy_documents WHERE doc_key = ? ORDER BY version",
            (doc_key,),
        ).fetchall()
    return [int(r["version"]) for r in rows]


def test_seed_export_and_reimport_keeps_content_without_duplicates(tmp_path: Path) -> None:
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        before = client.get(LIST_URL).json()
        exported = _export(before)
        assert set(exported) == {"general", *(f"profile:{k}" for k in before["profiles"])}

        # Export matches the seed files on disk, so nothing was lost on the first load.
        for doc_key, markdown in exported.items():
            seed_text = (SEED_DIR / SEED_FILES[doc_key]).read_text(encoding="utf-8")
            assert markdown == validate_markdown(seed_text), doc_key

        for doc_key, markdown in exported.items():
            versions_before = _stored_versions(app, doc_key)
            resp = client.post(IMPORT_URL, json=_import_body(doc_key, markdown))
            assert resp.status_code == 201, resp.text
            assert resp.json()["markdown"] == markdown
            # Exactly one new row per re-import; no extra or missing version.
            assert _stored_versions(app, doc_key) == [*versions_before, versions_before[-1] + 1]

        after = client.get(LIST_URL).json()
        assert _active_keys(after) == _active_keys(before)
        assert _export(after) == exported
        assert after["general"]["title"] == before["general"]["title"]
        assert after["general"]["version"] == before["general"]["version"] + 1


def test_reimport_same_document_updates_version_not_entries(tmp_path: Path) -> None:
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        before = client.get(LIST_URL).json()
        pro_before = before["profiles"]["pro"]
        keys_before = _active_keys(before)

        edited = "# Pro Versi Owner\nPakai {{symbol}} dengan batas risiko dari engine.\n"
        resp = client.post(IMPORT_URL, json=_import_body("profile:pro", edited))
        assert resp.status_code == 201, resp.text
        assert resp.json()["version"] == pro_before["version"] + 1
        assert resp.json()["title"] == "Pro Versi Owner"

        after = client.get(LIST_URL).json()
        assert _active_keys(after) == keys_before
        assert after["profiles"]["pro"]["version"] == pro_before["version"] + 1
        assert after["profiles"]["pro"]["markdown"] == validate_markdown(edited)
        assert after["general"] == before["general"]  # other documents untouched

        # Old version stays as history; the version sequence has no gaps or duplicates.
        versions = _stored_versions(app, "profile:pro")
        assert versions == list(range(1, pro_before["version"] + 2))

        # Re-importing identical content again is again one new version, one active entry.
        again = client.post(IMPORT_URL, json=_import_body("profile:pro", edited))
        assert again.status_code == 201
        assert again.json()["version"] == pro_before["version"] + 2
        assert _active_keys(client.get(LIST_URL).json()) == keys_before

        # The API keys updates by scope and profileKey. An explicit "id" is not accepted,
        # so an import cannot target an existing record by id.
        with_id = client.post(
            IMPORT_URL, json={**_import_body("profile:pro", edited), "id": pro_before["id"]}
        )
        assert with_id.status_code == 422


@pytest.mark.parametrize(
    ("body", "detail_fragment"),
    [
        (
            {"scope": "general", "markdown": "   \n"},
            "Markdown tidak boleh kosong",
        ),
        (
            {"scope": "profile", "profileKey": "bogus", "markdown": "# X\nIsi"},
            "profileKey tidak dikenal: bogus",
        ),
        (
            {"scope": "profile", "markdown": "# X\nIsi"},
            "profileKey tidak dikenal: (kosong)",
        ),
        (
            {"scope": "general", "profileKey": "pro", "markdown": "# X\nIsi"},
            "profileKey harus kosong untuk scope general",
        ),
    ],
)
def test_broken_import_is_rejected_with_clear_message(
    tmp_path: Path, body: dict[str, Any], detail_fragment: str
) -> None:
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        before = client.get(LIST_URL).json()
        resp = client.post(IMPORT_URL, json=body)

        assert resp.status_code == 422
        assert resp.headers["content-type"].startswith("application/problem+json")
        payload = resp.json()
        assert payload["code"] == "invalid_strategy"
        assert payload["title"] == "Dokumen strategi tidak valid"
        assert detail_fragment in payload["detail"]

        # A rejected import writes nothing.
        assert client.get(LIST_URL).json() == before


def test_malformed_import_payloads_are_rejected_without_writes(tmp_path: Path) -> None:
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        before = client.get(LIST_URL).json()
        general_versions = _stored_versions(app, "general")

        not_json = client.post(
            IMPORT_URL, content="{bukan json", headers={"content-type": "application/json"}
        )
        missing_markdown = client.post(IMPORT_URL, json={"scope": "general"})
        unknown_scope = client.post(IMPORT_URL, json={"scope": "lain", "markdown": "# X"})
        too_long = client.post(
            IMPORT_URL,
            json={"scope": "general", "markdown": "x" * (MAX_MARKDOWN_CHARS + 1)},
        )

        for resp in (not_json, missing_markdown, unknown_scope, too_long):
            assert resp.status_code == 422, resp.text
        assert client.get(LIST_URL).json() == before
        assert _stored_versions(app, "general") == general_versions
