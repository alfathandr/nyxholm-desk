"""Read models for Hermes and the UI: trades, breakdowns, audit paging/summary, health, exposure,
quote statistics, contract specs and blackout windows (spec B2, B4, B5, B7).

Everything here is read-only except the blackout registry helpers. Timestamps leave the API as
ISO-8601 UTC with an explicit ``+00:00`` offset; a ``...Wib`` companion carries ``+07:00``.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from app.buildinfo import build_info
from app.instruments import evaluate_market_hours, get_instrument_profile
from app.pybots.config import (
    BOT_IDS,
    BOT_NAMES,
    CONFIG_SCHEMA_VERSION,
    effective_config,
    schema_fingerprint,
)

if TYPE_CHECKING:
    from app.pybots.orchestrator import PyBotsEngine

logger = logging.getLogger(__name__)

WIB = timezone(timedelta(hours=7))
MIN_SAMPLE_DEFAULT = 20


# ---------------------------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------------------------


def parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def utc_iso(raw: str | None) -> str | None:
    dt = parse_ts(raw)
    return dt.isoformat() if dt else raw


def wib_iso(raw: str | None) -> str | None:
    dt = parse_ts(raw)
    return dt.astimezone(WIB).isoformat() if dt else None


def with_wib(d: dict[str, Any], *keys: str) -> dict[str, Any]:
    """Normalise ``keys`` to explicit UTC and add ``<key>Wib`` display fields."""
    for k in keys:
        if k in d and d[k]:
            d[f"{k}Wib"] = wib_iso(d[k])
            d[k] = utc_iso(d[k])
    return d


def require_ts(raw: str | None, name: str) -> str | None:
    """Validate a ``since``/``until`` query value (must carry or imply UTC)."""
    if raw is None or raw == "":
        return None
    dt = parse_ts(raw)
    if dt is None:
        from app.pybots.orchestrator import LifecycleError

        raise LifecycleError(422, "invalid_timestamp", f"{name} bukan ISO-8601: {raw!r}")
    return dt.isoformat()


# ---------------------------------------------------------------------------------------------
# statistics
# ---------------------------------------------------------------------------------------------


def wilson(wins: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """95% Wilson interval for a win rate."""
    if n <= 0:
        return None
    p = wins / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)


def bucket_stats(nets: list[float], min_sample: int) -> dict[str, Any]:
    n = len(nets)
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x < 0]
    out: dict[str, Any] = {
        "n": n,
        "wins": len(wins),
        "winRate": round(len(wins) / n, 4) if n else None,
        "winRateCI95": wilson(len(wins), n),
        "expectancyUsd": round(sum(nets) / n, 4) if n else None,
        "netPnlUsd": round(sum(nets), 2),
        "profitFactor": round(sum(wins) / abs(sum(losses)), 4) if losses and wins else None,
        "sufficientSample": n >= min_sample,
        "minSample": min_sample,
    }
    if n < min_sample:
        out["note"] = f"sampel {n} < {min_sample}: jangan menyimpulkan dari angka ini"
    return out


def exit_category(row: dict[str, Any]) -> str:
    """tp | sl | be | trailing | time_stop | manual | broker | other (from the stored row)."""
    text = str(row.get("close_reason") or "").lower()
    state = str(row.get("sl_state") or "")
    if text.startswith(("autopilot_close", "guardian_close")):  # guardian_close: older rows
        return "AUTOPILOT_CLOSE"
    if "time-stop" in text or "time stop" in text or "timestop" in text:
        return "time_stop"
    if "tp kena" in text or text.endswith(" tp"):
        return "tp"
    if "sl+ kena" in text or "sl kena" in text:
        if state == "trailing":
            return "trailing"
        if state == "be_plus":
            return "be"
        return "sl"
    if "di broker" in text:
        px, sl, tp = row.get("close_price"), row.get("stop_loss"), row.get("take_profit")
        if px is not None and tp is not None and abs(float(px) - float(tp)) < 1e-9:
            return "tp"
        if px is not None and sl is not None and abs(float(px) - float(sl)) < 1e-9:
            return {"trailing": "trailing", "be_plus": "be"}.get(state, "sl")
        return "broker"
    if "stop" in text or "manual" in text or "kill" in text:
        return "manual"
    return "other"


def wib_session(dt: datetime) -> str:
    """WIB trading session bucket used by the breakdowns."""
    h = dt.astimezone(WIB).hour
    if 7 <= h < 14:
        return "ASIA_WIB_07_14"
    if 14 <= h < 19:
        return "LONDON_WIB_14_19"
    if 19 <= h < 24:
        return "NEWYORK_WIB_19_24"
    return "LATE_WIB_00_07"


# ---------------------------------------------------------------------------------------------
# trades
# ---------------------------------------------------------------------------------------------


def exit_slippage(r: dict[str, Any]) -> dict[str, Any] | None:
    """Planned SL/TP level vs the broker exit fill; positive = worse than planned. None when the
    close was not an SL/TP deal from broker history."""
    if r.get("exit_slippage_price") is None:
        return None
    return {
        "level": r["exit_planned_kind"],
        "plannedPrice": r["exit_planned_price"],
        "exitPrice": r["close_price"],
        "entryFillPrice": r.get("entry_fill_price"),
        "slippagePrice": r["exit_slippage_price"],
        "slippageUsd": r["exit_slippage_usd"],
    }


def trade_view(r: dict[str, Any]) -> dict[str, Any]:
    opened, closed = parse_ts(r["opened_at"]), parse_ts(r["closed_at"])
    d = 1 if r["side"] == "buy" else -1
    risk = abs(float(r["open_price"]) - float(r["initial_sl"]))
    mfe = mae = None
    if risk > 0:
        if r["best_price"] is not None:
            mfe = round((float(r["best_price"]) - float(r["open_price"])) * d / risk, 3)
        if r["worst_price"] is not None:
            mae = round((float(r["worst_price"]) - float(r["open_price"])) * d / risk, 3)
    cs = float(r["contract_size"] or 1.0)
    net = float(r["net_pnl_usd"] or 0.0)
    fees = float(r["fees_usd"] or 0.0)
    out = {
        "id": r["id"],
        "positionId": r["position_id"],
        "botId": r["bot_id"],
        "botName": BOT_NAMES.get(r["bot_id"], r["bot_id"]),
        "instrument": r["instrument"],
        "mode": r["mode"],
        "side": r["side"],
        "volume": float(r["initial_volume"]),
        "entryPrice": float(r["open_price"]),
        "exitPrice": float(r["close_price"]) if r["close_price"] is not None else None,
        "initialSl": float(r["initial_sl"]),
        "finalSl": float(r["stop_loss"]) if r["stop_loss"] is not None else None,
        "initialTp": float(r["initial_tp"] if r.get("initial_tp") is not None else r["take_profit"])
        if (r.get("initial_tp") is not None or r["take_profit"] is not None)
        else None,
        "finalTp": float(r["take_profit"]) if r["take_profit"] is not None else None,
        "slState": r["sl_state"],
        "durationSeconds": int((closed - opened).total_seconds()) if opened and closed else None,
        "netPnlUsd": round(net, 4),
        "grossPnlUsd": round(net + fees, 4),
        "feesUsd": round(fees, 4),
        "spreadAtEntry": r["spread_at_entry"],
        "contractSize": cs,
        "mfeR": mfe,
        "maeR": mae,
        "exitReason": exit_category(r),
        "closeReasonText": r["close_reason"],
        "entryReason": r["entry_reason"],
        "configRevision": r["config_revision"],
        "strategyVersion": r["strategy_version"],
        "pyramidLayer": int(r["pyramid_layer"] or 1),
        "openedAt": r["opened_at"],
        "closedAt": r["closed_at"],
        "exitSlippage": exit_slippage(r),
    }
    return with_wib(out, "openedAt", "closedAt")


def _cursor_enc(closed_at: str, rid: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([closed_at, rid]).encode()).decode()


def _cursor_dec(cursor: str) -> tuple[str, str]:
    from app.pybots.orchestrator import LifecycleError

    try:
        a, b = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        return str(a), str(b)
    except Exception as exc:
        raise LifecycleError(422, "invalid_cursor", "cursor tidak valid") from exc


def _sltp_history(eng: PyBotsEngine, row_id: str) -> list[dict[str, Any]]:
    return [with_wib(h, "at") for h in eng.store.sltp_history(row_id)]


def trades(
    eng: PyBotsEngine,
    *,
    bot_id: str | None,
    mode: str | None,
    since: str | None,
    until: str | None,
    limit: int,
    cursor: str | None,
) -> dict[str, Any]:
    if bot_id:
        eng._check_bot(bot_id)  # noqa: SLF001
    acct_key = eng.bridge.account_key(mode or eng._broker_mode())  # noqa: SLF001
    q = "SELECT * FROM python_bot_positions WHERE status = 'closed' AND account_key = ?"
    args: list[Any] = [acct_key]
    for col, val in (("bot_id", bot_id), ("mode", mode)):
        if val:
            q += f" AND {col} = ?"
            args.append(val)
    if since:
        q += " AND closed_at >= ?"
        args.append(since)
    if until:
        q += " AND closed_at < ?"
        args.append(until)
    if cursor:
        c_at, c_id = _cursor_dec(cursor)
        q += " AND (closed_at < ? OR (closed_at = ? AND id < ?))"
        args += [c_at, c_at, c_id]
    q += " ORDER BY closed_at DESC, id DESC LIMIT ?"
    args.append(limit + 1)
    with eng.store._store.connect() as conn:  # noqa: SLF001
        rows = [dict(r) for r in conn.execute(q, args).fetchall()]
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [
            {
                **trade_view(r),
                "sltpHistory": _sltp_history(eng, r["id"]),
            }
            for r in rows
        ],
        "nextCursor": _cursor_enc(rows[-1]["closed_at"], rows[-1]["id"]) if more and rows else None,
        "count": len(rows),
    }


# ---------------------------------------------------------------------------------------------
# telemetry breakdowns
# ---------------------------------------------------------------------------------------------


def _regime_bucket(r: dict[str, Any]) -> tuple[str, str]:
    try:
        reg = json.loads(r["regime_json"]) if r["regime_json"] else {}
    except ValueError:
        reg = {}
    adx, ratio = reg.get("adxM15"), reg.get("atrRatioM5")
    if adx is None:
        a = "adx_unknown"
    elif adx < 20:
        a = "adx_low"
    elif adx < 30:
        a = "adx_mid"
    else:
        a = "adx_high"
    b = (
        "atr_unknown"
        if ratio is None
        else "atr_calm"
        if ratio < 0.9
        else "atr_normal"
        if ratio < 1.3
        else "atr_expanded"
    )
    return a, b


def breakdowns(
    rows: list[dict[str, Any]], skips: dict[str, int], min_sample: int
) -> dict[str, Any]:
    groups: dict[str, dict[str, list[float]]] = {
        "session": defaultdict(list),
        "hourWib": defaultdict(list),
        "regimeAdx": defaultdict(list),
        "regimeAtrRatio": defaultdict(list),
        "direction": defaultdict(list),
        "exitReason": defaultdict(list),
    }
    for r in rows:
        net = float(r["net_pnl_usd"] or 0.0)
        opened = parse_ts(r["opened_at"])
        if opened:
            groups["session"][wib_session(opened)].append(net)
            groups["hourWib"][f"{opened.astimezone(WIB).hour:02d}"].append(net)
        adx_b, atr_b = _regime_bucket(r)
        groups["regimeAdx"][adx_b].append(net)
        groups["regimeAtrRatio"][atr_b].append(net)
        groups["direction"][r["side"]].append(net)
        groups["exitReason"][exit_category(r)].append(net)
    out: dict[str, Any] = {
        name: {k: bucket_stats(v, min_sample) for k, v in sorted(g.items())}
        for name, g in groups.items()
    }
    out["skipReason"] = dict(sorted(skips.items(), key=lambda kv: -kv[1]))
    return out


# ---------------------------------------------------------------------------------------------
# audit paging and summary
# ---------------------------------------------------------------------------------------------


def audit_page(
    eng: PyBotsEngine,
    *,
    bot_id: str | None,
    instrument: str | None,
    event_type: str | None,
    skip_reason: str | None,
    since: str | None,
    until: str | None,
    limit: int,
    cursor: int | None,
) -> dict[str, Any]:
    rows = eng.store.audit_rows(
        bot_id=bot_id,
        instrument=instrument,
        event_type=event_type,
        skip_reason=skip_reason,
        since=since,
        until=until,
        before_id=cursor,
        limit=limit + 1,
    )
    more = len(rows) > limit
    rows = rows[:limit]
    for r in rows:
        r["botName"] = BOT_NAMES.get(r["botId"], r["botId"])
        with_wib(r, "createdAt")
    return {
        "items": rows,
        "count": len(rows),
        "nextCursor": rows[-1]["id"] if more and rows else None,
    }


def audit_summary(
    eng: PyBotsEngine,
    *,
    since: str,
    until: str | None,
    bot_id: str | None,
    window: str,
) -> dict[str, Any]:
    rows = eng.store.audit_summary(since=since, until=until, bot_id=bot_id)
    bots: dict[str, dict[str, Any]] = {}
    for r in rows:
        b = bots.setdefault(
            r["bot_id"],
            {
                "botId": r["bot_id"],
                "botName": BOT_NAMES.get(r["bot_id"], r["bot_id"]),
                "total": 0,
                "eventTypes": {},
                "skipReasons": {},
            },
        )
        n = int(r["n"])
        b["total"] += n
        b["eventTypes"][r["event_type"]] = b["eventTypes"].get(r["event_type"], 0) + n
        if r["sr"]:
            b["skipReasons"][r["sr"]] = b["skipReasons"].get(r["sr"], 0) + n
    for b in bots.values():
        b["skipReasons"] = dict(sorted(b["skipReasons"].items(), key=lambda kv: -kv[1]))
    return {
        "window": window,
        "since": utc_iso(since),
        "until": utc_iso(until),
        "note": (
            "Hitungan dari audit log; SIGNAL_SKIPPED di-throttle per (bot, instrumen, alasan). "
            "Untuk jumlah skip lengkap per jam pakai /telemetry skipReasonBreakdown."
        ),
        "bots": [bots[b] for b in BOT_IDS if b in bots],
    }


# ---------------------------------------------------------------------------------------------
# health, exposure, quote stats
# ---------------------------------------------------------------------------------------------


def _instrument_feeds(eng: PyBotsEngine) -> list[dict[str, Any]]:
    """Quote age and source of every instrument some bot has switched on (demo_sim bots trade
    all of them, each on its own quote)."""
    insts: list[str] = []
    for b in BOT_IDS:
        for i in eng.config(b)[0].instruments:
            if i not in insts:
                insts.append(i)
    rt = eng._rt  # noqa: SLF001
    src_fn = getattr(rt, "instrument_quote_source", None)
    book_fn = getattr(rt, "quote_for_instrument", None)
    sym_map = getattr(rt, "_symbol_map", {}) or {}  # noqa: SLF001
    ws = getattr(rt, "ws_client", None)
    live_fn = getattr(rt, "live_cross_problem", None)
    active = eng.hub.active_instrument()

    def feed_row(inst: str) -> dict[str, Any]:
        q = eng.hub._feed(inst).last_quote  # noqa: SLF001
        book = None
        if callable(book_fn):
            try:
                book = book_fn(inst)
            except Exception:
                book = None
        ref = book or q
        try:
            max_age = int(rt.store.get_risk_limits(instrument=inst).max_quote_age_ms)
        except Exception:
            max_age = 5000
        symbol = sym_map.get(inst) if isinstance(sym_map, dict) else None
        subscribed = bool(
            inst == active
            or (ws is not None and symbol and getattr(ws, "extra_streamed", None)
                and ws.extra_streamed(symbol))
        )
        sub_fn = getattr(rt, "instrument_ws_subscribed", None)
        if callable(sub_fn):
            subscribed = bool(sub_fn(inst))
        live_fn_stream = getattr(rt, "instrument_stream_live", None)
        if callable(live_fn_stream):
            streamed = bool(live_fn_stream(inst))
        else:
            streamed = subscribed and getattr(ref, "source", None) == "exness_ws"
        ws_age_fn = getattr(ws, "extra_tick_age_ms", None) if ws is not None else None
        ws_tick_age = None
        if inst == active:
            q_src = getattr(getattr(q, "tick", None), "source", None)
            ws_tick_age = q.age_ms() if q is not None and q_src == "exness_ws" else None
        elif callable(ws_age_fn) and symbol:
            try:
                ws_tick_age = ws_age_fn(symbol)
            except Exception:
                ws_tick_age = None
        try:
            mh = evaluate_market_hours(inst)
            market_open, market_state = mh.is_open, mh.status
        except Exception:
            market_open, market_state = True, "open"
        live_why = None
        if inst != active and callable(live_fn):
            try:
                live_why = live_fn(inst)
            except Exception as exc:
                live_why = f"ERROR:{type(exc).__name__}"
        age = ref.age_ms() if ref is not None else None
        if not market_open:
            status = "market_closed"  # not an outage: the broker publishes no quotes now
        elif ref is None:
            status = "no_data"
        else:
            status = "stale" if age > max_age else "ok"
        return (
            {
                "instrument": inst,
                "brokerSymbol": symbol,
                "source": src_fn(inst) if callable(src_fn) else None,
                "quoteSource": getattr(ref, "source", None),
                "streamConnected": streamed,
                "wsSubscribed": subscribed,
                "lastWsTickAgeMs": ws_tick_age,
                "lastQuoteAgeMs": age,
                "maxQuoteAgeMs": max_age,
                "marketOpen": market_open,
                "marketStatus": market_state,
                "status": status,
                "liveExecutable": inst == active or live_why is None,
                "liveBlockReason": None if inst == active else live_why,
            }
        )

    out: list[dict[str, Any]] = []
    for inst in insts:
        try:
            out.append(feed_row(inst))
        except Exception as exc:  # one broken feed must never turn /health into a 500
            logger.warning("instrument feed row %s failed: %s", inst, exc, exc_info=True)
            out.append(
                {
                    "instrument": inst,
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "streamConnected": False,
                    "liveExecutable": False,
                }
            )
    return out


def _age_ms_of(at: Any) -> int | None:
    if not isinstance(at, datetime):
        return None
    return max(0, int((datetime.now(UTC) - at).total_seconds() * 1000))


def _ws_ticks_diagnostics(eng: PyBotsEngine) -> dict[str, Any] | None:
    """What the Exness ticks WebSocket really delivers: tick counts and last tick age per
    symbol, ticks for names that were not subscribed, and the last non-tick frames (an
    ``error`` frame explains a rejected subscription)."""
    ws = getattr(eng._rt, "ws_client", None)  # noqa: SLF001
    if ws is None:
        return None
    try:
        age_fn = getattr(ws, "extra_tick_age_ms", None)
        counts = dict(getattr(ws, "extra_tick_counts", {}) or {})
        symbols = list(getattr(ws, "extra_symbols", []) or [])
        return {
            "ticksConnected": bool(getattr(ws, "ticks_connected", False)),
            "reconnects": int(getattr(ws, "reconnects", 0) or 0),
            "lastFrameAgeMs": _age_ms_of(getattr(ws, "last_frame_at", None)),
            "extraSymbols": symbols,
            "perSymbol": {
                sym: {
                    "ticks": int(counts.get(sym, 0)),
                    "lastTickAgeMs": age_fn(sym) if callable(age_fn) else None,
                }
                for sym in symbols
            },
            "unroutedInstruments": dict(getattr(ws, "unrouted_instruments", {}) or {}),
            "handlerErrors": dict(getattr(ws, "extra_tick_errors", {}) or {}),
            "lastControlFrames": list(getattr(ws, "control_frames", []) or [])[-5:],
        }
    except Exception as exc:  # diagnostics must never break /health
        return {"error": f"{type(exc).__name__}: {exc}"}


RECONCILE_STALE_SECONDS = 180.0


def feature_flags(eng: PyBotsEngine) -> dict[str, Any]:
    """Opt-in features and their live values: global and per bot (base config)."""
    store = eng._rt.store  # noqa: SLF001
    bots: dict[str, Any] = {}
    for b in BOT_IDS:
        cfg, rev = eng.config(b)
        bots[b] = {"configRevision": rev, **bot_flags(cfg)}
    return {
        "aiAutopilot": {b: eng.guard.enabled(b) for b in BOT_IDS},
        "autopilot": {
            "adaptiveLotSizing": bool(store.get_autopilot_config().adaptive_lot_sizing),
        },
        "bots": bots,
        "maxRiskPctOfEquity": store.get_risk_limits().max_risk_pct_of_equity,
    }


def bot_flags(cfg: Any) -> dict[str, Any]:
    out = {
        "adaptiveLot": cfg.risk.adaptiveLot,
        "maxRiskPctOfEquity": cfg.risk.maxRiskPctOfEquity,
        "countExternalPositions": cfg.risk.countExternalPositions,
        "beWhenPartialSkipped": cfg.management.beWhenPartialSkipped,
    }
    s = cfg.strategy
    for key in ("directionCooldown", "requireHtfNonOpposing", "confirmationCandle"):
        if key in s:
            out[key] = bool(s[key].get("enabled"))
    if "pyramidBelowMinLot" in s:
        out["pyramidBelowMinLot"] = s["pyramidBelowMinLot"]
    return out


def deployment(eng: PyBotsEngine) -> dict[str, Any]:
    """Build, config schema and feature flags: how an operator verifies a deploy by GET."""
    return {
        "build": build_info(),
        "configSchema": {"version": CONFIG_SCHEMA_VERSION, "hash": schema_fingerprint()},
        "featureFlags": feature_flags(eng),
    }


def attribution_view(eng: PyBotsEngine, bot: str) -> dict[str, Any]:
    """How the newest non-shadow fill was attributed (recorded passively, never by a test
    order)."""
    row = eng.store.last_attributed(bot)
    if row is None:
        return {"lastResolution": None}
    try:
        data = json.loads(row["attribution_json"])
    except ValueError:
        return {"lastResolution": None}
    return {
        "lastResolution": {
            **data,
            "mode": row["mode"],
            "instrument": row["instrument"],
            "positionId": row["position_id"],
            "openedAt": row["opened_at"],
        }
    }


def bot_health(eng: PyBotsEngine, bot: str) -> dict[str, Any]:
    eng._check_bot(bot)  # noqa: SLF001
    full = health(eng)
    item = next(x for x in full["bots"] if x["botId"] == bot)
    holds = eng.order_holds(bot)
    ok = item["status"] in ("ok", "off", "paused") and not holds and not full["reconcileStale"]
    return {
        **item,
        "status": item["status"],
        "overall": "ok" if ok else "degraded",
        "orderHolds": holds,
        "reconciledAt": full["reconciledAt"],
        "reconcileAgeSeconds": full["reconcileAgeSeconds"],
        "reconcileStale": full["reconcileStale"],
        "attribution": item["attribution"],
        "build": full["build"],
    }


def health(eng: PyBotsEngine) -> dict[str, Any]:
    now = time.time()
    active = eng.hub.active_instrument()
    q = eng.hub._feed(active).last_quote  # noqa: SLF001
    feed = {
        "activeInstrument": active,
        "lastQuoteAgeMs": q.age_ms() if q is not None else None,
        "live": bool(q.live) if q is not None else False,
        "status": "no_data" if q is None else ("stale" if q.age_ms() > 5000 else "ok"),
    }
    bots: list[dict[str, Any]] = []
    for b in BOT_IDS:
        st = eng.store.get_state(b)
        last = parse_ts(st.get("last_cycle_at"))
        age = round(now - last.timestamp(), 1) if last else None
        interval = eng.cycle_interval(b)
        enabled = bool(st["enabled"])
        status = (
            "off"
            if not enabled
            else "paused"
            if st["paused"]
            else "never_ran"
            if last is None
            else "stalled"
            if age is not None and age > max(30.0, interval * 5)
            else "ok"
        )
        bots.append(
            {
                "botId": b,
                "botName": BOT_NAMES[b],
                "enabled": enabled,
                "executionMode": st["execution_mode"],
                "paused": bool(st["paused"]),
                "status": status,
                "lastCycleAt": utc_iso(st.get("last_cycle_at")),
                "lastCycleAtWib": wib_iso(st.get("last_cycle_at")),
                "lastCycleAgeSeconds": age,
                "expectedIntervalSeconds": interval,
                "lastError": st.get("last_error"),
                "taskAlive": eng.task_alive(b),
                "dataAgeMs": feed["lastQuoteAgeMs"],
                "attribution": attribution_view(eng, b),
                "aiAutopilot": eng.guard.status(b),
            }
        )
    running = bool(eng._running)  # noqa: SLF001
    last_rec = parse_ts(eng.reconciled_at)
    rec_age = round(now - last_rec.timestamp(), 1) if last_rec else None
    rec_stale = running and (rec_age is None or rec_age > RECONCILE_STALE_SECONDS)
    unknown = eng.order_holds()
    bots_ok = all(x["status"] in ("ok", "off", "paused") for x in bots)
    return {
        "now": datetime.now(UTC).isoformat(),
        "nowWib": datetime.now(WIB).isoformat(),
        **deployment(eng),
        "engineRunning": running,
        "reconciledAt": eng.reconciled_at,
        "reconcileAgeSeconds": rec_age,
        "reconcileStale": rec_stale,
        "unknownOrders": unknown,
        "killSwitchActive": bool(eng._rt.kill_switch.status().active),  # noqa: SLF001
        "feed": feed,
        "wsTicks": _ws_ticks_diagnostics(eng),
        "instrumentFeeds": _instrument_feeds(eng),
        "bots": bots,
        "status": "ok" if bots_ok and not rec_stale and not unknown else "degraded",
    }


async def exposure(eng: PyBotsEngine) -> dict[str, Any]:
    """Combined exposure per underlying across bots, AI Autopilot and manual positions."""
    bmode = eng._broker_mode()  # noqa: SLF001
    per: dict[str, dict[str, Any]] = {}

    def slot(inst: str) -> dict[str, Any]:
        return per.setdefault(
            inst,
            {
                "instrument": inst,
                "longLots": 0.0,
                "shortLots": 0.0,
                "riskToSlUsd": 0.0,
                "unprotectedPositions": 0,
                "owners": {},
            },
        )

    def add(owner: str, inst: str, side: str, lots: float, risk: float | None, pid: str) -> None:
        s = slot(inst)
        s["longLots" if side == "buy" else "shortLots"] += lots
        if risk is None:
            s["unprotectedPositions"] += 1
        else:
            s["riskToSlUsd"] += risk
        o = s["owners"].setdefault(
            owner,
            {
                "owner": owner,
                "ownerName": BOT_NAMES.get(owner, owner),
                "lots": 0.0,
                "riskToSlUsd": 0.0,
                "positions": [],
            },
        )
        o["lots"] += lots
        o["riskToSlUsd"] += risk or 0.0
        o["positions"].append({"positionId": pid, "side": side, "lots": lots, "riskUsd": risk})

    mine_pids: set[str] = set()
    for r in eng.store.open_positions(mode=bmode, account_key=eng.bridge.account_key(bmode)):
        mine_pids.add(str(r["position_id"]))
        cs = float(r["contract_size"] or 1.0)
        sl = r["stop_loss"]
        # Risk to the CURRENT SL: negative when the stop already locks profit, floored at 0.
        d = 1 if r["side"] == "buy" else -1
        risk = (
            max(0.0, (float(r["open_price"]) - float(sl)) * d * float(r["volume"]) * cs)
            if sl is not None
            else None
        )
        pid = str(r["position_id"])
        add(r["bot_id"], r["instrument"], r["side"], float(r["volume"]), risk, pid)
    try:
        positions = await eng._rt.active_adapter().list_positions(  # noqa: SLF001
            eng._rt.market_data.latest_tick  # noqa: SLF001
        )
    except Exception:
        positions = []
    for p in positions:
        pid = str(p.id)
        if pid in mine_pids:
            continue
        inst = str(getattr(p, "instrument", "") or eng.hub.active_instrument())
        from app.instruments import normalize_instrument

        inst = normalize_instrument(inst)
        cs = eng._contract_size(inst)  # noqa: SLF001
        owner = eng.bridge.owner_of(bmode, pid)
        d = 1 if p.side == "buy" else -1
        risk = (
            max(0.0, (float(p.open_price) - float(p.stop_loss)) * d * float(p.volume) * cs)
            if p.stop_loss
            else None
        )
        add(owner, inst, p.side, float(p.volume), risk, pid)
    items = []
    for s in per.values():
        net = s["longLots"] - s["shortLots"]
        items.append(
            {
                "instrument": s["instrument"],
                "totalLots": round(s["longLots"] + s["shortLots"], 4),
                "longLots": round(s["longLots"], 4),
                "shortLots": round(s["shortLots"], 4),
                "netLots": round(net, 4),
                "netDirection": "flat" if abs(net) < 1e-9 else ("long" if net > 0 else "short"),
                "riskToSlUsd": round(s["riskToSlUsd"], 2),
                "unprotectedPositions": s["unprotectedPositions"],
                "owners": [
                    {**o, "lots": round(o["lots"], 4), "riskToSlUsd": round(o["riskToSlUsd"], 2)}
                    for o in s["owners"].values()
                ],
            }
        )
    coord = eng.coordination()
    return {
        "engineMode": eng._engine_mode(),  # noqa: SLF001
        "items": sorted(items, key=lambda x: x["instrument"]),
        "limits": {
            "maxCombinedInstrumentRiskUsd": coord.get("maxCombinedInstrumentRiskUsd"),
            "maxTotalOpenPositionsAllBots": coord.get("maxTotalOpenPositionsAllBots"),
        },
        "note": (
            "riskToSlUsd = jarak ke SL saat ini x lot x kontrak; SL yang sudah di atas entry "
            "dihitung 0. Posisi tanpa SL dihitung di unprotectedPositions."
        ),
    }


def quote_stats(eng: PyBotsEngine) -> dict[str, Any]:
    out = []
    for (bot, inst), s in sorted(eng.quote_counters.items()):
        ages = sorted(s["ages"])
        n = len(ages)
        cycles = int(s["cycles"])

        def pct(p: float, ages: list[int] = ages, n: int = n) -> int | None:
            return ages[min(n - 1, int(p * n))] if n else None

        try:
            limit = int(effective_config(eng.config(bot)[0], inst, None).filters.maxQuoteAgeMs)
        except Exception:
            limit = None
        out.append(
            {
                "botId": bot,
                "botName": BOT_NAMES[bot],
                "instrument": inst,
                "cycles": cycles,
                "staleBlocked": int(s["stale"]),
                "staleBlockedPct": round(100 * s["stale"] / cycles, 2) if cycles else None,
                "maxQuoteAgeMs": limit,
                "ageMsSamples": n,
                "ageMsP50": pct(0.5),
                "ageMsP90": pct(0.9),
                "ageMsP99": pct(0.99),
                "ageMsMax": ages[-1] if ages else None,
                "since": utc_iso(s["since"]),
            }
        )
    return {
        "items": out,
        "note": (
            "Statistik in-memory sejak engine start (reset saat restart). Naikkan "
            "filters.maxQuoteAgeMs hanya bila P90 umur quote jauh di atas ambangnya."
        ),
    }


# ---------------------------------------------------------------------------------------------
# contract specs
# ---------------------------------------------------------------------------------------------


def pip_price(instrument: str) -> float:
    """1 pip in price units: 10 ticks (XAUUSD 0.10, EURUSD 0.0001)."""
    return round(10.0 ** -get_instrument_profile(instrument).point_digits * 10, 10)


def contract_specs(eng: PyBotsEngine, instrument: str | None = None) -> dict[str, Any]:
    from app.instruments import SUPPORTED_INSTRUMENTS, normalize_instrument

    insts = [normalize_instrument(instrument)] if instrument else list(SUPPORTED_INSTRUMENTS)
    profile_key = eng._account_profile()  # noqa: SLF001
    now = datetime.now(UTC)
    items = []
    for inst in insts:
        p = get_instrument_profile(inst)
        try:
            mh = evaluate_market_hours(inst, now=now)
            hours = {
                "isOpen": bool(mh.is_open),
                "is24x7": bool(p.is_24x7),
                "reason": getattr(mh, "reason", None),
            }
        except Exception:
            hours = {"isOpen": None, "is24x7": bool(p.is_24x7), "reason": None}
        tick_size = 10.0**-p.point_digits
        pip = pip_price(inst)
        cs = float(p.contract_size)
        cent = profile_key == "standard_cent" and bool(p.supports_cent)
        items.append(
            {
                "instrument": inst,
                "displayName": p.display_name,
                "category": str(p.category),
                "digits": p.point_digits,
                "pipSize": pip,
                "pipDefinition": "1 pip = 10 tick (XAUUSD 0.10, EURUSD 0.0001)",
                "tickSize": round(tick_size, 10),
                "contractSize": cs,
                "centContractSize": float(p.cent_contract_size) if p.supports_cent else None,
                "tickValueUsdPerLot": round(tick_size * cs, 6),
                "pipValueUsdPerLot": round(pip * cs, 6),
                "volumeMin": float(p.volume_min),
                "volumeMax": float(p.volume_max),
                "volumeStep": float(p.volume_step),
                "maxLotDefault": float(p.default_max_lot),
                "maxLeverageDefault": int(p.default_max_leverage),
                "marketHours": hours,
                "lotUnit": "cent lot (1 lot = contractSize/100)" if cent else "standard lot",
            }
        )
    return {
        "accountProfile": profile_key,
        "items": items,
        "note": "Nilai dari profil instrumen engine; konfirmasi kontrak broker aktif sebelum live.",
    }


# ---------------------------------------------------------------------------------------------
# blackout calendar
# ---------------------------------------------------------------------------------------------


def active_manual_blackout(
    eng: PyBotsEngine, bot: str, inst: str, now: datetime | None = None
) -> dict[str, Any] | None:
    now = now or datetime.now(UTC)
    for b in eng.store.blackouts():
        s, e = parse_ts(b["startAt"]), parse_ts(b["endAt"])
        if s is None or e is None or not (s <= now < e):
            continue
        if b["botIds"] and bot not in b["botIds"]:
            continue
        if b["instruments"] and inst not in b["instruments"]:
            continue
        return b
    return None
