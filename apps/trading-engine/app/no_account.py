"""Adapter used while no Exness account is attached (engine mode ``none``).

The market data still works; positions, orders and history are empty. Everything that needs an
account (balance, orders) is refused with one clear message instead of an invented number.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import NoReturn

from app.domain import TickSnapshot
from app.market_data.gateway import MarketDataGateway
from app.schemas.trading import (
    Timeframe,
    TradingAccount,
    TradingCandlesResponse,
    TradingHistoryResponse,
    TradingMode,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingOperationAck,
    TradingOrder,
    TradingPlaceOrderRequest,
    TradingPosition,
)

NO_ACCOUNT_CODE = "no_exness_account"
NO_ACCOUNT_MESSAGE = "Belum ada akun Exness yang terhubung. Hubungkan akun Exness dulu."


class NoAccountError(ValueError):
    """The request needs an Exness account and none is attached."""

    def __init__(self) -> None:
        super().__init__(NO_ACCOUNT_MESSAGE)


def _refuse() -> NoReturn:
    raise NoAccountError


class NoAccountAdapter:
    def __init__(self, market_data: MarketDataGateway) -> None:
        self._market_data = market_data

    @property
    def mode(self) -> TradingMode:
        return "none"

    async def get_account(self, quote: TickSnapshot | None) -> TradingAccount:
        _refuse()

    async def get_candles(
        self,
        timeframe: Timeframe,
        count: int = 200,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> TradingCandlesResponse:
        return self._market_data.get_candles(timeframe, count=count)

    async def list_positions(self, quote: TickSnapshot | None) -> list[TradingPosition]:
        return []

    async def open_position(
        self, req: TradingOpenPositionRequest, quote: TickSnapshot, client_request_id: str
    ) -> TradingOperationAck:
        _refuse()

    async def close_position(
        self,
        position_id: str,
        volume: Decimal | None,
        quote: TickSnapshot | None,
        client_request_id: str,
    ) -> TradingOperationAck:
        _refuse()

    async def list_orders(self) -> list[TradingOrder]:
        return []

    async def place_order(
        self, req: TradingPlaceOrderRequest, quote: TickSnapshot, client_request_id: str
    ) -> TradingOperationAck:
        _refuse()

    async def modify_order(
        self, order_id: str, req: TradingModifyOrderRequest, client_request_id: str
    ) -> TradingOperationAck:
        _refuse()

    async def cancel_order(self, order_id: str, client_request_id: str) -> TradingOperationAck:
        _refuse()

    async def list_history(
        self, limit: int = 50, cursor: str | None = None, kind: str = "all"
    ) -> TradingHistoryResponse:
        return TradingHistoryResponse(mode="none", items=[], nextCursor=None)
