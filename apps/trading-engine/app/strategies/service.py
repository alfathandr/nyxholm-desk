"""Glue between the live runtime and the strategy layers (vars + stored documents)."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import TYPE_CHECKING

from app.domain import parse_decimal
from app.instruments import get_instrument_profile, normalize_instrument
from app.schemas.trading import TradingAccount
from app.strategies.assembly import (
    AssembledPrompt,
    assemble_strategy_prompt,
    session_playbook_from_runtime,
)
from app.strategies.runtime_vars import RuntimeVars, build_runtime_vars

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

logger = logging.getLogger(__name__)


def _live_commission_roundtrip_usd(rt: TradingRuntime, mode: str) -> Decimal | None:
    """Commission the engine actually charges: the demo profile in demo mode.

    The Exness REST spec exposes no per-lot commission, so real mode returns ``None`` and the
    caller falls back to ``commission_fallback.json``.
    """
    if mode != "demo_sim":
        return None
    try:
        side = parse_decimal(rt.store.get_demo_profile().commission_per_lot_side)
    except (ValueError, KeyError, TypeError):
        return None
    return side * Decimal("2") if side >= 0 else None


async def build_live_runtime_vars(
    rt: TradingRuntime,
    *,
    instrument: str | None = None,
    account: TradingAccount | None = None,
    allow_pending_config: bool | None = None,
) -> RuntimeVars:
    adapter = rt.active_adapter()
    active = normalize_instrument(rt.market_data.instrument)
    canon = normalize_instrument(instrument) if instrument else active
    quote = rt.market_data.latest_tick if canon == active else None
    if account is None:
        account = await adapter.get_account(rt.market_data.latest_tick)
    limits = rt.store.get_risk_limits(instrument=canon)
    profile = get_instrument_profile(canon)
    if canon == active:
        spec = rt._guard_spec(adapter.mode, account.contract_size)  # noqa: SLF001
        broker_symbol = spec.instrument if adapter.mode == "real" else canon
        contract_size: Decimal | None = spec.contract_size
        volume_min: Decimal | None = spec.volume_min
        volume_step: Decimal | None = spec.volume_step
        digits: int | None = quote.point_digits if quote is not None else spec.point_digits
    else:
        broker_symbol = canon
        contract_size = profile.effective_contract_size(account.account_type)
        volume_min = profile.volume_min
        volume_step = profile.volume_step
        digits = profile.point_digits
    if allow_pending_config is None:
        allow_pending_config = rt.store.get_autopilot_config().allow_pending_orders
    rate: Decimal | None = None
    if account.account_units_per_usd:
        try:
            rate = parse_decimal(account.account_units_per_usd)
        except ValueError:
            rate = None
    return build_runtime_vars(
        instrument=canon,
        limits=limits,
        broker_symbol=broker_symbol,
        account_type=account.account_type,
        currency=account.currency,
        account_units_per_usd=rate,
        contract_size=contract_size,
        volume_min=volume_min,
        volume_step=volume_step,
        point_digits=digits,
        live_spread=quote.spread_price if quote is not None else None,
        live_commission_roundtrip_usd=_live_commission_roundtrip_usd(rt, adapter.mode),
        allow_pending_config=allow_pending_config,
    )


def compile_strategy_prompt(
    rt: TradingRuntime,
    rv: RuntimeVars,
    *,
    profile_key: str | None = None,
    session_playbook: str | None = None,
) -> AssembledPrompt:
    """Assemble the four layers from the active stored documents (read-only)."""
    key = profile_key or rv.profile_key
    general = profile_doc = None
    store = getattr(rt, "strategies", None)
    if store is not None:
        try:
            general = store.get_active("general")
            profile_doc = store.get_active("profile", key)
        except Exception as exc:  # documents are advisory; guard still enforces limits
            logger.warning("Strategy documents unavailable, using Layer 3 only: %s", exc)
    if session_playbook is None:
        session_playbook = session_playbook_from_runtime(rt)
    return assemble_strategy_prompt(
        rv,
        general_markdown=general.markdown if general is not None else None,
        profile_markdown=profile_doc.markdown if profile_doc is not None else None,
        session_playbook=session_playbook,
        general_version=general.version if general is not None else None,
        profile_version=profile_doc.version if profile_doc is not None else None,
    )
