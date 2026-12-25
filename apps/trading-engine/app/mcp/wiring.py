"""Wiring of the trading MCP router (``/mcp/trading``) into the FastAPI app.

The router is mounted when the app is built, but ``TradingRuntime`` is created in the lifespan
(``app.state.runtime``) and ``runtime.research`` only exists after ``ResearchWiring.install``.
``AppStateMcpProvider`` is a thin provider that resolves the live runtime per call and builds a
``RuntimeMcpProvider(rt, research=rt.research, backtest=rt.backtest.service)`` on demand. The
built provider is cached until the runtime or its research service changes.
"""

from __future__ import annotations

from typing import Any

from app.mcp.provider import McpToolError, RuntimeMcpProvider

ENGINE_NOT_READY = "Engine trading belum siap (runtime belum dibuat)."


class AppStateMcpProvider:
    """``TradingMcpProvider`` that reads ``app.state.runtime`` on every call."""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._cached: RuntimeMcpProvider | None = None
        self._cache_key: tuple[int, int, int] | None = None

    def _runtime(self) -> Any:
        rt = getattr(self._app.state, "runtime", None)
        if rt is None:
            raise McpToolError(ENGINE_NOT_READY)
        return rt

    def provider(self) -> RuntimeMcpProvider:
        rt = self._runtime()
        research = getattr(rt, "research", None)
        wiring = getattr(rt, "backtest", None)
        backtest = getattr(wiring, "service", None)
        key = (id(rt), id(research), id(backtest))
        if self._cached is None or self._cache_key != key:
            self._cached = RuntimeMcpProvider(rt, research=research, backtest=backtest)
            self._cache_key = key
        return self._cached

    def sensitive_values(self) -> tuple[str, ...]:
        try:
            return self.provider().sensitive_values()
        except McpToolError:
            return ()

    def __getattr__(self, name: str) -> Any:
        # Only reached for provider methods (tool handlers); private names stay private.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self.provider(), name)
