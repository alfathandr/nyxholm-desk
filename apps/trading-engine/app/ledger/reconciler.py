"""Broker startup reconciler.

Adopts the Vibe-Trading reconciliation invariants.
Broker startup Reconciliation compares recorded `pending_actions` and local positions
against Exness snapshot truth, classifying deltas into MATCHED, ORPHAN_ORDER,
UNKNOWN_FILL, and MID_ORDER_AMBIGUOUS, halting automatically on real-money ambiguity
(enforcing the no-retry rule).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class DeltaKind(StrEnum):
    MATCHED = "matched"
    UNKNOWN_FILL = "unknown_fill"
    ORPHAN_ORDER = "orphan_order"
    MID_ORDER_AMBIGUOUS = "mid_order_ambiguous"


_HALTING_KINDS = frozenset({DeltaKind.UNKNOWN_FILL, DeltaKind.MID_ORDER_AMBIGUOUS})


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
