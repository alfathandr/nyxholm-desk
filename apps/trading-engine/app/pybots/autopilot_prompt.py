"""Bot-adaptive strategy profiling and prompt builder for AI Autopilot guarding.

When AI Autopilot guards positions opened by a Python bot (built-in or JSON-imported custom),
the AI must evaluate and manage those positions strictly against that bot's own strategy,
timeframe, entry thesis, SL/TP, and invalidation rules instead of AI Autopilot's own trading
playbook.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.bot.autopilot_context import runtime_vars_from_belt
from app.instruments import get_instrument_profile
from app.pybots.config import BOT_NAMES, effective_config
from app.pybots.market import TF_SECONDS
from app.strategies.assembly import SECTION_LIVE, render_live_section
from app.timeutil import parse_ts

_REGIME_KEYS = ("adxM15", "vrM5", "vrM15", "atrM5", "atrM15", "vwapZM5")
_MM_DEFAULT_PLAN = (
    "Mean reversion di pasar ranging: masuk setelah liquidity sweep ditolak, TP dekat. "
    "Rencana batal bila harga menembus sweep dan struktur menjadi tren melawan posisi."
)
_FALLBACK_PLAN = (
    "Bot aturan buatan pengguna. Alasan entry setiap posisi ada di entryReason. Rencana batal "
    "bila alasan itu tidak berlaku lagi dan struktur harga berbalik melawan posisi."
)


@dataclass(frozen=True)
class BotStrategyProfile:
    """Resolved strategy profile for one Python bot on one instrument."""

    bot_id: str
    bot_name: str
    primary_timeframe: str
    timeframe_seconds: int
    reverse_signal: bool
    plan_summary: str
    rules: tuple[str, ...]
    invalidation_guide: str
    grace_seconds: int


def grace_seconds_for_timeframe(timeframe: str) -> int:
    """Minimum hold window before an early losing AI close is allowed (1 candle, 60s-900s)."""
    tf_sec = TF_SECONDS.get(timeframe, 300)
    return max(60, min(tf_sec, 900))


def _load_effective(eng: Any, bot: str, instrument: str) -> Any | None:
    try:
        cfg, _ = eng.config(bot)
        acct_fn = getattr(eng, "_account_profile", None)
        acct_profile = acct_fn() if callable(acct_fn) else None
        return effective_config(cfg, instrument, acct_profile)
    except Exception:
        return None


def _management_rules(mgmt: Any) -> list[str]:
    lines: list[str] = []
    if not getattr(mgmt, "useBuiltInManagement", True):
        lines.append(
            "Manajemen bawaan strategi dimatikan (useBuiltInManagement=false): "
            "hanya aturan management.* bot yang mengelola SL/trailing/partial."
        )
    if getattr(mgmt, "beEnabled", False):
        lines.append(
            f"Script BE+ bot aktif saat profit mencapai {mgmt.beTriggerValue:g} "
            f"{mgmt.beTriggerUnit} (buffer {mgmt.beBufferSpread:g}x spread)."
        )
    if getattr(mgmt, "trailEnabled", False):
        lines.append(
            f"Script trailing bot aktif ({mgmt.trailMode}) mulai {mgmt.trailArmValue:g} "
            f"{mgmt.trailArmUnit}."
        )
    if getattr(mgmt, "partialEnabled", False):
        lines.append(
            f"Script partial close bot aktif: tutup {mgmt.partialPct:g}% saat {mgmt.partialAtR:g}R."
        )
    if getattr(mgmt, "noTpRunner", False):
        lines.append(
            "Mode noTpRunner aktif: posisi sengaja tanpa TP tetap dan dikawal lewat SL/trailing."
        )
    return lines


def describe_bot_strategy(eng: Any, bot: str, instrument: str) -> BotStrategyProfile:
    """Build a strategy profile from the bot's effective config and custom rule program."""
    bot_name = BOT_NAMES.get(bot, bot)
    eff = _load_effective(eng, bot, instrument)
    programs = getattr(getattr(eng, "custom", None), "programs", None) or {}
    program = programs.get(bot)
    strat = getattr(eff, "strategy", None) if eff is not None else None
    mgmt = getattr(eff, "management", None) if eff is not None else None
    reverse_signal = bool(getattr(strat, "reverseSignal", False)) if strat is not None else False
    rules: list[str] = []

    if bot == "mm_hunter":
        tf = "M5"
        if reverse_signal:
            plan_summary = (
                "MM Hunter dengan reverseSignal=true: arah sinyal liquidity sweep M5 sengaja "
                "dibalik (trading kelanjutan/breakout berlawanan dari rejeksi sweep). "
                "Rencana batal bila harga kembali gagal melanjutkan arah posisi dan struktur "
                "M5 berbalik."
            )
            invalidation_guide = (
                "Jangan tutup hanya karena posisi tampak berlawanan dengan rejeksi sweep atau "
                "melawan tren H1. Invalidation baru valid bila minimal 1 candle M5 menutup "
                "melemahkan arah kelanjutan dan struktur M5 berbalik melawan posisi."
            )
            rules.append(
                "PERHATIAN reverseSignal=true: bot ini SENGAJA membalik arah sinyal entry "
                "MM Hunter (buy menjadi sell atau sebaliknya). JANGAN menutup posisi karena "
                "arahnya berlawanan dengan logika mean reversion biasa."
            )
        else:
            plan_summary = _MM_DEFAULT_PLAN
            invalidation_guide = (
                "Invalisasi valid bila minimal 1 candle M5 menutup menembus level ekstrem sweep "
                "atau momentum tren kuat (ADX M15 melonjak di atas batas bot) mendorong harga "
                "melawan posisi."
            )
        if strat is not None:
            rules.append(
                f"Target TP mode: {strat.targetMode} (minRr={strat.minRr:g}, "
                f"maxAdx entry={strat.maxAdx:g})."
            )
            rules.append(
                f"Time-decay exit bot: tutup bila tertahan {strat.maxHoldBarsM5} candle M5 "
                f"dengan |R| < {strat.stagnantBandR:g}."
            )
            rules.append(
                f"Informed-flow abort bot: ADX M15 >= {strat.abortAdxThreshold:g} dengan tren "
                "M15 melawan posisi."
            )
            htf_filter = getattr(strat, "requireHtfNonOpposing", None)
            if htf_filter is not None and not htf_filter.enabled:
                rules.append(
                    "Filter HTF non-opposing NONAKTIF: posisi counter-trend melawan tren H1/M15 "
                    "SENGAJA diizinkan oleh bot ini. JANGAN tutup posisi hanya karena tren "
                    "H1 atau M15 berlawanan."
                )
            elif htf_filter is not None and htf_filter.enabled:
                rules.append(
                    f"Filter HTF bot aktif pada {htf_filter.timeframe} "
                    f"(EMA{htf_filter.emaPeriod}, minAdx={htf_filter.minAdx:g})."
                )
            if (
                mgmt is not None
                and mgmt.useBuiltInManagement
                and not mgmt.trailEnabled
                and strat.trailingEnabled
            ):
                rules.append(
                    f"Trailing bawaan bot aktif pada {strat.trailingArmTpRatio:.0%} jarak TP, "
                    f"mengunci {strat.trailingLockRatio:.0%} profit puncak."
                )

    elif bot == "trend_runner":
        tf = "M15"
        donchian = getattr(strat, "donchianPeriod", 20) if strat is not None else 20
        if reverse_signal:
            plan_summary = (
                f"Trend Runner dengan reverseSignal=true: arah breakout Donchian {donchian} "
                "setelah squeeze M15 sengaja dibalik (fade breakout). "
                "Rencana batal bila momentum breakout asli terus meluas melawan posisi."
            )
            invalidation_guide = (
                "Jangan tutup hanya karena posisi melawan arah breakout M15 atau EMA H1. "
                "Invalidation baru valid bila minimal 1 candle M15 menutup dengan ekspansi "
                "kuat searah breakout asli melawan posisi."
            )
            rules.append(
                "PERHATIAN reverseSignal=true: bot ini SENGAJA membalik arah sinyal breakout "
                "Trend Runner. JANGAN menutup posisi hanya karena melawan tren H1/M15."
            )
        else:
            plan_summary = (
                f"Breakout setelah squeeze di M15 menembus Donchian {donchian}: partial TP lalu "
                "biarkan runner berjalan dengan trailing SL. Entry breakout Donchian tetap sah "
                "walau EMA H1 sedang berlawanan. Rencana batal bila harga kembali masuk ke "
                "dalam range breakout dan struktur M15 berbalik."
            )
            invalidation_guide = (
                "Beri ruang bernapas sesuai timeframe M15. Invalidation valid bila minimal 1 "
                "candle M15 menutup kembali jauh ke dalam range Donchian dan struktur M15 "
                "berbalik melawan posisi."
            )
        if strat is not None:
            rules.append(
                f"Donchian M15 periode {strat.donchianPeriod}, EMA H1 referensi "
                f"{strat.h1EmaPeriod} (breakout Donchian tetap sah walau H1 berlawanan)."
            )
            rules.append(
                f"SL awal {strat.slAtrMultiplier:g}x ATR M15, TP awal "
                f"{strat.tpAtrMultiplier:g}x ATR M15."
            )
            rules.append(
                f"Partial TP bawaan: {strat.partialClosePct:g}% pada {strat.partialTpR:g}R, "
                f"lalu trailing {strat.trailingMode}."
            )
            if strat.enablePyramiding:
                rules.append(
                    f"Pyramiding layer-2 aktif setelah layer-1 bebas risiko dan profit >= "
                    f"{strat.pyramidMinProfitR:g}R."
                )

    elif program is not None:
        tf = program.timeframe
        prog_summary = program.summary()
        note = (program.note or "").strip()
        parts: list[str] = []
        if note:
            parts.append(note)
        if reverse_signal:
            parts.append(
                f"Bot aturan buatan pengguna ({program.name}) di timeframe {tf} dengan "
                "reverseSignal=true (arah sinyal entry sengaja dibalik)."
            )
            rules.append(
                "PERHATIAN reverseSignal=true: arah entry bot kustom ini SENGAJA dibalik. "
                "JANGAN tutup posisi karena terlihat berlawanan dengan syarat entry asli."
            )
        else:
            parts.append(f"Bot aturan buatan pengguna ({program.name}) di timeframe {tf}.")
        if prog_summary:
            parts.append(" ".join(prog_summary))
        plan_summary = " ".join(parts)
        if note:
            rules.append(f"Keterangan bot: {note}")
        rules.extend(prog_summary)
        max_hold = getattr(strat, "maxHoldBars", None) if strat is not None else None
        if max_hold:
            rules.append(f"Batas waktu tahan bot: {max_hold} candle {tf}.")
        has_exit = bool(program.exit_buy or program.exit_sell)
        if has_exit:
            exit_bits: list[str] = []
            if program.exit_buy:
                exit_bits.append(f"keluar BUY: {'; '.join(c.text for c in program.exit_buy)}")
            if program.exit_sell:
                exit_bits.append(f"keluar SELL: {'; '.join(c.text for c in program.exit_sell)}")
            invalidation_guide = (
                f"Ikuti syarat keluar bot pada candle {tf} yang sudah selesai "
                f"({'; '.join(exit_bits)}). "
                "Jangan tutup sebelum candle timeframe bot mengonfirmasi pembatalan."
            )
        else:
            invalidation_guide = (
                f"Rencana batal hanya bila minimal 1 candle {tf} yang sudah selesai "
                "membatalkan alasan entry di entryReason dan struktur berbalik melawan posisi."
            )

    else:
        tf = "M5"
        plan_summary = _FALLBACK_PLAN
        if reverse_signal:
            rules.append(
                "PERHATIAN reverseSignal=true: arah sinyal entry bot ini sengaja dibalik."
            )
        invalidation_guide = (
            "Rencana batal bila alasan entry di entryReason tidak berlaku lagi pada candle "
            "M5 yang sudah selesai dan struktur harga berbalik melawan posisi."
        )

    if mgmt is not None:
        rules.extend(_management_rules(mgmt))

    tf_sec = TF_SECONDS.get(tf, 300)
    return BotStrategyProfile(
        bot_id=bot,
        bot_name=bot_name,
        primary_timeframe=tf,
        timeframe_seconds=tf_sec,
        reverse_signal=reverse_signal,
        plan_summary=plan_summary,
        rules=tuple(rules),
        invalidation_guide=invalidation_guide,
        grace_seconds=grace_seconds_for_timeframe(tf),
    )


