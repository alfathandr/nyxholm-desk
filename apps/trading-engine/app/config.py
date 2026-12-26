"""Configuration loader for Nyxholm trading-engine.

Secrets are read strictly from Docker secret files (*_FILE environment variables),
never logged, and treated fail-closed for real-money trading mode.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("nyxholm.trading.config")


def _read_secret_file(path_value: str | None) -> str:
    """Read a secret from a mounted file path fail-closed (returns '' on missing/unreadable)."""
    if not path_value:
        return ""
    p = Path(path_value.strip())
    try:
        if not p.is_file():
            return ""
        return p.read_text(encoding="utf-8").strip()
    except OSError as exc:
        logger.warning(
            "Unable to read secret file %s (%s); treating secret as unconfigured (fail-closed)",
            p,
            exc.__class__.__name__,
        )
        return ""


@dataclass(frozen=True, slots=True)
class Settings:
    env: str
    log_level: str
    http_host: str
    http_port: int
    data_dir: Path
    instrument: str
    exness_discovery_base_url: str
    exness_api_key: str = field(repr=False)
    exness_api_secret: str = field(repr=False)
    exness_account_id: str = field(repr=False)
    egress_proxy_url: str = field(repr=False)
    hermes_base_url: str
    hermes_api_key: str = field(repr=False)
    hermes_model: str
    gateway_ai_bridge_url: str = field(default="", repr=False)
    bot_eval_cooldown_seconds: int = 120
    bot_loop_interval_seconds: int = 15
    exness_account_type: str = ""
    exness_account_units_per_usd: str = ""
    # PYBOTS_LIVE_MULTI_INSTRUMENT: Python bots in live mode may execute on every instrument the
    # Exness account offers. Default on; "0/false/off/no" is a hard ceiling
    # that the runtime switch cannot override.
    pybots_live_multi_instrument: bool = True
    # TRADING_PUBLIC_ID_KEY_FILE (optional): base64 key for the opaque ids shown to guests. Empty =
    # the engine keeps its own generated key in the data directory.
    public_id_key: str = field(default="", repr=False)
    # TRADING_DATABASE_URL_FILE, or TRADING_DATABASE_URL in development. Its user owns one schema.
    database_url: str = field(default="", repr=False)
    # NYX_ENGINE_TOKEN: shared with the gateway, required on every request except /healthz.
    engine_token: str = field(default="", repr=False)
    # NYX_AI_ENABLED=0: the engine of a user without AI. Nothing in it may start an AI call.
    ai_enabled: bool = True
    # Tells the engines apart in the log of their shared container.
    log_label: str = ""

    @property
    def real_account_configured(self) -> bool:
        """True only when all required Exness credentials and discovery host are present."""
        return bool(
            self.exness_discovery_base_url
            and self.exness_api_key
            and self.exness_api_secret
            and self.exness_account_id
            and self.exness_account_id.isdigit()
        )

    @property
    def halt_file_path(self) -> Path:
        return self.data_dir / "HALT"

    @property
    def audit_log_path(self) -> Path:
        return self.data_dir / "audit.jsonl"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        src = os.environ if env is None else env

        def get(key: str, default: str = "") -> str:
            return (src.get(key) or default).strip()

        def read_secret(file_env_key: str) -> str:
            return _read_secret_file(src.get(file_env_key))

        port_raw = get("TRADING_HTTP_PORT", "8090")
        try:
            port = int(port_raw)
        except ValueError as exc:
            raise ValueError(f"TRADING_HTTP_PORT must be an integer, got {port_raw!r}") from exc
        if not (1 <= port <= 65535):
            raise ValueError(f"TRADING_HTTP_PORT out of range: {port}")

        cooldown = max(1, int(get("TRADING_BOT_COOLDOWN_SECONDS", "120")))
        loop_interval = max(1, int(get("TRADING_BOT_LOOP_INTERVAL_SECONDS", "15")))

        hermes_url = (
            get("HERMES_TRADING_BASE_URL", "") or get("HERMES_DEFAULT_BASE_URL", "")
        ).rstrip("/")
        hermes_key = read_secret("HERMES_TRADING_API_KEY_FILE") or get("HERMES_DEFAULT_API_KEY", "")
        hermes_model = (
            get("HERMES_TRADING_MODEL", "") or get("HERMES_DEFAULT_MODEL", "") or "hermes-agent"
        )
        egress_proxy = get("HTTPS_PROXY", "") or get("HTTP_PROXY", "")
        ai_bridge_url = (get("NYX_TRADING_AI_BRIDGE_URL", "") or egress_proxy).rstrip("/")

        return cls(
            env=get("NYX_ENV", "dev"),
            log_level=get("NYX_LOG_LEVEL", "info").lower(),
            http_host=get("TRADING_HTTP_HOST", "127.0.0.1"),
            http_port=port,
            data_dir=Path(get("TRADING_DATA_DIR", "/data")),
            instrument=get("TRADING_INSTRUMENT", "XAUUSD"),
            exness_discovery_base_url=get("EXN_DISCOVERY_BASE_URL", "").rstrip("/"),
            exness_api_key=read_secret("EXN_API_KEY_FILE"),
            exness_api_secret=read_secret("EXN_API_SECRET_FILE"),
            exness_account_id=read_secret("EXN_ACCOUNT_ID_FILE"),
            egress_proxy_url=egress_proxy,
            hermes_base_url=hermes_url,
            hermes_api_key=hermes_key,
            hermes_model=hermes_model,
            gateway_ai_bridge_url=ai_bridge_url,
            bot_eval_cooldown_seconds=cooldown,
            bot_loop_interval_seconds=loop_interval,
            exness_account_type=get("EXN_ACCOUNT_TYPE"),
            exness_account_units_per_usd=get("EXN_ACCOUNT_UNITS_PER_USD"),
            pybots_live_multi_instrument=get("PYBOTS_LIVE_MULTI_INSTRUMENT", "1").lower()
            not in ("0", "false", "off", "no"),
            public_id_key=read_secret("TRADING_PUBLIC_ID_KEY_FILE"),
            database_url=read_secret("TRADING_DATABASE_URL_FILE") or get("TRADING_DATABASE_URL"),
            log_label=f"[{get('NYX_ENGINE_LABEL')}] " if get("NYX_ENGINE_LABEL") else "",
            engine_token=get("NYX_ENGINE_TOKEN"),
            ai_enabled=get("NYX_AI_ENABLED", "1").lower() not in ("0", "false", "off", "no"),
        )
