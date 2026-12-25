"""Tool, resource and prompt catalogue plus output redaction for the trading MCP server.

Every tool input is a strict Pydantic model (``extra="forbid"``); the JSON Schema shown to
clients in ``tools/list`` is generated from the same model, so validation and advertisement
never drift apart.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SCOPE_READ_ONLY = "read_only"
SCOPE_READ_BACKTEST_PROPOSALS = "read_backtest_proposals"
KNOWN_SCOPES: frozenset[str] = frozenset({SCOPE_READ_ONLY, SCOPE_READ_BACKTEST_PROPOSALS})

REDACTED = "[disamarkan]"

ChartTimeframe = Literal["M1", "M5", "M15", "H1", "H4", "D1"]
WibSession = Literal["asia", "london", "newyork", "off"]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class NoArgs(_Args):
    pass


class SymbolArgs(_Args):
    symbol: str | None = Field(
        default=None,
        max_length=16,
        description="Simbol instrumen (mis. XAUUSD). Kosong berarti instrumen aktif.",
    )


class InstrumentArgs(_Args):
    instrument: str | None = Field(
        default=None, max_length=16, description="Instrumen. Kosong berarti instrumen aktif."
    )


class PairedHistoryArgs(_Args):
    from_wib: str | None = Field(
        default=None,
        max_length=32,
        description="Awal rentang WIB: YYYY-MM-DD atau YYYY-MM-DDTHH:MM.",
    )
    to_wib: str | None = Field(
        default=None,
        max_length=32,
        description="Akhir rentang WIB (inklusif untuk tanggal saja).",
    )
    instrument: str | None = Field(default=None, max_length=16)
    direction: Literal["buy", "sell"] | None = None
    origin: Literal["ai", "bot", "manual", "broker", "system", "unknown"] | None = None
    session: WibSession | None = Field(default=None, description="Sesi WIB saat posisi dibuka.")
    limit: int = Field(default=200, ge=1, le=1000, description="Maksimum trade dikembalikan.")


class ChartArgs(_Args):
    symbol: str | None = Field(default=None, max_length=16)
    timeframe: ChartTimeframe = "M15"
    limit: int = Field(default=200, ge=10, le=1000)


class StrategiesArgs(_Args):
    instrument: str | None = Field(default=None, max_length=16)


class ProposeStrategyArgs(_Args):
    scope: Literal["general", "profile"]
    profile_key: str | None = Field(default=None, alias="profileKey", max_length=32)
    markdown: str = Field(min_length=1, max_length=60000)
    rationale: str = Field(default="", max_length=4000)


class AutopilotTelemetryArgs(_Args):
    log_limit: int = Field(default=30, alias="logLimit", ge=1, le=100)


class DeskEventsArgs(_Args):
    date_wib: str | None = Field(default=None, alias="dateWib", max_length=10)
    from_: str | None = Field(default=None, alias="from", max_length=32)
    to: str | None = Field(default=None, max_length=32)
    category: str | None = Field(default=None, max_length=64)
    severity: Literal["CRITICAL", "ACTIONABLE", "INFO"] | None = None
    q: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = Field(default=None, max_length=64)


class ResearchArgs(_Args):
    wib_date: str | None = Field(default=None, alias="wibDate", max_length=10)
    date_from: str | None = Field(default=None, alias="dateFrom", max_length=10)
    date_to: str | None = Field(default=None, alias="dateTo", max_length=10)
    hypothesis_status: str | None = Field(default=None, alias="hypothesisStatus", max_length=32)


class BacktestListArgs(_Args):
    limit: int = Field(default=50, ge=1, le=500)
    symbol: str | None = Field(default=None, max_length=16)


class BacktestDetailArgs(_Args):
    run_id: str = Field(alias="runId", min_length=1, max_length=64)
    max_decisions: int = Field(default=200, alias="maxDecisions", ge=0, le=5000)


class BacktestRunArgs(_Args):
    params: dict[str, Any] = Field(
        description=(
            "Parameter BacktestRunParams camelCase: mode (fast|ai_replay), symbol, fromTs, toTs "
            "(epoch detik UTC), strategy, strategyParams, risk, ratchet, initialBalance, dll."
        )
    )


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    description: str
    args: type[BaseModel]
    writes: bool = False

    def input_schema(self) -> dict[str, Any]:
        schema = self.args.model_json_schema(by_alias=True)
        schema.pop("title", None)
        schema.setdefault("properties", {})
        schema["type"] = "object"
        return schema

    def to_mcp(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description
            + (" (Butuh scope read_backtest_proposals.)" if self.writes else ""),
            "inputSchema": self.input_schema(),
            "annotations": {
                "title": self.title,
                "readOnlyHint": not self.writes,
                "destructiveHint": False,
                "idempotentHint": not self.writes,
                "openWorldHint": False,
            },
        }


# Pengaturan indikator autopilot live dan routing model AI sengaja tidak punya tool tulis di MCP:
# perubahan itu langsung berlaku tanpa persetujuan pemilik, jadi hanya bisa lewat aplikasi.
TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "list_exness_accounts",
        "Daftar akun Exness",
        "Akun trading aktif (ID tersamarkan, tipe, mata uang, leverage, status koneksi), "
        "daftar scope akun yang dikenal engine dan spesifikasi simbol akun aktif.",
        NoArgs,
    ),
    ToolSpec(
        "get_live_market_snapshot",
        "Snapshot pasar live",
        "Bid, ask, spread, biaya spread (USD dan IDR), kurs USD/IDR, orderbook dan whale wall, "
        "jam pasar serta sesi WIB untuk satu simbol.",
        SymbolArgs,
    ),
    ToolSpec(
        "get_account_portfolio",
        "Portofolio akun",
        "Balance, equity, free margin dan floating PnL dalam mata uang akun, USD dan IDR, "
        "baseline musim, pertumbuhan dan drawdown maksimum.",
        NoArgs,
    ),
    ToolSpec(
        "get_open_positions",
        "Posisi terbuka",
        "Posisi terbuka dengan tag asal AI/MANUAL, peak floating PnL, fase ratchet dan profit "
        "terkunci bila tersedia.",
        NoArgs,
    ),
    ToolSpec("get_pending_orders", "Order pending", "Order pending akun aktif.", NoArgs),
    ToolSpec(
        "get_paired_trade_history",
        "Riwayat trade berpasangan",
        "Trade tertutup yang dipasangkan open/close (arah, exitReason, asal, sesi WIB) dengan "
        "filter rentang WIB, instrumen, arah, asal, sesi, beserta statistik ringkas.",
        PairedHistoryArgs,
    ),
    ToolSpec(
        "get_chart_candles_and_indicators",
        "Candle dan indikator",
        "Candle M1 sampai D1 dengan EMA20/50/200, ATR, RSI, ADX, VWAP, pivot harian P/R1-R3/"
        "S1-S3, volume profile VAH/VAL/POC, zona likuiditas, sinyal sweep (konteks tren), "
        "visual rencana AI dan penanda trade.",
        ChartArgs,
    ),
    ToolSpec(
        "get_indicator_settings",
        "Pengaturan indikator",
        "Parameter indikator tersimpan beserta revisi.",
        NoArgs,
    ),
    ToolSpec(
        "get_all_strategies",
        "Semua strategi",
        "Dokumen strategi umum, 5 profil akun, profil/playbook aktif, usulan terbaru dan "
        "prompt runtime yang sudah dikompilasi.",
        StrategiesArgs,
    ),
    ToolSpec(
        "propose_strategy_update",
        "Usulkan perubahan strategi",
        "Membuat usulan perubahan dokumen strategi. Usulan tetap harus disetujui pemilik.",
        ProposeStrategyArgs,
        writes=True,
    ),
    ToolSpec(
        "get_risk_guard_and_ratchet_config",
        "Risk guard dan ratchet",
        "Batas risiko per instrumen, status kill switch dan kurva ratchet (fase, langkah lock).",
        InstrumentArgs,
    ),
    ToolSpec(
        "get_autopilot_telemetry",
        "Telemetri autopilot",
        "Status mesin autopilot, keputusan terbaru dan alasan WAIT/SKIP.",
        AutopilotTelemetryArgs,
    ),
    ToolSpec(
        "query_desk_events",
        "Event desk",
        "Log event desk trading dari Gateway dengan filter tanggal WIB, kategori, severity.",
        DeskEventsArgs,
    ),
    ToolSpec(
        "get_research_journal_and_hypotheses",
        "Jurnal riset dan hipotesis",
        "Jurnal riset harian AI dan daftar hipotesis strategi.",
        ResearchArgs,
    ),
    ToolSpec(
        "list_backtest_reports",
        "Daftar laporan backtest",
        "Ringkasan run backtest terbaru.",
        BacktestListArgs,
    ),
    ToolSpec(
        "get_backtest_report_detail",
        "Detail laporan backtest",
        "Detail satu run backtest: parameter, ringkasan, trade dan keputusan.",
        BacktestDetailArgs,
    ),
    ToolSpec(
        "run_backtest_simulation",
        "Jalankan backtest",
        "Mengantrikan simulasi backtest baru dan mengembalikan run yang dibuat.",
        BacktestRunArgs,
        writes=True,
    ),
    ToolSpec(
        "get_ai_model_routing_config",
        "Konfigurasi routing model AI",
        "Konfigurasi AI router multi-peran dari Gateway.",
        NoArgs,
    ),
)

TOOLS_BY_NAME: dict[str, ToolSpec] = {t.name: t for t in TOOLS}
WRITE_TOOLS: frozenset[str] = frozenset(t.name for t in TOOLS if t.writes)


def scope_allows(scope: str, tool: ToolSpec) -> bool:
    return not tool.writes or scope == SCOPE_READ_BACKTEST_PROPOSALS


# ---------------------------------------------------------------------------------------------
# Resources and prompts
# ---------------------------------------------------------------------------------------------

RESOURCES: tuple[dict[str, str], ...] = (
    {
        "uri": "nyx://accounts",
        "name": "accounts",
        "title": "Akun Exness",
        "description": "Akun trading aktif dan scope akun yang dikenal.",
        "mimeType": "application/json",
    },
    {
        "uri": "nyx://strategies/general",
        "name": "strategy-general",
        "title": "Strategi umum",
        "description": "Dokumen strategi umum aktif.",
        "mimeType": "application/json",
    },
    {
        "uri": "nyx://events/today",
        "name": "events-today",
        "title": "Event desk hari ini",
        "description": "Event desk untuk tanggal WIB hari ini.",
        "mimeType": "application/json",
    },
)

RESOURCE_TEMPLATES: tuple[dict[str, str], ...] = (
    {
        "uriTemplate": "nyx://strategies/profile/{profileKey}",
        "name": "strategy-profile",
        "title": "Strategi profil",
        "description": "Dokumen strategi satu profil akun.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "nyx://backtest/{runId}",
        "name": "backtest-run",
        "title": "Laporan backtest",
        "description": "Detail satu run backtest.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "nyx://journal/{wibDate}",
        "name": "research-journal",
        "title": "Jurnal riset",
        "description": "Jurnal riset untuk satu tanggal WIB (YYYY-MM-DD).",
        "mimeType": "application/json",
    },
)


@dataclass(frozen=True)
class PromptSpec:
    name: str
    title: str
    description: str
    arguments: tuple[tuple[str, str, bool], ...]
    render: Callable[[dict[str, str]], str]

    def to_mcp(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "arguments": [
                {"name": n, "description": d, "required": r} for n, d, r in self.arguments
            ],
        }


def _audit_prompt(a: dict[str, str]) -> str:
    return (
        f"Audit jendela trading {a['from_wib']} sampai {a['to_wib']} (WIB).\n"
        "1. Panggil get_paired_trade_history dengan from_wib/to_wib tersebut.\n"
        "2. Panggil query_desk_events untuk rentang yang sama dan get_autopilot_telemetry.\n"
        "3. Kelompokkan hasil per sesi, arah, asal (AI/MANUAL) dan exitReason.\n"
        "4. Tandai trade yang melanggar risk guard (get_risk_guard_and_ratchet_config).\n"
        "5. Tutup dengan temuan utama, angka win rate, profit factor, dan 3 perbaikan konkret."
    )


def _chart_prompt(a: dict[str, str]) -> str:
    return (
        f"Analisis chart {a['symbol']} timeframe {a['timeframe']}.\n"
        "1. Panggil get_chart_candles_and_indicators dan get_live_market_snapshot.\n"
        "2. Jelaskan tren (EMA, ADX), momentum (RSI), volatilitas (ATR), posisi terhadap VWAP, "
        "pivot harian dan value area.\n"
        "3. Petakan zona likuiditas dan sinyal sweep beserta konteks trennya.\n"
        "4. Bandingkan dengan visual rencana AI yang aktif.\n"
        "5. Simpulkan skenario naik/turun dengan level invalidasi. Jangan membuka posisi."
    )


def _profile_prompt(a: dict[str, str]) -> str:
    return (
        f"Tinjau dan perbaiki strategi profil {a['profileKey']}.\n"
        "1. Baca get_all_strategies dan resource nyx://strategies/profile/"
        f"{a['profileKey']}.\n"
        "2. Ambil bukti dari get_paired_trade_history, list_backtest_reports dan "
        "get_research_journal_and_hypotheses.\n"
        "3. Identifikasi aturan yang tidak didukung data.\n"
        "4. Bila perlu, jalankan run_backtest_simulation untuk memvalidasi perubahan.\n"
        "5. Ajukan perubahan lewat propose_strategy_update dengan rationale berbasis angka."
    )


def _mm_prompt(a: dict[str, str]) -> str:
    return (
        f"Cari pola market maker selama {a['days']} hari terakhir.\n"
        "1. Ambil candle H1 dan M15 (get_chart_candles_and_indicators) dan orderbook "
        "(get_live_market_snapshot).\n"
        "2. Cari sweep likuiditas berulang pada jam sesi WIB yang sama, stop hunt di pivot, "
        "dan whale wall yang bertahan.\n"
        "3. Cocokkan dengan hasil trade (get_paired_trade_history) dan hipotesis riset.\n"
        "4. Laporkan pola dengan frekuensi, sesi, dan level invalidasi."
    )


PROMPTS: tuple[PromptSpec, ...] = (
    PromptSpec(
        "audit_trading_window",
        "Audit jendela trading",
        "Audit trade, event dan keputusan autopilot pada rentang waktu WIB.",
        (
            ("from_wib", "Awal rentang WIB (YYYY-MM-DD atau YYYY-MM-DDTHH:MM)", True),
            ("to_wib", "Akhir rentang WIB", True),
        ),
        _audit_prompt,
    ),
    PromptSpec(
        "analyze_chart_and_indicators",
        "Analisis chart dan indikator",
        "Analisis teknikal satu simbol dan timeframe.",
        (("symbol", "Simbol, mis. XAUUSD", True), ("timeframe", "M1, M5, M15, H1, H4, D1", True)),
        _chart_prompt,
    ),
    PromptSpec(
        "review_and_improve_profile_strategy",
        "Tinjau strategi profil",
        "Tinjau dokumen strategi profil dan ajukan perbaikan berbasis data.",
        (("profileKey", "standard_cent, standard, pro, raw_spread, zero", True),),
        _profile_prompt,
    ),
    PromptSpec(
        "discover_market_maker_patterns",
        "Temukan pola market maker",
        "Cari pola sweep/stop hunt berulang dalam N hari.",
        (("days", "Jumlah hari, 1 sampai 30", True),),
        _mm_prompt,
    ),
)

PROMPTS_BY_NAME: dict[str, PromptSpec] = {p.name: p for p in PROMPTS}


# ---------------------------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------------------------

_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "apikey",
        "apisecret",
        "secret",
        "token",
        "accesstoken",
        "refreshtoken",
        "bearertoken",
        "password",
        "passphrase",
        "authorization",
        "privatekey",
        "sessionsecret",
        "clientsecret",
        "signature",
        "cookie",
    }
)
_SECRET_SUFFIXES: tuple[str, ...] = (
    "apikey",
    "apisecret",
    "secret",
    "password",
    "privatekey",
    "token",  # sessionToken, authToken, idToken (bukan tokensIn/tokensOut)
)
_PHONE_KEY_PREFIXES: tuple[str, ...] = ("phone", "msisdn", "recipient", "whatsapp", "wanumber")
_PHONE_KEY_SUFFIXES: tuple[str, ...] = ("phone", "msisdn", "number", "recipient", "recipients")
# Titik di akhir kalimat tetap dianggap batas; titik yang diikuti angka (desimal) tidak.
_PHONE_RE = re.compile(r"(?<![\w.])\+?\d[\d\s-]{8,17}\d(?!\w|\.\d)")
# Nomor Indonesia di teks bebas, boleh dengan pemisah spasi atau tanda hubung
# (0812-3456-7890, +62 812 3456 7890). Angka setelah ``#`` adalah ID posisi/order, bukan telepon.
_ID_PHONE_RE = re.compile(
    r"(?<![\w.#])(?:\+?62[\s-]?|0)8\d{2,3}[\s-]?\d{3,4}[\s-]?\d{3,5}(?!\w|\.\d)"
)
# Kunci ID numerik: nilainya tidak pernah dimasking sebagai telepon (rahasia literal tetap dihapus).
_ID_KEYS: frozenset[str] = frozenset({"positionid", "orderid", "id", "dealid", "ticket"})
_MCP_TOKEN_RE = re.compile(r"nyx_mcp_[A-Za-z0-9]{8,}")
_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}")
# Token sesi login Gateway (JWT) di teks bebas, sama dengan pola logx Gateway.
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def is_secret_key(key: str) -> bool:
    k = _norm_key(key)
    return k in _SECRET_KEYS or k.endswith(_SECRET_SUFFIXES)


def _is_phone_key(key: str) -> bool:
    k = _norm_key(key)
    return k.startswith(_PHONE_KEY_PREFIXES) or k.endswith(_PHONE_KEY_SUFFIXES)


def mask_phone(value: str) -> str:
    """Mask a phone number, keeping the first 4 and last 2 digits (``+628********90``)."""
    digits = re.sub(r"\D", "", value)
    if len(digits) < 8:
        return REDACTED
    prefix = "+" if value.strip().startswith("+") else ""
    return f"{prefix}{digits[:4]}{'*' * (len(digits) - 6)}{digits[-2:]}"


def _mask_phone_string(text: str) -> str:
    def sub(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return mask_phone(m.group(0)) if 10 <= len(digits) <= 15 else m.group(0)

    return _PHONE_RE.sub(sub, text)


def is_id_key(key: str) -> bool:
    return _norm_key(key) in _ID_KEYS


def _scrub_text(text: str, literals: tuple[str, ...], *, mask_phones: bool = True) -> str:
    out = text
    for lit in literals:
        if lit and lit in out:
            out = out.replace(lit, REDACTED)
    out = _MCP_TOKEN_RE.sub(REDACTED, out)
    out = _BEARER_RE.sub("Bearer " + REDACTED, out)
    out = _JWT_RE.sub(REDACTED, out)
    if not mask_phones:
        return out
    return _ID_PHONE_RE.sub(lambda m: mask_phone(m.group(0)), out)


def scrub_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Public text scrubber: literal secrets, MCP tokens, Bearer, JWT, Indonesian phones."""
    return _scrub_text(text, tuple(s for s in secrets if s and len(s) >= 4))


def redact(value: Any, *, secrets: Iterable[str] = (), _key: str = "") -> Any:
    """Recursively drop secrets and mask phone numbers in a JSON-like structure."""
    literals = tuple(s for s in secrets if s and len(s) >= 4)
    return _redact(value, literals, _key)


def _redact(value: Any, literals: tuple[str, ...], key: str) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if is_secret_key(ks) and v not in (None, "", [], {}):
                out[ks] = REDACTED
            else:
                out[ks] = _redact(v, literals, ks)
        return out
    if isinstance(value, list | tuple):
        return [_redact(v, literals, key) for v in value]
    if isinstance(value, str):
        text = _scrub_text(value, literals, mask_phones=not (key and is_id_key(key)))
        if key and _is_phone_key(key):
            text = _mask_phone_string(text)
        return text
    if key and _is_phone_key(key) and isinstance(value, int) and len(str(abs(value))) >= 10:
        return mask_phone(str(value))
    return value
