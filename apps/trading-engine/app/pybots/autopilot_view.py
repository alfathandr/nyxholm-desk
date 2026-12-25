"""What the AI Autopilot sees when it watches one instrument of one bot.

``build_context`` reads the desk through the runtime and is tied to the desk's active instrument.
``GuardView`` stands in for the runtime: it shows the bot position's own instrument, only the
watched positions, and hands everything else to the real runtime. It only answers reads.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.bot.quant import compute_fibonacci_pivots
from app.domain import TickSnapshot, fmt_price, utc_now
from app.instruments import normalize_instrument
from app.schemas.trading import TradingCandle, TradingCandlesResponse

CANDLES = {"M1": 240, "M5": 240, "M15": 240, "H1": 240, "H4": 240}


def _text(value: float, digits: int) -> str:
    return fmt_price(Decimal(str(value)), digits)


class _Market:
    def __init__(self, view: GuardView) -> None:
        self._view = view
        self.instrument = view.instrument
        self.latest_tick = view.tick

    def get_candles(self, timeframe: str, count: int = 200) -> TradingCandlesResponse:
        view = self._view
        if view.is_active:
            return view.runtime.market_data.get_candles(timeframe, count=count)
        return view.candles(timeframe, count)


class _Adapter:
    def __init__(self, view: GuardView) -> None:
        self._view = view
        self._real = view.runtime.active_adapter()
        self.mode = self._real.mode

    async def get_account(self, quote: Any) -> Any:
        view = self._view
        rt = view.runtime
        account = await self._real.get_account(rt.market_data.latest_tick)
        if view.is_active:
            return account
        size = rt.contract_size_for_instrument(self.mode, view.instrument)
        return account.model_copy(update={"contract_size": str(size)})

    async def list_positions(self, quote: Any = None) -> list[Any]:
        return list(self._view.positions)

    async def list_orders(self) -> list[Any]:
        ids = {p.id for p in self._view.positions}
        orders = await self._real.list_orders()
        return [o for o in orders if str(o.position_id or "") in ids]

    async def list_history(self, **kwargs: Any) -> Any:
        return await self._real.list_history(**kwargs)

    async def get_candles(self, timeframe: str, count: int = 200) -> Any:
        if self._view.is_active:
            return await self._real.get_candles(timeframe, count=count)
        return self._view.candles(timeframe, count)


class _Store:
    def __init__(self, view: GuardView) -> None:
        self._view = view

    def __getattr__(self, name: str) -> Any:
        return getattr(self._view.runtime.store, name)

    def get_risk_limits(self, instrument: str | None = None) -> Any:
        return self._view.runtime.store.get_risk_limits(
            instrument=instrument or self._view.instrument
        )

    def list_autopilot_logs(self, **kwargs: Any) -> list[Any]:
        # The desk's own cycle memory talks about the desk's instrument only.
        if not self._view.is_active:
            return []
        return self._view.runtime.store.list_autopilot_logs(**kwargs)


class GuardView:
    def __init__(
        self,
        runtime: Any,
        instrument: str,
        tick: TickSnapshot,
        positions: list[Any],
    ) -> None:
        self.runtime = runtime
        self.instrument = normalize_instrument(instrument)
        self.active_instrument = self.instrument
        self.tick = tick
        self.positions = positions
        self.is_active = self.instrument == normalize_instrument(runtime.market_data.instrument)
        self._bars: dict[str, list[Any]] = {}
        self.market_data = _Market(self)
        self.store = _Store(self)

    async def load_candles(self, hub: Any) -> None:
        if not self.is_active:
            self._bars = {
                tf: await hub.candles(self.instrument, tf, n) for tf, n in CANDLES.items()
            }

    def __getattr__(self, name: str) -> Any:
        return getattr(self.runtime, name)

    def candles(self, timeframe: str, count: int) -> TradingCandlesResponse:
        digits = self.tick.point_digits
        items = [
            TradingCandle(
                time=b.t,
                open=_text(b.o, digits),
                high=_text(b.h, digits),
                low=_text(b.l, digits),
                close=_text(b.c, digits),
                volume=str(b.v),
            )
            for b in self._bars.get(timeframe, [])[-count:]
        ]
        return TradingCandlesResponse(
            instrument=self.instrument,
            timeframe=timeframe,  # type: ignore[arg-type]
            source="python-bots",
            items=items,
        )

    def active_adapter(self) -> Any:
        return _Adapter(self)

    def contract_size_for_mode(self, mode: str) -> Decimal:
        return self.runtime.contract_size_for_instrument(mode, self.instrument)

    def close_commission_usd_for_mode(
        self, mode: str, volume: Decimal, instrument: str | None = None
    ) -> Decimal | None:
        return self.runtime.close_commission_usd_for_mode(
            mode, volume, instrument=instrument or self.instrument
        )

    def _guard_spec(self, mode: Any, contract_size: str, *, instrument: str | None = None) -> Any:
        return self.runtime._guard_spec(  # noqa: SLF001
            mode, contract_size, instrument=instrument or self.instrument
        )

    async def daily_pivot(self) -> Any:
        if self.is_active:
            return await self.runtime.daily_pivot()
        return compute_fibonacci_pivots(
            self.candles("H1", 240).items, now=utc_now(), instrument=self.instrument
        )

    async def get_orderbook(self, depth: int = 20) -> Any:
        return await self.runtime.orderbook.fetch(self.instrument, depth=depth, quote=self.tick)
