"""In-memory virtual broker for backtests.

It has zero access to live order functions, the live ledger, live daily loss or cooldowns.
Prices on candles are BID. A BUY opens at ask (bid + spread) and closes at bid; a SELL opens at
bid and closes at ask. SL/TP are evaluated per M5 bar; when both are inside one bar (or a
ratchet needs the price path) the M1 sub-bars are walked in order, and if both levels are still
inside the same M1 bar the stop is assumed first (conservative).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from app.backtest.bars import Bar, wib_session
from app.backtest.risk import RatchetConfig
from app.instruments import get_instrument_profile
from app.ledger.pairing import DEFAULT_BE_BAND, classify_exit_reason
from app.risk.sizing import floor_volume, is_runner

Side = Literal["buy", "sell"]
AccountType = Literal["standard", "standard_cent", "pro", "raw_spread", "zero"]
COMMISSION_FALLBACK_PATH = (
    Path(__file__).resolve().parent.parent / "strategies" / "seed" / "commission_fallback.json"
)


@lru_cache(maxsize=1)
def _commission_table() -> dict[str, Any]:
    return json.loads(COMMISSION_FALLBACK_PATH.read_text(encoding="utf-8"))


def roundtrip_commission_per_lot(account_type: str, symbol: str) -> float:
    """USD per 1.0 lot round trip: raw_spread/zero from commission_fallback.json, else 0."""
    if account_type not in ("raw_spread", "zero"):
        return 0.0
    prof = _commission_table()["profiles"][account_type]
    row = prof["symbols"].get(symbol) or prof["default"]
    return float(row["roundTrip"])


@dataclass(slots=True)
class BrokerConfig:
    symbol: str = "XAUUSD"
    account_type: AccountType = "standard"
    currency: Literal["USD", "USC"] = "USD"
    initial_balance: float = 1000.0
    slippage_k: float = 0.0  # adverse slippage = k * ATR on market entries and stop fills
    spread_override: float | None = None
    swap_enabled: bool = False
    commission_roundtrip_override: float | None = None  # USD per lot

    def validate(self) -> None:
        cent = self.account_type == "standard_cent"
        if cent != (self.currency == "USC"):
            raise ValueError("USC currency requires account_type standard_cent and vice versa")
        if self.initial_balance <= 0:
            raise ValueError("initial_balance must be positive")
        if self.slippage_k < 0:
            raise ValueError("slippage_k must be >= 0")


@dataclass(slots=True)
class Position:
    ticket: str
    group_id: str
    side: Side
    volume: float
    entry: float
    sl: float | None
    tp: float | None
    open_ts: int
    initial_sl: float | None
    risk_per_lot: float  # account currency lost per lot at initial SL (0 when no SL)
    ratchet: bool = False
    tag: str = ""
    peak_r: float = 0.0
    commission_open: float = 0.0  # per-lot open-side commission already charged
    swap: float = 0.0
    sl_history: list[tuple[int, float]] = field(default_factory=list)

    @property
    def direction(self) -> int:
        return 1 if self.side == "buy" else -1

    @property
    def r_distance(self) -> float:
        return abs(self.entry - self.initial_sl) if self.initial_sl is not None else 0.0


class VirtualBroker:
    def __init__(self, cfg: BrokerConfig, ratchet: RatchetConfig | None = None) -> None:
        cfg.validate()
        self.cfg = cfg
        self.ratchet = ratchet or RatchetConfig()
        self.profile = get_instrument_profile(cfg.symbol)
        self.digits = self.profile.point_digits
        self.units_per_usd = 100.0 if cfg.currency == "USC" else 1.0
        self.contract_size = float(self.profile.effective_contract_size(cfg.account_type))
        # account currency per 1.0 price unit per 1.0 lot
        self.value_per_price = self.contract_size * self.units_per_usd
        rt = (
            cfg.commission_roundtrip_override
            if cfg.commission_roundtrip_override is not None
            else roundtrip_commission_per_lot(cfg.account_type, self.profile.symbol)
        )
        self.commission_rt_per_lot = rt * self.units_per_usd
        self.min_lot = float(self.profile.volume_min)
        self.lot_step = float(self.profile.volume_step)
        self.max_lot = float(self.profile.volume_max)
        self.balance = cfg.initial_balance
        self.positions: list[Position] = []
        self.closed: list[dict[str, Any]] = []
        self._seq = 0
        self.default_spread = (
            cfg.spread_override
            if cfg.spread_override is not None
            else float(self.profile.default_max_spread)
        )
        self.be_band = DEFAULT_BE_BAND * Decimal(str(self.units_per_usd))

    # ---- helpers ---------------------------------------------------------------------------
    def _round_px(self, px: float) -> float:
        return round(px, self.digits)

    def normalize_volume(self, vol: float) -> float:
        return floor_volume(vol, self.lot_step, self.max_lot)

    def spread_for(self, bar: Bar | None, snapshot_spread: float | None) -> float:
        if self.cfg.spread_override is not None:
            return self.cfg.spread_override
        if snapshot_spread is not None:
            return snapshot_spread
        if bar is not None and bar.spread is not None:
            return bar.spread
        return self.default_spread

    def floating(self, bid: float, spread: float) -> float:
        total = 0.0
        for p in self.positions:
            mark = bid if p.side == "buy" else bid + spread
            total += (mark - p.entry) * p.direction * p.volume * self.value_per_price
        return total

    def equity(self, bid: float, spread: float) -> float:
        return self.balance + self.floating(bid, spread)

    def open_groups(self) -> int:
        return len({p.group_id for p in self.positions})

    def risk_groups(self) -> int:
        """Groups with at least one ticket whose SL is still behind entry (or missing)."""
        out: set[str] = set()
        for p in self.positions:
            if not is_runner(p.side, p.entry, p.sl):
                out.add(p.group_id)
        return len(out)

    # ---- orders ----------------------------------------------------------------------------
    def market_open(
        self,
        *,
        side: Side,
        volume: float,
        t: int,
        bid: float,
        spread: float,
        sl: float | None,
        tp: float | None,
        atr: float | None = None,
        splits: list[tuple[float, float | None]] | None = None,
        ratchet: bool = False,
        tag: str = "",
    ) -> list[Position]:
        """Fill at ask (buy) / bid (sell) with volatility slippage. ``splits`` = [(frac, tp)]."""
        vol = self.normalize_volume(volume)
        if vol < self.min_lot - 1e-12:
            raise ValueError(f"volume {volume} below min lot {self.min_lot}")
        slip = self.cfg.slippage_k * (atr or 0.0)
        direction = 1 if side == "buy" else -1
        raw = (bid + spread if side == "buy" else bid) + direction * slip
        fill = self._round_px(raw)
        if sl is not None and (sl - fill) * direction >= 0:
            raise ValueError("stop loss is on the wrong side of the fill price")
        legs = splits or [(1.0, tp)]
        vols: list[float] = []
        remaining = vol
        for i, (frac, _tp) in enumerate(legs):
            v = remaining if i == len(legs) - 1 else self.normalize_volume(vol * frac)
            vols.append(v)
            remaining = round(remaining - v, 8)
        if any(v < self.min_lot - 1e-12 for v in vols):
            raise ValueError("split leg volume below min lot")
        self._seq += 1
        group = f"G{self._seq}"
        risk_per_lot = abs(fill - sl) * self.value_per_price if sl is not None else 0.0
        half_comm = self.commission_rt_per_lot / 2.0
        out: list[Position] = []
        for i, ((_frac, leg_tp), v) in enumerate(zip(legs, vols, strict=True)):
            pos = Position(
                ticket=f"{group}-{i + 1}",
                group_id=group,
                side=side,
                volume=v,
                entry=fill,
                sl=sl,
                tp=leg_tp,
                open_ts=t,
                initial_sl=sl,
                risk_per_lot=risk_per_lot,
                ratchet=ratchet,
                tag=tag,
                commission_open=half_comm,
            )
            if sl is not None:
                pos.sl_history.append((t, sl))
            self.balance -= half_comm * v
            self.positions.append(pos)
            out.append(pos)
        return out

    def modify(
        self, ticket: str, *, t: int, sl: float | None = None, tp: float | None = None
    ) -> bool:
        for p in self.positions:
            if p.ticket == ticket:
                if sl is not None:
                    p.sl = self._round_px(sl)
                    p.sl_history.append((t, p.sl))
                if tp is not None:
                    p.tp = self._round_px(tp)
                return True
        return False

    def close(
        self,
        ticket: str,
        *,
        t: int,
        bid: float,
        spread: float,
        volume: float | None = None,
        actor: str = "autopilot",
        atr: float | None = None,
    ) -> dict[str, Any] | None:
        pos = next((p for p in self.positions if p.ticket == ticket), None)
        if pos is None:
            return None
        slip = self.cfg.slippage_k * (atr or 0.0)
        px = (bid if pos.side == "buy" else bid + spread) - pos.direction * slip
        return self._close(pos, t, self._round_px(px), volume, kind="close", actor=actor)

    def close_group(
        self, group_id: str, *, t: int, bid: float, spread: float, actor: str = "autopilot"
    ) -> list[dict[str, Any]]:
        out = []
        for p in [p for p in self.positions if p.group_id == group_id]:
            rec = self.close(p.ticket, t=t, bid=bid, spread=spread, actor=actor)
            if rec:
                out.append(rec)
        return out

    def close_all(
        self, *, t: int, bid: float, spread: float, kind: str = "close", actor: str = ""
    ) -> list[dict[str, Any]]:
        out = []
        for p in list(self.positions):
            px = bid if p.side == "buy" else bid + spread
            out.append(self._close(p, t, self._round_px(px), None, kind=kind, actor=actor))
        return out

    def _close(
        self,
        pos: Position,
        t: int,
        price: float,
        volume: float | None,
        *,
        kind: str,
        actor: str = "",
    ) -> dict[str, Any]:
        vol = pos.volume if volume is None else min(pos.volume, self.normalize_volume(volume))
        remaining = round(pos.volume - vol, 8)
        partial = remaining > 1e-9
        if partial and remaining < self.min_lot - 1e-12:
            vol, remaining, partial = pos.volume, 0.0, False
        gross = (price - pos.entry) * pos.direction * vol * self.value_per_price
        comm_close = self.commission_rt_per_lot / 2.0 * vol
        comm_total = (pos.commission_open * vol) + comm_close
        swap_share = pos.swap * (vol / pos.volume) if pos.volume else 0.0
        self.balance += gross - comm_close  # open half and swap were booked earlier
        net = gross - comm_total + swap_share
        pos.swap -= swap_share
        exit_reason = classify_exit_reason(
            direction=pos.side,
            entry_price=Decimal(str(pos.entry)),
            exit_price=Decimal(str(price)),
            net_pnl=Decimal(str(round(net, 8))),
            stop_loss=Decimal(str(pos.sl)) if pos.sl is not None else None,
            take_profit=Decimal(str(pos.tp)) if pos.tp is not None else None,
            raw_kind=kind,
            actor=actor,
            partial=partial or (kind == "tp" and self._has_siblings(pos)),
            be_band=self.be_band,
        )
        risk = pos.risk_per_lot * vol
        rec = {
            "ticket": pos.ticket,
            "groupId": pos.group_id,
            "side": pos.side,
            "volume": round(vol, 8),
            "entryPrice": pos.entry,
            "exitPrice": price,
            "openTs": pos.open_ts,
            "closeTs": t,
            "initialSl": pos.initial_sl,
            "stopLoss": pos.sl,
            "takeProfit": pos.tp,
            "gross": round(gross, 6),
            "commission": round(comm_total, 6),
            "swap": round(swap_share, 6),
            "netPnl": round(net, 6),
            "riskAmount": round(risk, 6),
            "rMultiple": round(net / risk, 4) if risk > 0 else None,
            "exitReason": exit_reason,
            "closeKind": kind,
            "partial": partial,
            "session": wib_session(pos.open_ts),
            "tag": pos.tag,
            "peakR": round(pos.peak_r, 4),
            "slHistory": list(pos.sl_history),
            "currency": self.cfg.currency,
        }
        if partial:
            pos.volume = remaining
        else:
            self.positions.remove(pos)
        self.closed.append(rec)
        return rec

    def _has_siblings(self, pos: Position) -> bool:
        return any(p.group_id == pos.group_id and p is not pos for p in self.positions)

    # ---- bar processing --------------------------------------------------------------------
    def _hits(self, p: Position, b: Bar, spread: float) -> tuple[float | None, float | None]:
        """Return (sl_fill, tp_fill) prices if touched in bar ``b`` (bid OHLC)."""
        sl_fill = tp_fill = None
        if p.side == "buy":
            if p.sl is not None and b.lo <= p.sl:
                sl_fill = min(p.sl, b.o)
            if p.tp is not None and b.h >= p.tp:
                tp_fill = max(p.tp, b.o)
        else:
            ask_o, ask_h, ask_l = b.o + spread, b.h + spread, b.lo + spread
            if p.sl is not None and ask_h >= p.sl:
                sl_fill = max(p.sl, ask_o)
            if p.tp is not None and ask_l <= p.tp:
                tp_fill = min(p.tp, ask_o)
        return sl_fill, tp_fill

    def _fill_stop(self, p: Position, b: Bar, px: float, atr: float | None) -> dict[str, Any]:
        slip = self.cfg.slippage_k * (atr or 0.0)
        return self._close(p, b.ts, self._round_px(px - p.direction * slip), None, kind="sl")

    def _resolve_bar(
        self, p: Position, b: Bar, spread: float, atr: float | None
    ) -> dict[str, Any] | None:
        sl_fill, tp_fill = self._hits(p, b, spread)
        if sl_fill is not None:  # SL first when both are inside the same (sub-)bar
            return self._fill_stop(p, b, sl_fill, atr)
        if tp_fill is not None:
            return self._close(p, b.ts, self._round_px(tp_fill), None, kind="tp")
        return None

    def _apply_ratchet(self, p: Position, b: Bar, spread: float) -> None:
        r = p.r_distance
        if not p.ratchet or r <= 0:
            return
        fav = (b.h - p.entry) if p.side == "buy" else (p.entry - (b.lo + spread))
        peak = fav / r
        if peak > p.peak_r:
            p.peak_r = peak
        lock = self.ratchet.lock_for(p.peak_r)
        if lock is None:
            return
        new_sl = self._round_px(p.entry + p.direction * lock * r)
        if p.sl is None or (new_sl - p.sl) * p.direction > 0:  # never moves backwards
            p.sl = new_sl
            p.sl_history.append((b.ts + 60, new_sl))

    def process_bar(
        self,
        bar: Bar,
        sub_bars: list[Bar],
        *,
        spread: float,
        atr: float | None = None,
    ) -> list[dict[str, Any]]:
        """Evaluate SL/TP (and ratchet) for one M5 ``bar`` using its M1 ``sub_bars``."""
        closed: list[dict[str, Any]] = []
        for p in list(self.positions):
            if p.open_ts > bar.ts:
                continue  # opened at this bar's close or later
            sl_fill, tp_fill = self._hits(p, bar, spread)
            need_path = p.ratchet or (sl_fill is not None and tp_fill is not None)
            if need_path and sub_bars:
                for sb in sub_bars:
                    if sb.ts < p.open_ts:
                        continue
                    rec = self._resolve_bar(p, sb, spread, atr)
                    if rec is not None:
                        closed.append(rec)
                        break
                    self._apply_ratchet(p, sb, spread)
                continue
            rec = self._resolve_bar(p, bar, spread, atr)
            if rec is not None:
                closed.append(rec)
            elif p.ratchet:
                self._apply_ratchet(p, bar, spread)
        return closed

    def apply_rollover(self, ts: int) -> None:
        """Charge swap per lot for positions held through a rollover at ``ts`` (if enabled)."""
        if not self.cfg.swap_enabled:
            return
        weekday = (ts // 86400 + 3) % 7  # 0 = Monday
        mult = 3.0 if (weekday == 2 and not self.profile.is_24x7) else 1.0
        cent_scale = 0.01 if self.cfg.account_type == "standard_cent" else 1.0
        for p in self.positions:
            rate = float(
                self.profile.default_swap_long
                if p.side == "buy"
                else self.profile.default_swap_short
            )
            amount = rate * cent_scale * self.units_per_usd * p.volume * mult
            p.swap += amount
            self.balance += amount