def _compact_regime(raw: Any) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    out = {k: parsed[k] for k in _REGIME_KEYS if parsed.get(k) is not None}
    return out or None


def _position_plan(
    row: dict[str, Any],
    pos: Any,
    profile: BotStrategyProfile,
    now: datetime,
) -> dict[str, Any]:
    opened_dt = parse_ts(row.get("opened_at"))
    age_seconds = max(0.0, (now - opened_dt).total_seconds()) if opened_dt else 0.0
    entry = float(row["open_price"])
    init_sl = float(row["initial_sl"])
    risk = abs(entry - init_sl)
    d = 1 if row["side"] == "buy" else -1
    cur_price = None
    try:
        cur_price = float(pos.current_price)
    except (TypeError, ValueError):
        cur_price = None
    current_r = (
        round((cur_price - entry) * d / risk, 2) if (cur_price is not None and risk > 0) else None
    )
    best = row.get("best_price")
    best_r = (
        round((float(best) - entry) * d / risk, 2) if (best is not None and risk > 0) else None
    )
    item: dict[str, Any] = {
        "positionId": str(pos.id),
        "side": row["side"],
        "entryReason": row["entry_reason"],
        "entry": row["open_price"],
        "initialStopLoss": row["initial_sl"],
        "initialTakeProfit": row["initial_tp"],
        "currentStopLoss": row["stop_loss"],
        "currentTakeProfit": row["take_profit"],
        "initialVolume": row["initial_volume"],
        "currentVolume": row["volume"],
        "slState": row.get("sl_state") or "initial",
        "partialDone": bool(row.get("partial_done")),
        "pyramidLayer": int(row.get("pyramid_layer") or 1),
        "openedAt": row["opened_at"],
        "ageMinutes": round(age_seconds / 60.0, 1),
        "botTimeframe": profile.primary_timeframe,
        "closedBarsSinceEntry": int(age_seconds // profile.timeframe_seconds),
        "currentR": current_r,
        "bestR": best_r,
        "reverseSignal": profile.reverse_signal,
    }
    regime = _compact_regime(row.get("regime_json"))
    if regime:
        item["entryRegime"] = regime
    return item


def build_bot_guard_prompts(
    ctx: dict[str, Any],
    cfg: Any,
    *,
    runtime_vars: Any = None,
    profile: BotStrategyProfile,
    pairs: list[tuple[dict[str, Any], Any]],
    now: datetime,
) -> tuple[str, str]:
    """Build dedicated system and user prompts for guarding one Python bot's open positions."""
    rv = runtime_vars or runtime_vars_from_belt(ctx, cfg)
    belt = ctx["safetyBelt"]
    active_instrument = str(ctx.get("instrument") or "XAUUSD")
    inst_profile = get_instrument_profile(active_instrument)
    inst_ctx = ctx.get("instrumentProfile") or {}
    min_lot = str(inst_ctx.get("volumeMin") or inst_profile.volume_min)
    cs_str = str(inst_ctx.get("contractSize") or inst_profile.contract_size)
    display = inst_profile.display_name
    telemetry_tag = f"LIVE_{inst_profile.symbol}_TELEMETRY_JSON"
    max_sp_str = rv.quote_amount(rv.max_spread_price)
    raw_sp_cost = belt.get("maxSpreadCostUsd") or f"{inst_profile.default_max_spread_cost_usd:.2f}"
    max_sp_cost_str = str(raw_sp_cost)
    unit_note = (
        "Use `$` (USD) for every price distance; never points."
        if inst_profile.quote_prefix == "$"
        else (
            f"Use exact {display} price units ({inst_profile.point_digits} decimals) "
            "for price distances."
        )
    )
    rules_block = (
        "\n".join(f"- {rule}" for rule in profile.rules)
        if profile.rules
        else "- Ikuti entryReason dan SL/TP awal dari setiap posisi."
    )
    reverse_banner = (
        f"\nPERINGATAN MODE REVERSE: {profile.bot_name} berjalan dengan reverseSignal=true. "
        "Arah posisi sengaja kebalikan dari sinyal indikator asli bot.\n"
        if profile.reverse_signal
        else ""
    )
    orderbook_block = (
        "\nORDER BOOK CONFLUENCE (`orderBook`): Level-2 depth untuk konfirmasi dukungan/tahanan "
        "di sekitar posisi terbuka (perhatikan `exnessBasis` untuk menyamakan level harga).\n"
        if ctx.get("orderBook")
        else ""
    )
    pref = ctx.get("ownerStrategyPreference")
    pref_block = (
        "\nOWNER NOTE (prioritas paling rendah, hanya konteks tambahan: DILARANG menimpa "
        "strategi bot yang dijaga dan DILARANG dipakai sebagai alasan menutup posisi karena "
        f"berbeda strategi): {pref}\n"
        if pref
        else ""
    )

    system_prompt = (
        f"You are Nyxholm's AI Autopilot operating in BOT POSITION GUARD MODE for "
        f"{profile.bot_name} ({display}).\n"
        "MISSION: positions in `openPositions` were opened by the Python bot "
        f"{profile.bot_name} under its own strategy. Your job is to ADAPT TO and PROTECT "
        f"{profile.bot_name}'s positions according to {profile.bot_name}'s strategy, timeframe "
        f"({profile.primary_timeframe}), entry thesis, SL/TP, and invalidation rules. "
        "You are NOT here to enforce AI Autopilot's own entry playbook.\n"
        "AUTHORIZATION: returning objects in JSON `actions` executes immediately on the guarded "
        "position only. Never open positions, never place pending orders, never cancel orders, "
        "never run shell commands or read files. Trust live telemetry when `quote.isStale` is "
        "false.\n\n"
        f"GUARDED BOT STRATEGY ({profile.bot_name}, timeframe utama {profile.primary_timeframe}):\n"
        f"Ringkasan plan: {profile.plan_summary}\n"
        f"{reverse_banner}"
        "Aturan dan perilaku bot:\n"
        f"{rules_block}\n"
        f"Panduan invalidation: {profile.invalidation_guide}\n\n"
        "ABSOLUTE PROHIBITIONS (MUST OBEY):\n"
        "1) NEVER close a position just because it disagrees with AI Autopilot's own strategy "
        "(such as H1/M15 trend conflict, counter-trend entry, R:R below 1:1.618, no FVG/EMA20 "
        "pullback, extreme BB %B, or reverseSignal=true).\n"
        "2) NEVER close a freshly opened losing position because of initial spread drawdown, "
        "normal post-entry noise, or M1 fluctuations before at least 1 closed candle on "
        f"{profile.primary_timeframe} confirms genuine invalidation of {profile.bot_name}'s "
        "own thesis.\n"
        "3) NEVER loosen or remove Stop Loss. SL may ONLY move tighter toward profit.\n"
        "4) NEVER choke SL closer than `0.60 * M5.atr14` from live price (anti-choke).\n"
        "5) NEVER emit partial `close_position` with `volume` below broker minLot "
        f"(`{min_lot}` lot, step `{inst_profile.volume_step}`).\n\n"
        "DEFAULT ACTION = HOLD (`\"actions\": []`):\n"
        f"While {profile.bot_name}'s entry thesis still holds and the mandatory SL is active, "
        "return `\"actions\": []`. Let the bot's own scripts (BE, SL+, partial, time-stop) and "
        "SL/TP do their work unless market structure clearly justifies protective action.\n\n"
        "PERMITTED MANAGEMENT ACTIONS:\n"
        "- `modify_sltp`: tighten SL (at least `trueBreakevenPrice` for BE+ so fees/spread are "
        "covered and `lockedNetProfitAtSlUsd > 0` for SL+) or adjust TP aligned with this bot's "
        "style (keep near TP for mean reversion; raise TP gradually for runners).\n"
        "- `remove_tp`: optional only when the position is already protected (BE+/SL+) and "
        "strong momentum fits a runner thesis.\n"
        "- `close_position` (optional `volume` for partial): allowed to lock profit at clear "
        "rejection/barrier, OR to cut loss early ONLY after genuine closed-candle invalidation "
        f"on {profile.primary_timeframe} (per Panduan invalidation above) or an extreme sudden "
        "shock approaching SL. Never invent weak excuses to close early.\n"
        "- High-impact USD news (`economicCalendar.newsBlackout.active == true`): monitor "
        "tightly, do not widen SL, and protect profit if already running.\n\n"
        "=== [" + SECTION_LIVE + "] ===\n"
        f"{render_live_section(rv)}\n\n"
        f"CONTRACT MATH ({rv.symbol}, account `{rv.account_type}`): "
        f"`contractSize={cs_str}`, `digits={rv.digits}`, `minLot={min_lot}`. "
        "`PnL_USD = |exit - entry| * contractSize * volume`; "
        "`SpreadCostUSD = (ask - bid) * contractSize * volume`. "
        f"Guards: `spreadPrice <= {max_sp_str}` AND `spreadCostUsd <= ${max_sp_cost_str}`. "
        "Use `lastActionFeedback` to see why a previous action was skipped/rejected.\n\n"
        "LANGUAGE: write `analysis` in plain, beginner-friendly Bahasa Indonesia using short, "
        "clear sentences. Explain how price behaves relative to the bot's own plan. "
        f"{unit_note} "
        "Structure `analysis` into EXACTLY these three sections separated by `---`: "
        "**Kondisi Pasar**, **Analisa**, and **STATUS**. "
        "PRIVACY RULE (STRICT): NEVER include lot size (volume), floating/realized P/L USD, "
        "balance/equity, risk cap USD, identities, account type, trading mode, or IDs in "
        "`analysis` or action reasons.\n\n"
        "OUTPUT: reply ONLY with one compact JSON object (no prose outside JSON):\n"
        "{\n"
        '  "analysis": "**Kondisi Pasar:**\\n...\\n\\n---\\n\\n**Analisa:**\\n...'
        '\\n\\n---\\n\\n**STATUS:** ...",\n'
        '  "strategy": "manage_only",\n'
        '  "evidence": ["<chart fact>", "<chart fact>"],\n'
        '  "actions": [\n'
        '    {"action": "modify_sltp", "positionId": "<id>", "stopLoss": "<price>", '
        '"takeProfit": "<price>", "reason": "..."},\n'
        '    {"action": "remove_tp", "positionId": "<id>", "reason": "..."},\n'
        f'    {{"action": "close_position", "positionId": "<id>", '
        f'"volume": "<optional >={min_lot}>", "reason": "..."}}\n'
        "  ]\n"
        "}\n"
        "An empty `actions` array means hold."
        f"{orderbook_block}"
        f"{pref_block}"
    )

    plans = [_position_plan(row, pos, profile, now) for row, pos in pairs]
    header = (
        f"TUGAS: PANTAU POSISI BOT {profile.bot_name}. openPositions dibuka oleh bot ini. "
        f"Trading plan bot: {profile.plan_summary} "
        f"Detail plan per posisi: {json.dumps(plans, ensure_ascii=False)}\n"
        f"Sesuaikan keputusan dengan strategi {profile.bot_name} pada timeframe "
        f"{profile.primary_timeframe}. Jangan menutup posisi hanya karena berbeda dari "
        "strategi AI Autopilot. Script bot (auto BE, SL+, partial close) tetap berjalan "
        "sendiri. Putuskan: tahan, modify_sltp, remove_tp atau close_position (volume "
        "opsional untuk tutup sebagian) pada positionId di atas. Posisi atau order baru "
        "tidak dijalankan dan SL tidak bisa dijauhkan dari harga. "
        "Bila cukup ditahan, kirim actions kosong.\n\n"
    )
    user_payload = (
        header
        + f"Evaluate the live {display} telemetry below and reply with one JSON decision object."
        f"\n\n{telemetry_tag}:\n{json.dumps(ctx, ensure_ascii=False, separators=(',', ':'))}"
    )
    return system_prompt, user_payload
