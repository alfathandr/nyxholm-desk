"""Shared AI invocation client for Autopilot and Live Chat (Gateway AI Bridge + Hermes fallback)."""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import NotRequired, TypedDict

import httpx

from app.config import Settings


class AIInvokeMeta(TypedDict):
    content: str
    providerLabel: str
    engineType: str
    modelName: str | None
    latencyMs: int
    usage: NotRequired[dict[str, int | None]]
    # Gateway router metadata (present when the bridge answered for a task role)
    role: NotRequired[str | None]
    routerModel: NotRequired[str | None]
    effort: NotRequired[str | None]
    fallbackUsed: NotRequired[bool]


# Gateway router task roles (apps/gateway/internal/tradingx/ai_router.go).
ROLE_FAST_SCANNER = "fast_scanner_and_guard"
ROLE_SESSION_GAMEPLAN = "session_gameplan_and_flip"
ROLE_DEEP_AUDIT = "deep_audit_and_reeval"
# Client-side HTTP timeout per role when the gateway router config is unavailable: the role's
# per-model timeout plus room for the gateway's fallback attempts.
ROLE_CLIENT_TIMEOUT_DEFAULTS: dict[str, float] = {
    ROLE_FAST_SCANNER: 60.0,
    ROLE_SESSION_GAMEPLAN: 120.0,
    ROLE_DEEP_AUDIT: 240.0,
}
LEGACY_CLIENT_TIMEOUT = 110.0
ROLE_TIMEOUT_MARGIN_SECONDS = 15.0
ROUTER_CONFIG_PATH = "/internal/trading/ai/router"
ROUTER_CONFIG_TTL_SECONDS = 300.0
_router_timeouts: dict[str, float] = {}
# Per-model ``timeoutSeconds`` and attempt count from the router config, per role.
_router_model_timeouts: dict[str, tuple[float, int]] = {}
_router_timeouts_fetched_at: float | None = None


AI_DISABLED = "Fitur AI tidak tersedia untuk akun ini."


class AIInvokeError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        engine: str | None = None,
        model: str | None = None,
        category: str = "provider_error",
        retry_after: str | None = None,
    ) -> None:
        super().__init__(message)
        self.engine = engine
        self.model = model
        self.category = category
        self.retry_after = retry_after

    @property
    def hold_state(self) -> bool:
        """Gateway reported every model of the role chain failed: hold, no new positions."""
        return self.category == "all_models_failed"

    def quota_reset(self, now: datetime) -> datetime | None:
        duration = re.search(
            r"\bresets? in\s+(?:(\d{1,6})h)?(?:(\d{1,6})m)?(?:(\d{1,6})s)?",
            str(self),
            re.IGNORECASE,
        )
        if duration and any(duration.groups()):
            hours, minutes, seconds = (int(part or 0) for part in duration.groups())
            return now + timedelta(hours=hours, minutes=minutes, seconds=seconds)
        if self.retry_after:
            try:
                if self.retry_after.isdecimal() and len(self.retry_after) <= 9:
                    return now + timedelta(seconds=int(self.retry_after))
                value = parsedate_to_datetime(self.retry_after)
                if value.tzinfo is not None:
                    return value
            except (ValueError, TypeError, OverflowError):
                pass
        return None


_QUOTA_MARKS = (
    "resource_exhausted", "quota reached", "quota exceeded", "insufficient_quota",
)


def is_quota_reply(content: str) -> bool:
    """A provider quota notice delivered as a normal reply: short, no JSON, explicit wording."""
    text = content.strip().lower()
    return len(text) < 600 and "{" not in text and any(m in text for m in _QUOTA_MARKS)


def _ai_http_error(
    response: httpx.Response, label: str, engine: str | None, model: str | None
) -> AIInvokeError:
    if response.status_code == 502 and response.headers.get("X-Trading-AI-Hold") == "1":
        detail_text = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                detail_text = str(body.get("detail") or body.get("error") or "")
        except ValueError:
            detail_text = response.text.strip()
        return AIInvokeError(
            f"{label}: semua model AI gagal ({detail_text[:500] or 'all_models_failed'})",
            engine=engine,
            model=model,
            category="all_models_failed",
        )
    detail = response.text.strip()[:1000]
    lowered = detail.lower()
    category = "provider_error"
    if any(mark in lowered for mark in _QUOTA_MARKS):
        category = "quota_exhausted"
    elif response.status_code == 429:
        category = "rate_limited"
    return AIInvokeError(
        f"{label} HTTP {response.status_code}: {detail}",
        engine=engine,
        model=model,
        category=category,
        retry_after=response.headers.get("Retry-After"),
    )


def _token_usage(raw: object) -> dict[str, int | None]:
    fields = {
        "input": ("prompt_tokens", "input_tokens"),
        "output": ("completion_tokens", "output_tokens"),
        "total": ("total_tokens",),
    }
    usage: dict[str, int | None] = dict.fromkeys(fields)
    if isinstance(raw, dict):
        for field, keys in fields.items():
            for key in keys:
                count = raw.get(key)
                if type(count) is int and 0 <= count < 2**53:
                    usage[field] = count
                    break
    input_count, output_count = usage["input"], usage["output"]
    if usage["total"] is None and input_count is not None and output_count is not None:
        usage["total"] = input_count + output_count
    return usage


