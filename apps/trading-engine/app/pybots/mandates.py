"""Tuning mandates (spec B3): the owner explicitly lets the agent change named parameters of named
bots within bounds, at a limited pace, until an expiry date.

Default state is OFF: with no mandate and ``requireMandateForAgent=false`` the agent behaves as
before. A change that names a ``mandateId`` is always enforced. With the policy switched on, every
agent-originated change (``viaAgent``, set by the gateway for Hermes calls) needs a valid mandate.

Mandates are created, extended, resumed and revoked by the owner only (the gateway refuses these
calls when they arrive through Hermes). The agent may read them and may pause them (safe action).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.pybots.config import BOT_IDS
from app.pybots.insights import parse_ts, utc_iso, wib_iso

if TYPE_CHECKING:
    from app.pybots.orchestrator import PyBotsEngine

# Hard rules and lifecycle: never tunable by a mandate.
FORBIDDEN_PATHS = (
    "risk.requireSL",
    "filters.allowPendingOrders",
    "risk.enableDailyLossHalt",
    "risk.dailyHaltAppliesToExecutionModes",
    "enabled",
    "executionMode",
    "botId",
)
MAX_DURATION_DAYS = 30
POLICY_KEY = "tuning_policy"


class MandateParam(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(..., min_length=3, max_length=80, description="mis. strategy.maxAdx")
    min: float | None = None
    max: float | None = None
    allowed: list[str | int | float | bool] | None = Field(
        None, description="Daftar nilai yang boleh (untuk enum/boolean)."
    )
    allowEmpty: bool = Field(
        False, description="Daftar kosong boleh. Tanpa ini, mengosongkan daftar ditolak."
    )

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        if any(v == f or v.startswith(f + ".") for f in FORBIDDEN_PATHS):
            raise ValueError(f"{v} dilindungi aturan keras dan tidak boleh disetel mandat")
        return v


class MandateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    botIds: list[str] = Field(..., min_length=1, max_length=3)
    parameters: list[MandateParam] = Field(..., min_length=1, max_length=40)
    maxChangesPerDay: int = Field(3, ge=1, le=50)
    minIntervalSeconds: int = Field(3600, ge=0, le=7 * 86400)
    minTradesSinceLastChange: int = Field(0, ge=0, le=1000, description="syarat pemicu")
    stopIfNetPnlBelowUsd: float | None = Field(
        None, le=0, description="syarat berhenti: mandat dijeda bila net PnL sejak mulai <= ini"
    )
    stopAfterChanges: int | None = Field(None, ge=1, le=500)
    expiresAt: str = Field(..., description="ISO-8601, maksimal 30 hari dari sekarang")
    note: str = Field("", max_length=500)
    approvedBy: str = Field("owner", min_length=1, max_length=40)

    @field_validator("botIds")
    @classmethod
    def _bots(cls, v: list[str]) -> list[str]:
        bad = [b for b in v if b not in BOT_IDS]
        if bad:
            raise ValueError(f"botId tidak dikenal: {bad}")
        return list(dict.fromkeys(v))


class MandatePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requireMandateForAgent: bool = False
    updatedBy: str = Field("owner", min_length=1, max_length=40)


Status = Literal["active", "paused", "revoked", "expired"]


def _effective_status(m: dict[str, Any]) -> str:
    if m["status"] in ("revoked", "paused"):
        return m["status"]
    exp = parse_ts(m.get("expiresAt"))
    if exp is not None and exp <= datetime.now(UTC):
        return "expired"
    return "active"


def _view(m: dict[str, Any], usage: dict[str, Any] | None = None) -> dict[str, Any]:
    out = dict(m)
    out["status"] = _effective_status(m)
    out["storedStatus"] = m["status"]
    out["expiresAtWib"] = wib_iso(m.get("expiresAt"))
    out["createdAtWib"] = wib_iso(m.get("createdAt"))
    out["usage"] = usage or {}
    return out


class Mandates:
    """Registry plus enforcement; one instance per engine."""

    def __init__(self, eng: PyBotsEngine) -> None:
        self._eng = eng

    # -- policy -------------------------------------------------------------------------------

    def policy(self) -> dict[str, Any]:
        return {"requireMandateForAgent": False, **(self._eng.store.get_setting(POLICY_KEY) or {})}

    def set_policy(self, body: MandatePolicy) -> dict[str, Any]:
        self._eng.store.set_setting(
            POLICY_KEY,
            {"requireMandateForAgent": body.requireMandateForAgent, "updatedBy": body.updatedBy},
        )
        for b in BOT_IDS:
            self._eng.store.audit(
                b,
                "LIFECYCLE",
                f"kebijakan mandat: requireMandateForAgent={body.requireMandateForAgent} "
                f"oleh {body.updatedBy}",
            )
        return self.policy()

    # -- registry -----------------------------------------------------------------------------

    def _usage(self, m: dict[str, Any]) -> dict[str, Any]:
        rows = self._changes(m["id"])
        now = datetime.now(UTC)
        day = [r for r in rows if (parse_ts(r["createdAt"]) or now) > now - timedelta(hours=24)]
        last = rows[0]["createdAt"] if rows else None
        return {
            "changesTotal": len(rows),
            "changes24h": len(day),
            "lastChangeAt": last,
            "lastChangeAtWib": wib_iso(last),
        }

    def _changes(self, mandate_id: str) -> list[dict[str, Any]]:
        rows = self._eng.store.audit_rows(event_type="MANDATE_CHANGE", limit=1000)
        return [r for r in rows if (r.get("payload") or {}).get("mandateId") == mandate_id]

    def list(self) -> dict[str, Any]:
        items = [_view(m, self._usage(m)) for m in self._eng.store.mandates()]
        return {"policy": self.policy(), "items": items}

    def get(self, mandate_id: str) -> dict[str, Any]:
        return _view(self._find(mandate_id), self._usage(self._find(mandate_id)))

    def _find(self, mandate_id: str) -> dict[str, Any]:
        from app.pybots.orchestrator import LifecycleError

        for m in self._eng.store.mandates():
            if m["id"] == mandate_id:
                return m
        raise LifecycleError(404, "mandate_not_found", f"mandat tidak ada: {mandate_id}")

    def _save(self, m: dict[str, Any], status: str, by: str) -> dict[str, Any]:
        body = {
            k: v
            for k, v in m.items()
            if k not in ("id", "status", "approvedBy", "createdAt", "updatedAt", "storedStatus")
        }
        self._eng.store.save_mandate(m["id"], body, status, by)
        return self.get(m["id"])

    def create(self, body: MandateBody) -> dict[str, Any]:
        from app.pybots.orchestrator import LifecycleError

        exp = parse_ts(body.expiresAt)
        now = datetime.now(UTC)
        if exp is None or exp <= now:
            raise LifecycleError(422, "invalid_expiry", "expiresAt harus ISO-8601 di masa depan")
        if exp > now + timedelta(days=MAX_DURATION_DAYS):
            raise LifecycleError(422, "invalid_expiry", f"mandat maksimal {MAX_DURATION_DAYS} hari")
        for p in body.parameters:
            if p.min is not None and p.max is not None and p.min > p.max:
                raise LifecycleError(422, "invalid_bounds", f"{p.path}: min > max")
            if p.min is None and p.max is None and not p.allowed:
                raise LifecycleError(
                    422, "invalid_bounds", f"{p.path}: wajib punya min/max atau allowed"
                )
        mid = "mdt_" + uuid.uuid4().hex[:10]
        data = body.model_dump()
        data["expiresAt"] = exp.isoformat()
        data["startedAt"] = now.isoformat()
        self._eng.store.save_mandate(mid, data, "active", body.approvedBy)
        for b in body.botIds:
            self._eng.store.audit(
                b,
                "MANDATE_CREATED",
                f"mandat {mid} dibuat oleh {body.approvedBy}, berlaku sampai {exp.isoformat()}",
                payload={"mandateId": mid, "parameters": [p.path for p in body.parameters]},
            )
        return self.get(mid)

    def extend(self, mandate_id: str, expires_at: str, by: str) -> dict[str, Any]:
        from app.pybots.orchestrator import LifecycleError

        m = self._find(mandate_id)
        exp = parse_ts(expires_at)
        now = datetime.now(UTC)
        if exp is None or exp <= now or exp > now + timedelta(days=MAX_DURATION_DAYS):
            raise LifecycleError(
                422,
                "invalid_expiry",
                f"expiresAt harus di masa depan dan <= {MAX_DURATION_DAYS} hari",
            )
        m["expiresAt"] = exp.isoformat()
        out = self._save(m, "active" if m["status"] == "expired" else m["status"], by)
        self._audit(m, f"mandat {mandate_id} diperpanjang sampai {exp.isoformat()} oleh {by}")
        return out

    def set_status(self, mandate_id: str, status: str, by: str, reason: str = "") -> dict[str, Any]:
        m = self._find(mandate_id)
        out = self._save(m, status, by)
        self._audit(m, f"mandat {mandate_id} -> {status} oleh {by}: {reason}"[:300])
        return out

    def pause_all(self, by: str, reason: str = "") -> dict[str, Any]:
        paused = []
        for m in self._eng.store.mandates():
            if _effective_status(m) == "active":
                self._save(m, "paused", by)
                self._audit(m, f"mandat {m['id']} dijeda (pause-all) oleh {by}: {reason}"[:300])
                paused.append(m["id"])
        return {"paused": paused}

    def _audit(self, m: dict[str, Any], msg: str) -> None:
        for b in m.get("botIds", []):
            self._eng.store.audit(b, "MANDATE_EVENT", msg[:400], payload={"mandateId": m["id"]})

    # -- enforcement ----------------------------------------------------------------------------

    def gate(
        self,
        *,
        bot: str | None,
        diff: list[dict[str, Any]],
        mandate_id: str | None,
        via_agent: bool,
        path_prefix: str = "",
        raise_on_violation: bool = True,
    ) -> dict[str, Any] | None:
        """Check one agent change against the mandate. Returns an info dict, or None when the
        change is not governed (human caller, or agent without mandate while the policy is off)."""

        if not via_agent and not mandate_id:
            return None
        if not mandate_id:
            if self.policy()["requireMandateForAgent"]:
                self._deny(
                    bot,
                    "mandate_required",
                    ["kebijakan aktif: perubahan oleh agen wajib menyertakan mandateId"],
                    raise_on_violation,
                )
            return None
        violations: list[str] = []
        m = self._find(mandate_id)
        status = _effective_status(m)
        if status != "active":
            violations.append(f"mandat {mandate_id} berstatus {status}")
        if bot is not None and bot not in m["botIds"]:
            violations.append(f"mandat tidak mencakup bot {bot}")
        by_path = {p["path"]: p for p in m["parameters"]}
        for d in diff:
            path = f"{path_prefix}{d['path']}"
            rule = by_path.get(path) or next(
                (v for k, v in by_path.items() if path.startswith(k + ".")), None
            )
            if rule is None:
                violations.append(f"{path}: tidak termasuk parameter mandat")
                continue
            violations.extend(_check_value(path, d["to"], rule))
        if not violations and diff:
            violations.extend(self._pace_violations(m, bot))
        if violations:
            self._deny(bot, "mandate_violation", violations, raise_on_violation, mandate_id)
            return {"mandateId": mandate_id, "violations": violations}
        if not diff:
            return {"mandateId": mandate_id, "violations": []}
        return {"mandateId": mandate_id, "violations": []}

    def _deny(
        self,
        bot: str | None,
        code: str,
        violations: list[str],
        raise_on_violation: bool,
        mandate_id: str | None = None,
    ) -> None:
        from app.pybots.orchestrator import LifecycleError

        for b in [bot] if bot else list(BOT_IDS):
            self._eng.store.audit(
                b,
                "MANDATE_DENIED",
                f"{code}: " + "; ".join(violations)[:350],
                payload={"mandateId": mandate_id, "violations": violations},
            )
        if raise_on_violation:
            raise LifecycleError(403, code, "; ".join(violations))

    def _pace_violations(self, m: dict[str, Any], bot: str | None) -> list[str]:
        out: list[str] = []
        rows = self._changes(m["id"])
        now = datetime.now(UTC)
        day = [r for r in rows if (parse_ts(r["createdAt"]) or now) > now - timedelta(hours=24)]
        if len(day) >= int(m["maxChangesPerDay"]):
            out.append(f"batas {m['maxChangesPerDay']} perubahan/24 jam tercapai")
        if rows and int(m["minIntervalSeconds"]) > 0:
            last = parse_ts(rows[0]["createdAt"])
            if last is not None and (now - last).total_seconds() < int(m["minIntervalSeconds"]):
                out.append(f"jeda minimum {m['minIntervalSeconds']} detik belum terpenuhi")
        stop_after = m.get("stopAfterChanges")
        if stop_after and len(rows) >= int(stop_after):
            out.append(f"syarat berhenti: {stop_after} perubahan sudah dipakai")
        min_trades = int(m.get("minTradesSinceLastChange") or 0)
        if min_trades and bot is not None:
            since = rows[0]["createdAt"] if rows else m.get("startedAt")
            closed = self._eng.store.closed_positions(bot_id=bot, since=since, limit=5000)
            if len(closed) < min_trades:
                out.append(
                    f"butuh >= {min_trades} trade tertutup sejak perubahan terakhir ({len(closed)})"
                )
        floor = m.get("stopIfNetPnlBelowUsd")
        if floor is not None:
            net = 0.0
            for b in m["botIds"]:
                net += sum(
                    float(r["net_pnl_usd"] or 0)
                    for r in self._eng.store.closed_positions(
                        bot_id=b, since=m.get("startedAt"), limit=5000
                    )
                )
            if net <= float(floor):
                self.set_status(m["id"], "paused", "system", f"net PnL {net:.2f} <= {floor}")
                out.append(f"syarat berhenti: net PnL {net:.2f} <= {floor}; mandat dijeda")
        return out

    def record_change(
        self, mandate_id: str, bot: str | None, diff: list[dict[str, Any]], by: str
    ) -> None:
        for b in [bot] if bot else list(BOT_IDS):
            self._eng.store.audit(
                b,
                "MANDATE_CHANGE",
                f"perubahan {len(diff)} parameter oleh {by} di bawah mandat {mandate_id}",
                payload={"mandateId": mandate_id, "paths": [d["path"] for d in diff], "by": by},
            )


def _check_value(path: str, value: Any, rule: dict[str, Any]) -> list[str]:
    out: list[str] = []
    allowed = rule.get("allowed")
    values = value if isinstance(value, list) else [value]
    if allowed is not None and any(v not in allowed for v in values):
        out.append(f"{path}: nilai {value!r} di luar daftar yang diizinkan {allowed}")
    if value == [] and not rule.get("allowEmpty"):
        out.append(f"{path}: daftar kosong tidak diizinkan (allowEmpty)")
    if isinstance(value, bool):
        return out
    if isinstance(value, (int, float)):
        if rule.get("min") is not None and value < rule["min"]:
            out.append(f"{path}: {value} < batas bawah {rule['min']}")
        if rule.get("max") is not None and value > rule["max"]:
            out.append(f"{path}: {value} > batas atas {rule['max']}")
    elif (rule.get("min") is not None or rule.get("max") is not None) and allowed is None:
        out.append(f"{path}: nilai non-numerik tidak bisa dicek terhadap min/max")
    return out


__all__ = [
    "FORBIDDEN_PATHS",
    "MandateBody",
    "MandatePolicy",
    "Mandates",
    "utc_iso",
]
