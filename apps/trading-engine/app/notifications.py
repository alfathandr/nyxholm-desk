"""Fire-and-forget WhatsApp trade notification emitter (via Gateway internal bridge)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import httpx

from app.config import Settings
from app.domain import utc_now
from app.ledger.pairing import enrich_close_event
from app.mcp.schemas import REDACTED, is_secret_key, scrub_text

logger = logging.getLogger("nyxholm.trading.notifications")

SEVERITIES: frozenset[str] = frozenset({"info", "warning", "critical"})
CATEGORY_EXECUTION = "execution"
CATEGORY_RATCHET = "ratchet"
CATEGORY_AUDIT_COOLDOWN = "audit_cooldown"
CATEGORY_SYSTEM_HEALTH = "system_health"
CATEGORY_DAILY_REPORT = "daily_report"
CATEGORIES: frozenset[str] = frozenset(
    {
        CATEGORY_EXECUTION,
        CATEGORY_RATCHET,
        CATEGORY_AUDIT_COOLDOWN,
        CATEGORY_SYSTEM_HEALTH,
        CATEGORY_DAILY_REPORT,
    }
)
# Default (category, severity) per event name; mirrors tradingx.EventCategory in the gateway.
# Execution events default to "warning" so the WhatsApp path keeps sending them (the gateway
# drops "info" outside daily reports unless the owner enabled info delivery).
EVENT_DEFAULTS: dict[str, tuple[str, str]] = {
    "position_opened": (CATEGORY_EXECUTION, "warning"),
    "position_closed": (CATEGORY_EXECUTION, "warning"),
    "position_partial": (CATEGORY_EXECUTION, "warning"),
    "position_partially_closed": (CATEGORY_EXECUTION, "warning"),
    "autopilot_schedule": (CATEGORY_EXECUTION, "warning"),
    "sltp_modified": (CATEGORY_RATCHET, "warning"),
    "ratchet": (CATEGORY_RATCHET, "info"),
    "feed_stale": (CATEGORY_SYSTEM_HEALTH, "critical"),
    "order_rejected": (CATEGORY_SYSTEM_HEALTH, "warning"),
    "requote": (CATEGORY_SYSTEM_HEALTH, "warning"),
    "llm_timeout": (CATEGORY_SYSTEM_HEALTH, "warning"),
    "router_fallback": (CATEGORY_SYSTEM_HEALTH, "warning"),
    "llm_all_failed": (CATEGORY_SYSTEM_HEALTH, "critical"),
    "bucket_low": (CATEGORY_SYSTEM_HEALTH, "warning"),
    "daily_journal": (CATEGORY_DAILY_REPORT, "info"),
}
_PREFIX_DEFAULTS: tuple[tuple[str, tuple[str, str]], ...] = (
    ("ratchet_", (CATEGORY_RATCHET, "warning")),
    ("audit", (CATEGORY_AUDIT_COOLDOWN, "warning")),
    ("cooldown", (CATEGORY_AUDIT_COOLDOWN, "warning")),
    ("reevaluation", (CATEGORY_AUDIT_COOLDOWN, "info")),
)


def event_defaults(event: str | None) -> tuple[str | None, str]:
    """(category, severity) for an engine event name; unknown events are ``warning``."""
    name = (event or "").strip().lower()
    if name in EVENT_DEFAULTS:
        return EVENT_DEFAULTS[name]
    for prefix, found in _PREFIX_DEFAULTS:
        if name.startswith(prefix):
            return found
    return None, "warning"


def normalize_event_payload(
    payload: dict[str, Any], account_id: str | None = None
) -> dict[str, Any]:
    """Fill ``category``, ``severity`` (info|warning|critical) and ``accountId``.

    Explicit valid values from the caller win; invalid ones fall back to the event default.
    ``accountId`` is the gateway account id; it is left out when unknown (the gateway then
    uses the active account).
    """
    body = dict(payload)
    category, severity = event_defaults(str(body.get("event") or ""))
    cur_cat = str(body.get("category") or "").strip().lower()
    if cur_cat in CATEGORIES:
        body["category"] = cur_cat
    elif category is not None:
        body["category"] = category
    else:
        body.pop("category", None)
    cur_sev = str(body.get("severity") or "").strip().lower()
    body["severity"] = cur_sev if cur_sev in SEVERITIES else severity
    acct = str(body.get("accountId") or "").strip() or (account_id or "").strip()
    if acct:
        body["accountId"] = acct
    else:
        body.pop("accountId", None)
    return body


# Free-text fields of an event that may quote broker errors, AI text or user input.
FREE_TEXT_KEYS: frozenset[str] = frozenset(
    {"reason", "message", "summary", "detail", "note", "title", "error", "analysis", "text"}
)


def scrub_event_payload(value: Any, secrets: tuple[str, ...], key: str = "") -> Any:
    """Mask secrets before an event leaves the engine (WhatsApp, desk_events, logs).

    Secret-named keys are replaced, known secret literals are removed from every string and
    free-text fields also lose phone numbers, MCP tokens, Bearer values and JWTs. Ids, prices
    and timestamps in structured fields are left untouched.
    """
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if is_secret_key(ks) and v not in (None, "", [], {}):
                out[ks] = REDACTED
            else:
                out[ks] = scrub_event_payload(v, secrets, ks)
        return out
    if isinstance(value, list):
        return [scrub_event_payload(v, secrets, key) for v in value]
    if isinstance(value, str):
        if key in FREE_TEXT_KEYS:
            return scrub_text(value, secrets)
        text = value
        for lit in secrets:
            if lit and len(lit) >= 4 and lit in text:
                text = text.replace(lit, REDACTED)
        return text
    return value


def daily_journal_event(
    *,
    wib_date: str,
    summary: str,
    instrument: str | None = None,
    mode: str | None = None,
    net_pnl: str | None = None,
    currency: str | None = None,
) -> dict[str, Any]:
    """Payload for the ``daily_journal`` desk event (Jurnal Riset Harian, 23:55 WIB).

    The research journal service calls ``TradeNotifier.emit(daily_journal_event(...))`` after
    it stores the day's journal; ``summary`` is its short Indonesian summary.
    """
    body: dict[str, Any] = {
        "event": "daily_journal",
        "category": CATEGORY_DAILY_REPORT,
        "severity": "info",
        "reason": f"Jurnal riset {wib_date} WIB: {summary}".strip(),
        "instrument": instrument or "",
        "mode": mode or "",
    }
    if net_pnl is not None:
        body["netPnl"] = net_pnl
    if currency:
        body["currency"] = currency
    return body


class TradeNotifier:
    """Emits position open/close events to Gateway /internal/trading/notifications/event."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_delays: tuple[float, ...] = (1.5, 4.0),
        timeout: float = 35.0,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._retry_delays = retry_delays
        self._timeout = timeout
        self._tasks: set[asyncio.Task[None]] = set()
        self._send_lock = asyncio.Lock()
        self._in_flight_keys: set[str] = set()
        self._delivered_keys: list[str] = []
        self._delivered_set: set[str] = set()
        # Returns the gateway account id of the active account (set by the runtime).
        self.account_id_fn: Callable[[], str | None] | None = None
        # Returns extra secret literals (active account credentials), set by the runtime.
        self.secrets_fn: Callable[[], tuple[str, ...]] | None = None
        # Returns botId / botName / positionOrigin (and fixes for them) for a payload; set by
        # the runtime so every event names the bot that owns the position or acted.
        self.bot_fields_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    def _secrets(self) -> tuple[str, ...]:
        s = self._settings
        vals = [s.exness_api_key, s.exness_api_secret, s.hermes_api_key]
        fn = self.secrets_fn
        if fn is not None:
            try:
                vals.extend(fn())
            except Exception as exc:  # never block a notification on the secret lookup
                logger.debug("Notification secret list unavailable: %s", exc)
        return tuple(v for v in vals if v)

    def _account_id(self) -> str | None:
        fn = self.account_id_fn
        if fn is None:
            return None
        try:
            return fn()
        except Exception as exc:  # never block a notification on the account lookup
            logger.debug("Notification account id unavailable: %s", exc)
            return None

    def is_delivered_or_pending(self, key: str | None) -> bool:
        """Return True if a notification with key is currently in flight or was delivered."""
        if not key:
            return False
        return key in self._delivered_set or key in self._in_flight_keys

    def _mark_delivered(self, key: str | None) -> None:
        if not key or key in self._delivered_set:
            return
        self._delivered_set.add(key)
        self._delivered_keys.append(key)
        if len(self._delivered_keys) > 256:
            old = self._delivered_keys.pop(0)
            self._delivered_set.discard(old)

    def emit(self, payload: dict[str, Any], *, dedupe_key: str | None = None) -> None:
        """Schedule a non-blocking notification dispatch. Never raises."""
        if not self._settings.gateway_ai_bridge_url:
            return
        if self.is_delivered_or_pending(dedupe_key):
            return
        if dedupe_key:
            self._in_flight_keys.add(dedupe_key)
        body = dict(payload)
        fn = self.bot_fields_fn
        if fn is not None:
            try:
                body.update(fn(body))
            except Exception as exc:  # never block a notification on the bot lookup
                logger.debug("Notification bot fields unavailable: %s", exc)
        # position_closed: add canonical direction (opening side) and exitReason for the gateway
        body = normalize_event_payload(enrich_close_event(body), self._account_id())
        body = scrub_event_payload(body, self._secrets())
        body.setdefault("timestamp", utc_now().isoformat())
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            if dedupe_key:
                self._in_flight_keys.discard(dedupe_key)
            return
        task = loop.create_task(self._send(body, dedupe_key=dedupe_key))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, payload: dict[str, Any], *, dedupe_key: str | None = None) -> None:
        url = f"{self._settings.gateway_ai_bridge_url}/internal/trading/notifications/event"
        total_attempts = 1 + len(self._retry_delays)
        delivered = False
        try:
            for attempt in range(total_attempts):
                retryable = False
                try:
                    async with self._send_lock:
                        async with httpx.AsyncClient(
                            timeout=self._timeout,
                            trust_env=False,
                            transport=self._transport,
                        ) as client:
                            resp = await client.post(
                                url,
                                headers={"Content-Type": "application/json"},
                                json=payload,
                            )
                    if resp.status_code == 204:
                        delivered = True
                        break
                    if resp.status_code == 200:
                        data: Any = None
                        try:
                            data = resp.json()
                        except Exception:
                            data = None
                        if isinstance(data, dict):
                            sent_cnt = int(data.get("sentCount") or 0)
                            failed_cnt = int(data.get("failedCount") or 0)
                            if failed_cnt > 0 and sent_cnt == 0:
                                retryable = True
                                logger.warning(
                                    "Trade WhatsApp notification failed for all %d "
                                    "recipient(s) (attempt %d/%d): %s",
                                    failed_cnt,
                                    attempt + 1,
                                    total_attempts,
                                    data.get("detail") or resp.text[:200],
                                )
                            else:
                                if failed_cnt > 0:
                                    logger.warning(
                                        "Trade WhatsApp notification partially failed "
                                        "(%d sent, %d failed): %s",
                                        sent_cnt,
                                        failed_cnt,
                                        data.get("detail") or resp.text[:200],
                                    )
                                delivered = True
                                break
                        else:
                            delivered = True
                            break
                    elif resp.status_code in (408, 429) or resp.status_code >= 500:
                        retryable = True
                        logger.warning(
                            "Trade WhatsApp notification returned HTTP %d (attempt %d/%d): %s",
                            resp.status_code,
                            attempt + 1,
                            total_attempts,
                            resp.text[:200],
                        )
                    else:
                        logger.warning(
                            "Trade WhatsApp notification rejected with HTTP %d: %s",
                            resp.status_code,
                            resp.text[:200],
                        )
                        break
                except Exception as exc:
                    retryable = True
                    logger.warning(
                        "Trade WhatsApp notification dispatch failed (attempt %d/%d): %s",
                        attempt + 1,
                        total_attempts,
                        exc,
                    )

                if retryable and attempt < len(self._retry_delays):
                    delay = self._retry_delays[attempt]
                    if delay > 0:
                        await asyncio.sleep(delay)
        finally:
            if dedupe_key:
                self._in_flight_keys.discard(dedupe_key)
                if delivered:
                    self._mark_delivered(dedupe_key)

    async def drain(self) -> None:
        """Await any in-flight notification tasks (used on shutdown and in tests)."""
        while self._tasks:
            pending = list(self._tasks)
            await asyncio.gather(*pending, return_exceptions=True)
