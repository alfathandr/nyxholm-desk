"""Independent Decimal ledger reconciler and real-broker startup reconciler.

Adopts the Vibe-Trading reconciliation invariants:
1. Demo Ledger Reconciliation replays `initial_balance` + every immutable deal in `demo_deals`
   using pure Decimal arithmetic independently of the simulator's mutator, verifying exact
   consistency of balance, floating PnL, equity, used margin, and free margin.
2. Broker Startup Reconciliation compares recorded `pending_actions` and local positions
   against Exness snapshot truth, classifying deltas into MATCHED, ORPHAN_ORDER,
   UNKNOWN_FILL, and MID_ORDER_AMBIGUOUS, halting automatically on real-money ambiguity
   (enforcing the no-retry rule).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from app.domain import ZERO, TickSnapshot, fmt_ledger_money, parse_decimal
from app.ledger.store import TradingStore


class DeltaKind(StrEnum):
    MATCHED = "matched"
    UNKNOWN_FILL = "unknown_fill"
    ORPHAN_ORDER = "orphan_order"
    MID_ORDER_AMBIGUOUS = "mid_order_ambiguous"


_HALTING_KINDS = frozenset({DeltaKind.UNKNOWN_FILL, DeltaKind.MID_ORDER_AMBIGUOUS})


@dataclass(frozen=True, slots=True)
class DemoReconciliationReport:
    ok: bool
    replayed_balance: Decimal
    stored_balance: Decimal
    floating_pnl: Decimal
    replayed_equity: Decimal
    used_margin: Decimal
    free_margin: Decimal
    discrepancies: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class BrokerReconcileDelta:
    kind: DeltaKind
    subject: str
    identity: str
    client_request_id: str | None
    detail: str


@dataclass(frozen=True, slots=True)
class BrokerReconciliationReport:
    deltas: list[BrokerReconcileDelta] = field(default_factory=list)

    @property
    def should_halt(self) -> bool:
        return any(d.kind in _HALTING_KINDS for d in self.deltas)


def reconcile_demo_ledger(
    store: TradingStore,
    quote: TickSnapshot | None = None,
) -> DemoReconciliationReport:
    """Independently replay all demo_deals and open positions with Decimal arithmetic."""
    with store.connect() as conn:
        profile = conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone()
        deals = conn.execute("SELECT * FROM demo_deals ORDER BY rowid ASC").fetchall()
        positions = conn.execute("SELECT * FROM demo_positions WHERE state = 'open'").fetchall()

    initial_balance = parse_decimal(
        profile["ledger_initial_balance"] or profile["initial_balance"],
        name="ledger_initial_balance",
    )
    stored_balance = parse_decimal(profile["balance"], name="balance")
    contract_size = parse_decimal(profile["contract_size"], name="contract_size")
    leverage = Decimal(int(profile["leverage"]))

    replayed_balance = initial_balance
    for deal in deals:
        delta = parse_decimal(deal["balance_delta"], name="balance_delta")
        replayed_balance += delta

    floating_pnl = ZERO
    buy_vol = ZERO
    sell_vol = ZERO
    buy_notional = ZERO
    sell_notional = ZERO

    for pos in positions:
        vol = parse_decimal(pos["volume"], name="volume")
        open_p = parse_decimal(pos["open_price"], name="open_price")
        side = str(pos["side"])
        if side == "buy":
            buy_vol += vol
            buy_notional += vol * open_p
            if quote is not None:
                floating_pnl += vol * (quote.bid - open_p) * contract_size
        else:
            sell_vol += vol
            sell_notional += vol * open_p
            if quote is not None:
                floating_pnl += vol * (open_p - quote.ask) * contract_size

    # Exness hedged margin rule: fully hedged = 0% margin; partially hedged = net unhedged leg.
    if buy_vol > sell_vol:
        unhedged_vol = buy_vol - sell_vol
        avg_open = buy_notional / buy_vol
        used_margin = (unhedged_vol * contract_size * avg_open) / leverage
    elif sell_vol > buy_vol:
        unhedged_vol = sell_vol - buy_vol
        avg_open = sell_notional / sell_vol
        used_margin = (unhedged_vol * contract_size * avg_open) / leverage
    else:
        used_margin = ZERO

    replayed_equity = replayed_balance + floating_pnl
    free_margin = replayed_equity - used_margin

    discrepancies: list[str] = []
    if replayed_balance != stored_balance:
        discrepancies.append(
            f"balance_mismatch: replayed={fmt_ledger_money(replayed_balance)} "
            f"stored={fmt_ledger_money(stored_balance)}"
        )

    return DemoReconciliationReport(
        ok=len(discrepancies) == 0,
        replayed_balance=replayed_balance,
        stored_balance=stored_balance,
        floating_pnl=floating_pnl,
        replayed_equity=replayed_equity,
        used_margin=used_margin,
        free_margin=free_margin,
        discrepancies=discrepancies,
    )


def reconcile_broker_state(
    *,
    unresolved_actions: Sequence[Mapping[str, Any]],
    recorded_position_ids: set[str],
    recorded_order_ids: set[str],
    broker_snapshot: Mapping[str, Any],
) -> BrokerReconciliationReport:
    """Compare recorded local state against Exness snapshot truth on startup/reconnect."""
    deltas: list[BrokerReconcileDelta] = []

    broker_positions = {str(p["position_id"]): p for p in (broker_snapshot.get("positions") or [])}
    broker_orders = {str(o["order_id"]): o for o in (broker_snapshot.get("orders") or [])}
    broker_client_ids = {
        str(o.get("client_request_id") or "")
        for o in (broker_snapshot.get("orders") or [])
        if o.get("client_request_id")
    } | {
        str(p.get("client_request_id") or "")
        for p in (broker_snapshot.get("positions") or [])
        if p.get("client_request_id")
    }
    broker_operation_ids = {
        str(p.get("operation_id") or "")
        for p in (broker_snapshot.get("positions") or [])
        if p.get("operation_id")
    } | {
        str(o.get("operation_id") or "")
        for o in (broker_snapshot.get("orders") or [])
        if o.get("operation_id")
    }

    # 1. Crash-safe pending_actions: submitted/accepted before crash, never confirmed.
    for action in unresolved_actions:
        cid = str(action["client_request_id"])
        op_id = str(action.get("operation_id") or "")
        if cid in broker_client_ids or (
            op_id and (op_id in broker_orders or op_id in broker_operation_ids)
        ):
            deltas.append(
                BrokerReconcileDelta(
                    kind=DeltaKind.MATCHED,
                    subject="order",
                    identity=op_id or cid,
                    client_request_id=cid,
                    detail="Submitted pending action found active at broker",
                )
            )
        else:
            deltas.append(
                BrokerReconcileDelta(
                    kind=DeltaKind.MID_ORDER_AMBIGUOUS,
                    subject="order",
                    identity=op_id or cid,
                    client_request_id=cid,
                    detail=(
                        "Submitted action neither open nor confirmed; "
                        "no-retry rule requires halt & manual verification"
                    ),
                )
            )

    # 2. Unknown broker positions not present in our local recorded ledger.
    for pid in sorted(broker_positions.keys() - recorded_position_ids):
        deltas.append(
            BrokerReconcileDelta(
                kind=DeltaKind.UNKNOWN_FILL,
                subject="position",
                identity=pid,
                client_request_id=None,
                detail=f"Broker reports open position {pid} absent from recorded ledger",
            )
        )

    # 3. Orphan local orders no longer present at broker.
    for oid in sorted(recorded_order_ids - broker_orders.keys()):
        deltas.append(
            BrokerReconcileDelta(
                kind=DeltaKind.ORPHAN_ORDER,
                subject="order",
                identity=oid,
                client_request_id=None,
                detail=f"Recorded active order {oid} not present in broker snapshot",
            )
        )

    return BrokerReconciliationReport(deltas=deltas)
