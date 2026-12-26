"""Who may call this engine, and what an engine without AI refuses.

The engines of all users share one container and one internal network, so a port alone proves
nothing. Only the gateway holds the token of this engine; it derives the token from the user it
serves.
"""

from __future__ import annotations

import hmac
import json
import re

from starlette.types import ASGIApp, Receive, Scope, Send

_AI_ROUTES = re.compile(r"^/v1/trading/(autopilot|chat|python-bots/[^/]+/ai-autopilot)(/|$)")


class AccessMiddleware:
    def __init__(self, app: ASGIApp, *, token: str, ai_enabled: bool) -> None:
        self._app = app
        self._expected = f"Bearer {token}".encode() if token else b""
        self._ai_enabled = ai_enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            path = scope["path"]
            if path != "/healthz" and not self._known(scope):
                await _refuse(scope, send, 401, "unauthenticated", "Engine token required")
                return
            if not self._ai_enabled and _AI_ROUTES.match(path):
                await _refuse(scope, send, 403, "ai_disabled", "This engine has no AI")
                return
        await self._app(scope, receive, send)

    def _known(self, scope: Scope) -> bool:
        if not self._expected:
            return True  # development and tests; create_app requires a token in production
        given = dict(scope["headers"]).get(b"authorization", b"")
        return hmac.compare_digest(given, self._expected)


async def _refuse(scope: Scope, send: Send, status: int, code: str, title: str) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008, "reason": code})
        return
    body = json.dumps({"type": "about:blank", "title": title, "status": status, "code": code})
    headers = [(b"content-type", b"application/problem+json"), (b"cache-control", b"no-store")]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body.encode()})
