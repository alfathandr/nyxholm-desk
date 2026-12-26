"""Runtime prompt assembly from the four strategy layers.

runtime prompt =
  [1. General Strategy]
+ [2. Active Account Profile Strategy]
+ [3. Live Broker Spec & Hard Risk Guard Variables]
+ [4. Active 24h Session Playbook]

Assembly is read-only and in memory per cycle. ``{{placeholders}}`` are substituted from the
Layer 3 :class:`RuntimeVars`; unknown placeholders stay visible so the owner can spot typos.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app.domain import utc_now
from app.strategies.runtime_vars import RuntimeVars
from app.timeutil import WIB

SECTION_GENERAL = "General Strategy"
SECTION_PROFILE = "Active Account Profile Strategy"
SECTION_LIVE = "Live Broker Spec & Hard Risk Guard Variables"
SECTION_PLAYBOOK = "Active 24h Session Playbook"

logger = logging.getLogger("nyxholm.trading.strategies")

PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_]*)\s*\}\}")
_PENDING_TOPIC_RE = re.compile(
    r"pending|limit order|buy limit|sell limit|buy stop|sell stop|place_order|"
    r"\blimit\b.*\b(?:entry|retest|retrace|pasang)",
    re.IGNORECASE,
)
_PROHIBITION_RE = re.compile(
    r"dilarang|jangan|tidak boleh|tidak diizinkan|hanya market|= ?false|never",
    re.IGNORECASE,
)


def render_placeholders(text: str, values: dict[str, str]) -> tuple[str, list[str]]:
    """Substitute ``{{name}}`` markers; return the text and unresolved names."""
    missing: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in values:
            return values[name]
        if name not in missing:
            missing.append(name)
        return match.group(0)

    return PLACEHOLDER_RE.sub(_sub, text), missing


def strip_pending_instructions(markdown: str) -> str:
    """Drop lines that permit or describe pending/limit entries (prohibitions stay).

    Table rows are kept: they only document variables.
    """
    out: list[str] = []
    for line in markdown.splitlines():
        stripped = line.strip()
        if (
            stripped
            and not stripped.startswith("|")
            and _PENDING_TOPIC_RE.search(stripped)
            and not _PROHIBITION_RE.search(stripped)
        ):
            continue
        out.append(line)
    return "\n".join(out)


def render_live_section(rv: RuntimeVars) -> str:
    """Layer 3 text: live broker spec and the Hard Risk Guard thresholds."""
    v = rv.template_values()
    order_rule = (
        "Pending dan limit order DILARANG. Eksekusi hanya market order (`open_position`) "
        "setelah setup terkonfirmasi candle close."
        if not rv.allow_pending_orders
        else "Pending order boleh hanya di level struktur yang jelas dan tetap lolos guard."
    )
    gold_note = (
        f"{rv.symbol} adalah varian gold: tidak ada pending/limit order dalam kondisi apa pun.\n"
        if rv.is_gold
        else ""
    )
    return (
        "Nilai live dari engine, dibaca setiap siklus. Hard Risk Guard selalu menang atas teks "
        "strategi.\n"
        f"- symbol: {v['symbol']} (instrumen {rv.canonical_instrument})\n"
        f"- accountType: {v['accountType']} (profile `{rv.profile_key}`)\n"
        f"- currency: {v['currency']}\n"
        f"- contractSize: {v['contractSize']}\n"
        f"- digits: {v['digits']}, tickSize: {v['tickSize']}\n"
        f"- minLot: {v['minLot']}, lotStep: {v['lotStep']}\n"
        f"- maxLotPerTrade: {v['maxLotPerTrade']}, maxTotalLots (posisi terbuka + pending): "
        f"{v['maxTotalLots']}\n"
        f"- liveSpread: {v['liveSpread']}\n"
        f"- roundTripCommission: {v['roundTripCommission']} {rv.currency} per lot "
        f"(sumber: {v['commissionSource']})\n"
        f"- costPrice (spread + komisi dalam harga): {v['costPrice']}\n"
        f"- maxSpreadPrice: {v['maxSpreadPrice']}\n"
        f"- minRoomToTarget: {v['minRoomToTarget']}\n"
        f"- maxChasePrice: {v['maxChasePrice']}\n"
        f"- maxEntryDriftPrice: {v['maxEntryDriftPrice']}\n"
        f"- maxRiskPerTrade: {v['maxRiskPerTrade']}\n"
        f"- allowPendingOrders: {v['allowPendingOrders']}\n"
        f"- riskLimitsVersion: {v['riskLimitsVersion']}\n"
        f"{gold_note}"
        f"Aturan order: {order_rule}"
    )


def session_playbook_from_runtime(rt: Any) -> str | None:
    """Layer 4 text: corrections of the last self audits that are still valid (24h), or ``None``.

    The desk may be missing (unit tests); a read failure never blocks the cycle because the
    Hard Risk Guard still enforces every limit.
    """
    desk = getattr(getattr(rt, "autopilot", None), "desk", None)
    if desk is None:
        return None
    try:
        rules = desk.snapshot().active_playbook_corrections(utc_now())
    except Exception as exc:
        logger.warning("Playbook sesi tidak terbaca, Layer 4 dikosongkan: %s", exc)
        return None
    if not rules:
        return None
    lines = ["## Active 24h Session Playbook", ""]
    for rule in rules:
        until = rule.expires_at.astimezone(WIB).strftime("%d %b %H:%M WIB")
        lines.append(f"- {rule.text} (sumber: audit, berlaku sampai {until})")
    return "\n".join(lines)


@dataclass(frozen=True)
class AssembledPrompt:
    text: str
    sections: list[dict[str, Any]] = field(default_factory=list)
    variables: dict[str, Any] = field(default_factory=dict)
    unresolved: list[str] = field(default_factory=list)
    general_version: int | None = None
    profile_version: int | None = None

    def preview(self) -> dict[str, Any]:
        return {
            "compiledPrompt": self.text,
            "variables": self.variables,
            "sections": self.sections,
            "unresolvedPlaceholders": self.unresolved,
            "generalVersion": self.general_version,
            "profileVersion": self.profile_version,
        }


def assemble_strategy_prompt(
    rv: RuntimeVars,
    *,
    general_markdown: str | None,
    profile_markdown: str | None,
    session_playbook: str | None = None,
    general_version: int | None = None,
    profile_version: int | None = None,
) -> AssembledPrompt:
    values = rv.template_values()
    unresolved: list[str] = []

    def _doc(markdown: str | None, empty_note: str) -> str:
        if not markdown or not markdown.strip():
            return empty_note
        body = markdown.strip()
        if not rv.allow_pending_orders:
            body = strip_pending_instructions(body)
        rendered, missing = render_placeholders(body, values)
        for name in missing:
            if name not in unresolved:
                unresolved.append(name)
        return rendered

    parts = [
        (SECTION_GENERAL, _doc(general_markdown, "Belum ada General Strategy tersimpan.")),
        (
            SECTION_PROFILE,
            _doc(profile_markdown, f"Belum ada strategi untuk profile `{rv.profile_key}`."),
        ),
        (SECTION_LIVE, render_live_section(rv)),
        (
            SECTION_PLAYBOOK,
            (session_playbook or "").strip() or "Belum ada playbook sesi aktif.",
        ),
    ]
    blocks: list[str] = []
    sections: list[dict[str, Any]] = []
    for idx, (name, body) in enumerate(parts, start=1):
        block = f"=== [{idx}. {name}] ===\n{body.strip()}\n"
        blocks.append(block)
        sections.append({"name": name, "chars": len(block)})
    return AssembledPrompt(
        text="\n".join(blocks),
        sections=sections,
        variables=rv.to_dict(),
        unresolved=unresolved,
        general_version=general_version,
        profile_version=profile_version,
    )
