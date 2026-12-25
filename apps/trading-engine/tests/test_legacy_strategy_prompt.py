"""Modular strategy layers are the source of truth; legacy preset strategyPrompt is dropped."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.bot.autopilot_context import build_prompts
from app.ledger.store import TradingStore
from app.schemas.trading import TradingAutopilotConfig, TradingAutopilotUpdateRequest
from app.strategies.legacy_prompt import clean_owner_note, is_legacy_strategy_preset
from app.strategies.runtime_vars import SEED_DIR
from app.strategies.store import SEED_FILES, StrategyStore
from app.strategies.sync_workspace import main as sync_main

LEGACY = (
    "XAU/USD Pro Liquidity + Volume Profile + Runner (Exness Standard 1:2000).\n\n"
    "SETUP A+ & RENCANA FLEKSIBEL (0–3 PLAN JUJUR): ... EKSEKUSI OPSI A (Hybrid Timed Pullback "
    "Limit): jika candle konfirmasi besar, pasang Limit pullback ... Pastikan spread price <= "
    "$0.35 dan ruang ke nextResistance/nextSupport >= $3.50."
)
BELT = {
    "maxLotPerOrder": "0.01",
    "maxOpenPositions": 1,
    "maxDailyLossUsd": "5.00",
    "dailyLossSoFarUsd": "0.00",
    "committedOpenAndPendingRiskUsd": "0.00",
    "dailyLossRemainingUsd": "5.00",
    "maxEntryDriftUsd": "0.60",
    "allowPendingOrders": False,
}


def test_detects_legacy_preset_but_keeps_owner_notes() -> None:
    assert is_legacy_strategy_preset(LEGACY)
    assert is_legacy_strategy_preset(LEGACY.replace(" ", "\n"))
    assert clean_owner_note(LEGACY) == ""
    note = "Hindari entry 15 menit sebelum rilis NFP."
    assert not is_legacy_strategy_preset(note)
    assert clean_owner_note(f"  {note}\n") == note
    assert clean_owner_note(None) == ""


def _reset_cleanup(db: Path, text: str) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE autopilot_config SET strategy_prompt = ? WHERE id = 1", (text,))
        conn.execute(
            "DELETE FROM schema_migrations WHERE name = 'legacy_strategy_prompt_cleanup_v1'"
        )


def _raw_prompt(db: Path) -> str:
    with sqlite3.connect(db) as conn:
        return str(
            conn.execute("SELECT strategy_prompt FROM autopilot_config WHERE id = 1").fetchone()[0]
        )


def test_startup_cleanup_empties_legacy_prompt_in_db(tmp_path: Path) -> None:
    db = tmp_path / "trading.db"
    TradingStore(db)
    _reset_cleanup(db, LEGACY)
    store = TradingStore(db)
    assert _raw_prompt(db) == ""
    assert store.get_autopilot_config().strategy_prompt == ""


def test_startup_cleanup_keeps_owner_note(tmp_path: Path) -> None:
    db = tmp_path / "trading.db"
    TradingStore(db)
    _reset_cleanup(db, "Fokus sesi London.")
    TradingStore(db)
    assert _raw_prompt(db) == "Fokus sesi London."


def test_writes_drop_legacy_text_and_reads_hide_it(tmp_path: Path) -> None:
    db = tmp_path / "trading.db"
    store = TradingStore(db)
    cfg = store.update_autopilot_config(TradingAutopilotUpdateRequest(strategyPrompt=LEGACY))
    assert cfg.strategy_prompt == "" and _raw_prompt(db) == ""
    cfg = store.update_autopilot_config(TradingAutopilotUpdateRequest(strategyPrompt="Catatan."))
    assert cfg.strategy_prompt == "Catatan."
    # a legacy row written behind the store's back is never served
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE autopilot_config SET strategy_prompt = ? WHERE id = 1", (LEGACY,))
    assert store.get_autopilot_config().strategy_prompt == ""


def test_prompt_uses_layers_and_owner_note_cannot_override() -> None:
    cfg = TradingAutopilotConfig(strategyPrompt="Hindari entry sebelum NFP.")
    sys_prompt, _ = build_prompts(
        {"instrument": "XAUUSD", "safetyBelt": BELT, "ownerStrategyPreference": "Hindari NFP."},
        cfg,
        strategy_prompt="=== [1. General Strategy] ===\nAturan general.",
    )
    assert "Aturan general." in sys_prompt
    assert "OWNER NOTE" in sys_prompt and "never overrides" in sys_prompt
    assert "OWNER PREFERENCE" not in sys_prompt
    assert "Hybrid Timed Pullback Limit" not in sys_prompt


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "strategies"
    for rel in SEED_FILES.values():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text((SEED_DIR / rel).read_text(encoding="utf-8"), encoding="utf-8")
    return root


def test_workspace_sync_reports_then_imports_only_changed_docs(tmp_path: Path) -> None:
    strategies = StrategyStore(TradingStore(tmp_path / "trading.db"))
    root = _workspace(tmp_path)
    report = strategies.sync_from_dir(root, apply=False)
    assert {r["status"] for r in report} == {"unchanged"}

    pro = root / "profiles/exness-pro.md"
    pro.write_text(pro.read_text(encoding="utf-8") + "\n\nCatatan workspace Pro.\n", "utf-8")
    (root / "profiles/exness-zero.md").unlink()
    before = strategies.get_active("profile", "pro")
    assert before is not None

    dry = {r["docKey"]: r["status"] for r in strategies.sync_from_dir(root, apply=False)}
    assert dry["profile:pro"] == "changed" and dry["profile:zero"] == "missing"
    assert dry["general"] == "unchanged"
    assert strategies.get_active("profile", "pro").version == before.version  # type: ignore[union-attr]

    applied = {r["docKey"]: r for r in strategies.sync_from_dir(root, apply=True)}
    assert applied["profile:pro"]["status"] == "imported"
    after = strategies.get_active("profile", "pro")
    assert after is not None and after.version == before.version + 1
    assert "Catatan workspace Pro." in after.markdown
    general = strategies.get_active("general")
    assert general is not None and "Catatan workspace Pro." not in general.markdown
    assert applied["profile:zero"]["status"] == "missing"


def test_workspace_sync_cli_dry_run_and_apply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "trading.db"
    root = _workspace(tmp_path)
    gen = root / "general/general-core.md"
    gen.write_text(gen.read_text(encoding="utf-8") + "\n\nTambahan general.\n", "utf-8")
    assert sync_main([str(root), "--db", str(db)]) == 0
    assert '"changed"' in capsys.readouterr().out
    assert sync_main([str(root), "--db", str(db), "--apply"]) == 0
    assert '"imported"' in capsys.readouterr().out
    doc = StrategyStore(TradingStore(db)).get_active("general")
    assert doc is not None and "Tambahan general." in doc.markdown
    assert sync_main([str(tmp_path / "nope")]) == 2