def role_client_timeout(task_role: str | None) -> float:
    """HTTP timeout for a role: gateway router config (cached) or the built-in defaults."""
    if not task_role:
        return LEGACY_CLIENT_TIMEOUT
    if task_role in _router_timeouts:
        return _router_timeouts[task_role]
    return ROLE_CLIENT_TIMEOUT_DEFAULTS.get(task_role, LEGACY_CLIENT_TIMEOUT)


def set_router_timeouts(roles: dict[str, object]) -> dict[str, float]:
    """Derive client timeouts from a gateway router ``roles`` map and cache them.

    Each role's chain runs up to three models with ``timeoutSeconds`` each, so the client waits
    for every attempt plus a margin.
    """
    out: dict[str, float] = {}
    per_model: dict[str, tuple[float, int]] = {}
    for role, raw in roles.items():
        if not isinstance(raw, dict):
            continue
        per = raw.get("timeoutSeconds")
        if not isinstance(per, (int, float)) or isinstance(per, bool) or per <= 0:
            continue
        attempts = 1 + sum(
            1 for key in ("fallback1Model", "fallback2Model") if str(raw.get(key) or "").strip()
        )
        out[str(role)] = float(per) * attempts + ROLE_TIMEOUT_MARGIN_SECONDS
        per_model[str(role)] = (float(per), attempts)
    _router_timeouts.clear()
    _router_timeouts.update(out)
    _router_model_timeouts.clear()
    _router_model_timeouts.update(per_model)
    return dict(out)


def role_router_timeout(task_role: str | None) -> tuple[float, int] | None:
    """(router ``timeoutSeconds`` per model, attempts) for a role, or None when unknown."""
    if not task_role:
        return None
    return _router_model_timeouts.get(task_role)


def describe_role_timeout(task_role: str | None) -> str:
    """Indonesian text for an AI timeout that names both limits the way they are applied.

    The router gives each model ``timeoutSeconds``; the engine waits for every attempt plus a
    margin. With router 45 s and one model the engine waits 60 s, so the text says both.
    """
    client_s = role_client_timeout(task_role)
    router = role_router_timeout(task_role)
    if router is None:
        return f"{client_s:.0f} detik (batas tunggu engine)"
    per, attempts = router
    models = "1 model" if attempts == 1 else f"{attempts} model berantai"
    return (
        f"{client_s:.0f} detik (batas tunggu engine = router {per:.0f} detik per model x "
        f"{models} + margin {ROLE_TIMEOUT_MARGIN_SECONDS:.0f} detik)"
    )


async def refresh_router_timeouts(settings: Settings, *, force: bool = False) -> None:
    """Fetch the gateway router config once per TTL; keep defaults when it is unavailable."""
    global _router_timeouts_fetched_at
    now = time.monotonic()
    if not settings.gateway_ai_bridge_url or not settings.ai_enabled:
        return
    if (
        not force
        and _router_timeouts_fetched_at is not None
        and now - _router_timeouts_fetched_at < ROUTER_CONFIG_TTL_SECONDS
    ):
        return
    _router_timeouts_fetched_at = now
    try:
        client = _get_shared_client(
            kind="bridge", proxy=None, timeout=LEGACY_CLIENT_TIMEOUT, trust_env=False
        )
        url = f"{settings.gateway_ai_bridge_url}{ROUTER_CONFIG_PATH}"
        resp = await client.get(url, timeout=5.0)
        if resp.status_code != 200:
            return
        data = resp.json()
    except (httpx.HTTPError, ValueError):
        return
    roles = data.get("roles") if isinstance(data, dict) else None
    if isinstance(roles, dict):
        set_router_timeouts(roles)


_SHARED_CLIENTS: dict[tuple[str, str], httpx.AsyncClient] = {}


def _get_shared_client(
    *,
    kind: str,
    proxy: str | None,
    timeout: float,
    trust_env: bool,
) -> httpx.AsyncClient:
    key = (kind, proxy or "")
    existing = _SHARED_CLIENTS.get(key)
    if existing is not None and not existing.is_closed:
        return existing
    client = httpx.AsyncClient(
        timeout=timeout,
        trust_env=trust_env,
        proxy=proxy,
        limits=httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=60.0),
    )
    _SHARED_CLIENTS[key] = client
    return client


