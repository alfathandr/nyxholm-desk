"""Hash-chained append-only governance audit ledger (Vibe-Trading pattern).

Every compliance/trading event embeds ``seq`` (1-based), ``prev_record_hash``
(or GENESIS_PREV_HASH for seq=1), and ``record_hash`` = SHA-256 over canonical JSON
of {seq, prev_record_hash, event_type, timestamp, payload}. Any retrospective edit,
deletion, or reordering breaks hash propagation and is detected by verify_chain().
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GENESIS_PREV_HASH = "sha256:genesis"


class LedgerCorruptionError(RuntimeError):
    """Raised when hash-chain verification fails; refuses to extend a broken chain."""


@dataclass(frozen=True, slots=True)
class AuditRecord:
    seq: int
    event_type: str
    timestamp: str
    payload: dict[str, Any]
    prev_record_hash: str
    record_hash: str


@dataclass(frozen=True, slots=True)
class ChainVerificationResult:
    valid: bool
    checked_count: int
    broken_seq: int | None = None
    reason: str | None = None


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def compute_record_hash(
    *,
    seq: int,
    prev_record_hash: str,
    event_type: str,
    timestamp: str,
    payload: Mapping[str, Any],
) -> str:
    body = canonical_json(
        {
            "seq": seq,
            "prev_record_hash": prev_record_hash,
            "event_type": event_type,
            "timestamp": timestamp,
            "payload": dict(payload),
        }
    )
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def verify_records(records: Sequence[AuditRecord]) -> ChainVerificationResult:
    """Verify full hash-chain continuity across an ordered sequence of AuditRecords."""
    expected_prev = GENESIS_PREV_HASH
    for idx, rec in enumerate(records, start=1):
        if rec.seq != idx:
            return ChainVerificationResult(
                valid=False,
                checked_count=idx - 1,
                broken_seq=rec.seq,
                reason=f"sequence_gap: expected seq={idx}, got {rec.seq}",
            )
        if rec.prev_record_hash != expected_prev:
            return ChainVerificationResult(
                valid=False,
                checked_count=idx - 1,
                broken_seq=rec.seq,
                reason=(
                    f"prev_hash_mismatch at seq={rec.seq}: "
                    f"expected {expected_prev}, got {rec.prev_record_hash}"
                ),
            )
        expected_hash = compute_record_hash(
            seq=rec.seq,
            prev_record_hash=rec.prev_record_hash,
            event_type=rec.event_type,
            timestamp=rec.timestamp,
            payload=rec.payload,
        )
        if rec.record_hash != expected_hash:
            return ChainVerificationResult(
                valid=False,
                checked_count=idx - 1,
                broken_seq=rec.seq,
                reason=f"record_hash_mismatch at seq={rec.seq}",
            )
        expected_prev = rec.record_hash
    return ChainVerificationResult(valid=True, checked_count=len(records))


def append_jsonl_record(path: Path, record: AuditRecord) -> None:
    """Mirror an audit record to an fsynced append-only JSONL file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (
        canonical_json(
            {
                "seq": record.seq,
                "event_type": record.event_type,
                "timestamp": record.timestamp,
                "payload": record.payload,
                "prev_record_hash": record.prev_record_hash,
                "record_hash": record.record_hash,
            }
        )
        + "\n"
    )
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
