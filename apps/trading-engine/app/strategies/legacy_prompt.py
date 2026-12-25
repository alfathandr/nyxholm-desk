"""Legacy owner strategy text (``autopilot_config.strategy_prompt``).

Before the four-layer strategy store, the web "Preset $X" buttons wrote a hardcoded XAUUSD
strategy into ``strategyPrompt`` (fixed spread/room numbers, "EKSEKUSI OPSI A (Hybrid Timed
Pullback Limit)" pending orders). That text conflicts with the modular layers and with
``allowPendingOrders=false``. The modular composition is the single source of truth now;
``strategyPrompt`` is only an optional extra owner note, and preset text is dropped.
"""

from __future__ import annotations

import re

# Section headers only the generated preset text carried (any one of them marks it).
_PRESET_MARKERS: tuple[str, ...] = (
    "Pro Liquidity + Volume Profile + Runner",
    "EKSEKUSI OPSI A (Hybrid Timed Pullback Limit)",
    "EKSEKUSI MARKET ONLY (allowPendingOrders",
    "ATURAN LIQUIDITY ZONE, VOLUME PROFILE & TICK VOLUME",
    "SETUP A+ & RENCANA FLEKSIBEL",
    "RISIKO, FIBONACCI R:R & KAWAL PROFIT",
)
_SPACE_RE = re.compile(r"\s+")


def is_legacy_strategy_preset(text: str | None) -> bool:
    """True when ``text`` is (or embeds) the old hardcoded preset strategy."""
    if not text:
        return False
    flat = _SPACE_RE.sub(" ", text)
    return any(marker in flat for marker in _PRESET_MARKERS)


def clean_owner_note(text: str | None) -> str:
    """Owner note to keep: empty for legacy preset text, otherwise the trimmed note."""
    note = (text or "").strip()
    return "" if is_legacy_strategy_preset(note) else note
