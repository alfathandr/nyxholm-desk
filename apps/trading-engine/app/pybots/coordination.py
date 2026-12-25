"""Cross-bot coordination policy (shared by all Python bots on the same instrument).

Typed and schema-validated like bot configs so Hermes can read the valid values from
``GET /coordination`` (``configSchema``) instead of guessing, and so a wrong value yields a
precise 422 (path, received, allowed).

``oppositeDirectionPolicy`` values:

* ``block_same_symbol``   default. No bot may open a side opposite to ANY open position on the
                          same instrument (own or another bot's, in the same execution mode).
* ``allow_different_bot`` a bot may open the opposite side of a position owned by ANOTHER bot.
                          Its own opposite position still blocks it (no self-hedge).
* ``allow_independent``   every bot is fully independent: opposite positions never block, even
                          the bot's own. In demo_sim and shadow each bot's rows are recorded
                          separately (hedging). On a NETTING real account the broker nets
                          opposite orders into one position, so use ``allow_different_bot`` or
                          ``block_same_symbol`` there (the bridge cannot split a netted position).
* ``priority_wins``       a bot is blocked only by an opposite position of a bot with HIGHER
                          priority in ``botPriority`` (earlier = higher). Bots not listed, AI
                          Autopilot and manual positions rank lowest, so they never block.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.pybots.config import BOT_IDS, _field_schema

OppositePolicy = Literal[
    "block_same_symbol", "allow_different_bot", "allow_independent", "priority_wins"
]
StackingPolicy = Literal["max_combined_risk", "unlimited"]
ModeName = Literal["shadow", "demo_sim", "live"]
MODES: tuple[str, ...] = ("shadow", "demo_sim", "live")

OPPOSITE_POLICIES: tuple[str, ...] = (
    "block_same_symbol",
    "allow_different_bot",
    "allow_independent",
    "priority_wins",
)


class _Sec(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class CoordinationModeOverride(_Sec):
    """Per execution mode override; omitted (null) keys inherit the top-level value."""

    oppositeDirectionPolicy: OppositePolicy | None = Field(
        None, description="Override kebijakan arah berlawanan untuk mode ini."
    )
    sameDirectionStackingPolicy: StackingPolicy | None = Field(
        None, description="Override kebijakan penumpukan searah untuk mode ini."
    )
    maxCombinedInstrumentRiskUsd: float | None = Field(
        None, gt=0, le=10000, description="Override plafon risiko gabungan per instrumen."
    )
    maxTotalOpenPositionsAllBots: int | None = Field(
        None, ge=1, le=50, description="Override batas total posisi terbuka semua bot."
    )


class CoordinationConfig(_Sec):
    oppositeDirectionPolicy: OppositePolicy = Field(
        "block_same_symbol",
        description=(
            "block_same_symbol: tidak ada bot boleh buka arah berlawanan dari posisi manapun di "
            "simbol yang sama. allow_different_bot: boleh melawan posisi BOT LAIN (posisi sendiri "
            "tetap memblokir). allow_independent: semua bot independen penuh, tidak saling atau "
            "diri sendiri memblokir; demo_sim/shadow mencatat posisi per bot terpisah (hedging); "
            "pada akun real NETTING broker menggabungkan order berlawanan, jadi jangan dipakai di "
            "sana. priority_wins: hanya diblokir posisi berlawanan milik bot berprioritas lebih "
            "tinggi di botPriority."
        ),
    )
    sameDirectionStackingPolicy: StackingPolicy = Field(
        "max_combined_risk",
        description=(
            "max_combined_risk: total risiko USD (jarak SL x volume) semua posisi searah di "
            "instrumen tidak boleh melebihi maxCombinedInstrumentRiskUsd. unlimited: tanpa batas."
        ),
    )
    maxCombinedInstrumentRiskUsd: float = Field(
        6.0, gt=0, le=10000, description="Plafon risiko gabungan per instrumen (USD)."
    )
    maxTotalOpenPositionsAllBots: int | None = Field(
        None,
        ge=1,
        le=50,
        description="Batas total posisi terbuka semua bot dalam satu mode (null = tanpa batas).",
    )
    perExecutionModeOverrides: dict[ModeName, CoordinationModeOverride] = Field(
        default_factory=dict,
        description=(
            "Override per mode eksekusi, mis. longgar di shadow/demo_sim dan ketat di live: "
            '{"live": {"oppositeDirectionPolicy": "block_same_symbol"}}.'
        ),
    )
    botPriority: list[Literal["mm_hunter", "hyper_scalper", "trend_runner"]] = Field(
        default_factory=list,
        description=(
            "Urutan prioritas bot (pertama = tertinggi). Dipakai oppositeDirectionPolicy="
            "priority_wins. Sinyal bersamaan pada satu instrumen diproses berurutan oleh kunci "
            "per instrumen, jadi bot pertama yang lolos memegang posisi lebih dulu."
        ),
    )

    @field_validator("botPriority")
    @classmethod
    def _no_dupes(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("botPriority tidak boleh berisi bot ganda")
        return v


DEFAULT_COORDINATION: dict[str, Any] = CoordinationConfig().model_dump()
# Pre-existing deployments default to a $6 combined cap (kept for backward compatibility).


def coordination_schema() -> dict[str, dict[str, Any]]:
    schema: dict[str, dict[str, Any]] = {}
    for name, field in CoordinationConfig.model_fields.items():
        schema[name] = _field_schema(name, field)
    schema["botPriority"]["type"] = "string[]"
    schema["botPriority"]["options"] = list(BOT_IDS)
    schema["perExecutionModeOverrides"]["type"] = "object"
    schema["perExecutionModeOverrides"]["modes"] = list(MODES)
    schema["perExecutionModeOverrides"]["properties"] = {
        name: _field_schema(name, field)
        for name, field in CoordinationModeOverride.model_fields.items()
    }
    schema["oppositeDirectionPolicy"]["options"] = list(OPPOSITE_POLICIES)
    schema["sameDirectionStackingPolicy"]["options"] = ["max_combined_risk", "unlimited"]
    return schema


def effective_coordination(cfg: dict[str, Any], mode: str) -> dict[str, Any]:
    """Top-level values with the per-mode override applied."""
    out = {k: v for k, v in cfg.items() if k not in ("perExecutionModeOverrides", "botPriority")}
    over = (cfg.get("perExecutionModeOverrides") or {}).get(mode) or {}
    for k, v in over.items():
        if v is not None:
            out[k] = v
    out["botPriority"] = list(cfg.get("botPriority") or [])
    return out


def priority_rank(priority: list[str], owner: str) -> int:
    """Lower = higher priority; unlisted owners (AI, manual, other) rank last."""
    return priority.index(owner) if owner in priority else len(priority)


def loosened_for_live(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Human-readable list of live-mode protections that the change weakens."""
    a, b = effective_coordination(old, "live"), effective_coordination(new, "live")
    rank = {
        "block_same_symbol": 0,
        "priority_wins": 1,
        "allow_different_bot": 2,
        "allow_independent": 3,
    }
    out: list[str] = []
    if rank.get(b["oppositeDirectionPolicy"], 0) > rank.get(a["oppositeDirectionPolicy"], 0):
        out.append("oppositeDirectionPolicy live dilonggarkan")
    if a["sameDirectionStackingPolicy"] != "unlimited" and (
        b["sameDirectionStackingPolicy"] == "unlimited"
    ):
        out.append("sameDirectionStackingPolicy live jadi unlimited")
    if b["maxCombinedInstrumentRiskUsd"] > a["maxCombinedInstrumentRiskUsd"]:
        out.append("maxCombinedInstrumentRiskUsd live dinaikkan")
    ta, tb = a.get("maxTotalOpenPositionsAllBots"), b.get("maxTotalOpenPositionsAllBots")
    if ta is not None and (tb is None or tb > ta):
        out.append("maxTotalOpenPositionsAllBots live dilonggarkan")
    return out