async def invoke_ai_detailed(
    settings: Settings,
    system_prompt: str,
    user_payload: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    temperature: float = 0.2,
    task_role: str | None = None,
) -> AIInvokeMeta:
    """Call Gateway AI Bridge or direct Hermes endpoint and return structured metadata.

    ``task_role`` selects a Gateway router role (e.g. ``backtrade_replay_agent``); the direct
    Hermes fallback ignores it. The HTTP timeout follows the role (``role_client_timeout``).
    A 502 with ``X-Trading-AI-Hold: 1`` raises ``AIInvokeError`` with category
    ``all_models_failed`` (``hold_state``): the caller must hold and open nothing new.
    """
    if not settings.ai_enabled:
        raise AIInvokeError(AI_DISABLED, category="ai_disabled")
    started = time.monotonic()
    if settings.gateway_ai_bridge_url:
        payload = {"systemPrompt": system_prompt, "userPayload": user_payload}
        if task_role:
            payload["taskRole"] = task_role
        url = f"{settings.gateway_ai_bridge_url}/internal/trading/ai/advise"
        if task_role and transport is None:
            await refresh_router_timeouts(settings)
        timeout = role_client_timeout(task_role)
        try:
            if transport is not None:
                async with httpx.AsyncClient(
                    timeout=timeout, trust_env=False, transport=transport
                ) as client:
                    resp = await client.post(
                        url, headers={"Content-Type": "application/json"}, json=payload
                    )
            else:
                client = _get_shared_client(
                    kind="bridge", proxy=None, timeout=LEGACY_CLIENT_TIMEOUT, trust_env=False
                )
                resp = await client.post(
                    url,
                    headers={"Content-Type": "application/json"},
                    json=payload,
                    timeout=timeout,
                )
        except httpx.TimeoutException as exc:
            raise AIInvokeError(
                f"AI Bridge timeout ({type(exc).__name__})",
                engine=None,
                model=None,
                category="timeout",
            ) from exc
        if resp.status_code == 200:
            data = resp.json()
            measured_ms = max(0, int(round((time.monotonic() - started) * 1000)))
            raw_latency = data.get("latencyMs")
            latency_ms = (
                max(0, int(raw_latency))
                if isinstance(raw_latency, (int, float)) and not isinstance(raw_latency, bool)
                else measured_ms
            )
            raw_mode = str(data.get("mode") or "").strip().lower()
            engine_type = str(data.get("engineType") or raw_mode or "ai-bridge").strip().lower()
            provider = str(data.get("providerLabel") or raw_mode or "ai-bridge")
            raw_model = data.get("modelName")
            model_name = str(raw_model).strip() if raw_model is not None else ""
            content = str(data.get("content") or "").strip()

            def _opt_text(key: str) -> str | None:
                raw = data.get(key)
                text = str(raw).strip() if raw is not None else ""
                return text or None

            return AIInvokeMeta(
                content=content,
                providerLabel=provider,
                engineType=engine_type,
                modelName=model_name or None,
                latencyMs=latency_ms,
                usage=_token_usage(data.get("usage")),
                role=_opt_text("role") or task_role,
                routerModel=_opt_text("routerModel"),
                effort=_opt_text("effort"),
                fallbackUsed=bool(data.get("fallbackUsed", False)),
            )
        if resp.status_code != 204:
            raise _ai_http_error(
                resp,
                "AI Bridge",
                resp.headers.get("X-Trading-AI-Engine"),
                resp.headers.get("X-Trading-AI-Model") or None,
            )

    if settings.hermes_base_url:
        url = f"{settings.hermes_base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if settings.hermes_api_key:
            headers["Authorization"] = f"Bearer {settings.hermes_api_key}"
        proxy = settings.egress_proxy_url or None
        body = {
            "model": settings.hermes_model,
            "stream": False,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_payload},
            ],
        }
        try:
            if transport is not None:
                async with httpx.AsyncClient(
                    timeout=60.0, proxy=proxy, transport=transport
                ) as client:
                    resp = await client.post(url, headers=headers, json=body)
            else:
                client = _get_shared_client(
                    kind="hermes", proxy=proxy, timeout=60.0, trust_env=True
                )
                resp = await client.post(url, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            raise AIInvokeError(
                f"Hermes timeout ({type(exc).__name__})",
                engine="hermes",
                model=settings.hermes_model or None,
                category="timeout",
            ) from exc
        if not resp.is_success:
            raise _ai_http_error(resp, "Hermes", "hermes", settings.hermes_model or None)
        data = resp.json()
        latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        actual_model = str(data.get("model") or settings.hermes_model or "").strip()
        content = str(data["choices"][0]["message"]["content"]).strip()
        return AIInvokeMeta(
            content=content,
            providerLabel=f"hermes:{actual_model or settings.hermes_model}",
            engineType="hermes",
            modelName=actual_model or None,
            latencyMs=latency_ms,
            usage=_token_usage(data.get("usage")),
        )

    raise RuntimeError(
        "AI Engine belum dikonfigurasi. Pilih Profil Hermes (dengan modul Trading aktif) "
        "atau Mode CLI di sidebar kanan."
    )


async def invoke_ai(
    settings: Settings,
    system_prompt: str,
    user_payload: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    temperature: float = 0.2,
) -> tuple[str, str]:
    """Call Gateway AI Bridge first, falling back to direct Hermes OpenAI-compatible endpoint."""
    res = await invoke_ai_detailed(
        settings,
        system_prompt,
        user_payload,
        transport=transport,
        temperature=temperature,
    )
    return res["providerLabel"], res["content"]
